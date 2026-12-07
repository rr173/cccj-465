# -*- coding: utf-8 -*-
"""成绩播报与出口计时屏增量页服务（仅标准库 + 现有 SQLite）。

公开模型
--------
- ``broadcast_event``：赛务开通的一次播报，绑定一条已有路线和固定赛段。
- ``broadcast_consent``：某选手在该播报下的一次连续公开同意。每次
  “从未公开 -> active”都生成新的 ``broadcast_no``（屏端可见播报编号）；
  连续同意期间编号稳定，改名或成绩变化只覆盖同一公开键。撤回后再次同意
  会得到新编号和新公开键。
- 当前上屏行只来自 ``certification.status='confirmed'`` 且 duration 非空；
  ``suspended`` 行中保留的旧秒数绝不参与。
- 公开键为 ``<broadcast_no>#S<seg_index:03d>``，不含 pid、姓名原值、
  回执或签认依据。

屏幕同步协议
------------
- 每块屏有独立随机凭据和 ``page_size_limit``；凭据哈希落库，重启可继续。
- 领页（claim）在服务端全局锁内按已提交状态求差量；同一屏至多一个
  pending 页，重复领取且页内操作仍等于当前状态时返回同一页号、同一批操作。
- 客户端整页应用后调用 confirm。确认成功才把该页操作并入该屏的已确认画面。
- 若 pending 页或最近一个 void 页中的操作已过时，claim/confirm 会把旧页
  作废，并按旧页触及的每个公开键生成反映当前状态的纠正页（更大页号）；
  即使旧页从未确认，也能抵消客户端可能已经应用的影响。
- 没有未确认页时，从 ``broadcast_screen_row`` 记录的已确认画面求差量；
  同一键的多次变动合并为一个覆盖/删除操作；无变化返回空结果且不发页号。
- 所有页操作按公开键幂等；已确认页重复 confirm 原样重报成功；void 页
  confirm 返回 409，不推进确认进度。

本模块的赛务写方法由 ``Api.bc_write`` 决定是否走 request_id 幂等包装；
屏端 claim/confirm 由 Api 加全局锁并提交。领域方法不自行管理全局锁。
"""
from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any

from .adjudication import _build_segments, _load_routes
from .settlement import BadRequest, Conflict, NotFound, SettlementApiError

MAX_PAGE_SIZE = 500
MAX_DISPLAY_NAME = 100


class ScreenCredentialError(SettlementApiError):
    status_code = 401
    code = "screen_credential_error"


class PageStaleError(Conflict):
    """待确认页在确认/领取时已被新状态淘汰；旧页已标记 void。"""

    code = "broadcast_page_stale"


class PageVoidError(Conflict):
    code = "broadcast_page_void"


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _positive_int(value: Any, field: str, *, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadRequest(f"{field} 必须是正整数", code="invalid_integer")
    if value <= 0:
        raise BadRequest(f"{field} 必须是正整数", code="invalid_integer")
    if maximum is not None and value > maximum:
        raise BadRequest(f"{field} 不能超过 {maximum}", code="invalid_integer")
    return value


class BroadcastService:
    def __init__(self, db):
        self.db = db
        self.conn = db.conn

    # ------------------------------------------------------------------ #
    # 基础校验 / 发号
    # ------------------------------------------------------------------ #
    def _sequence(self, name: str) -> int:
        self.conn.execute(
            "INSERT INTO app_sequence(name,next_val) VALUES(?,1) "
            "ON CONFLICT(name) DO UPDATE SET next_val=next_val+1", (name,))
        row = self.conn.execute(
            "SELECT next_val FROM app_sequence WHERE name=?", (name,)).fetchone()
        return int(row["next_val"])

    def _broadcast(self, broadcast_id: int) -> dict:
        row = self.conn.execute(
            "SELECT * FROM broadcast_event WHERE id=?", (broadcast_id,)).fetchone()
        if row is None:
            raise NotFound(f"播报不存在: id={broadcast_id}",
                           code="broadcast_not_found")
        bc = dict(row)
        try:
            bc["seg_indices"] = json.loads(bc["seg_indices"])
        except (TypeError, json.JSONDecodeError):
            bc["seg_indices"] = []
        return bc

    def _resolve_pid(self, token: Any) -> int:
        if isinstance(token, bool):
            raise BadRequest("participant 必须是选手 pid 或报名姓名",
                             code="invalid_participant")
        if isinstance(token, int) or (
                isinstance(token, str) and token.strip().isdigit()):
            pid = int(token)
            row = self.conn.execute(
                "SELECT pid FROM participant WHERE pid=?", (pid,)).fetchone()
        elif isinstance(token, str) and token.strip():
            name = token.strip()
            row = self.conn.execute(
                "SELECT pid FROM participant WHERE name=?", (name,)).fetchone()
        else:
            raise BadRequest("participant 必须是选手 pid 或报名姓名",
                             code="invalid_participant")
        if row is None:
            raise NotFound(f"选手不存在: {token}", code="participant_not_found")
        return int(row["pid"])

    def _segment_info(self, route_name: str) -> tuple[list[int], dict[int, str]]:
        routes = _load_routes(self.conn)
        if route_name not in routes:
            raise NotFound(f"路线不存在: {route_name}", code="route_not_found")
        kind_rows = self.conn.execute("SELECT id,kind FROM control").fetchall()
        control_kind = {r["id"]: r["kind"] for r in kind_rows}
        code_rows = self.conn.execute("SELECT id,code FROM control").fetchall()
        control_code = {r["id"]: r["code"] for r in code_rows}
        specs = _build_segments(routes[route_name], control_kind)
        labels = {
            s.index: f"{control_code.get(s.entry_control_id, '?')} → "
                     f"{control_code.get(s.exit_control_id, '?')}"
            for s in specs
        }
        return [s.index for s in specs], labels

    def authenticate_screen(self, headers: Any) -> dict:
        token = ""
        auth = headers.get("Authorization", "") if headers is not None else ""
        if isinstance(auth, str) and auth.startswith("Bearer "):
            token = auth[len("Bearer "):].strip()
        if not token and headers is not None:
            token = str(headers.get("X-Screen-Token", "") or "").strip()
        if not token:
            raise ScreenCredentialError(
                "缺少屏幕凭据：请使用 Authorization: Bearer <credential>",
                code="screen_credential_required")
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        row = self.conn.execute(
            "SELECT * FROM broadcast_screen WHERE credential_hash=?",
            (digest,)).fetchone()
        if row is None:
            raise ScreenCredentialError("屏幕凭据无效或已吊销",
                                        code="screen_credential_invalid")
        screen = dict(row)
        if screen["status"] != "active":
            raise ScreenCredentialError("屏幕已停用",
                                        code="screen_disabled")
        # 与常量时间比较一次，避免仅凭哈希查询之外的明显时序差异。
        if not hmac_compare(digest, row["credential_hash"]):
            raise ScreenCredentialError("屏幕凭据无效",
                                        code="screen_credential_invalid")
        return screen

    # ------------------------------------------------------------------ #
    # 赛务侧：开通播报 / 同意 / 屏幕
    # ------------------------------------------------------------------ #
    def create_broadcast(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象", code="invalid_body")
        route_name = body.get("route_name")
        if not isinstance(route_name, str) or not route_name.strip():
            raise BadRequest("route_name 必填且必须是已有路线名",
                             code="invalid_route_name")
        route_name = route_name.strip()

        raw_segments = body.get("seg_indices")
        if not isinstance(raw_segments, list) or not raw_segments:
            raise BadRequest("seg_indices 必须是非空整数数组",
                             code="invalid_seg_indices")
        seg_indices: list[int] = []
        for value in raw_segments:
            idx = _positive_int(value, "seg_indices[]")
            if idx in seg_indices:
                raise BadRequest(f"赛段序号重复: {idx}",
                                 code="duplicate_seg_index")
            seg_indices.append(idx)
        if len(seg_indices) > 100:
            raise BadRequest("一次播报最多指定 100 个赛段",
                             code="too_many_segments")

        available, labels = self._segment_info(route_name)
        missing = [i for i in seg_indices if i not in available]
        if missing:
            raise BadRequest(
                f"路线 {route_name} 不存在赛段: {missing}",
                code="segment_not_found",
                details={"route_name": route_name,
                         "available_seg_indices": available})

        name = str(body.get("name", "") or "")[:MAX_DISPLAY_NAME]
        seq = self._sequence("broadcast_code")
        code = f"BC{seq:04d}"
        request_id = body.get("request_id")
        cur = self.conn.execute(
            """INSERT INTO broadcast_event(code,name,route_name,seg_indices,
                                           status,request_id)
               VALUES(?,?,?,?, 'open',?)""",
            (code, name, route_name, canonical_json(seg_indices),
             request_id if isinstance(request_id, str) else None))
        broadcast_id = int(cur.lastrowid)
        return {
            "broadcast_id": broadcast_id,
            "code": code,
            "name": name,
            "route_name": route_name,
            "seg_indices": seg_indices,
            "segment_labels": {str(i): labels[i] for i in seg_indices},
            "status": "open",
        }

    def list_broadcasts(self) -> dict:
        items = []
        for row in self.conn.execute(
                "SELECT * FROM broadcast_event ORDER BY id").fetchall():
            bc = dict(row)
            bc["seg_indices"] = json.loads(bc["seg_indices"])
            bc["consent_count"] = int(self.conn.execute(
                "SELECT COUNT(*) FROM broadcast_consent "
                "WHERE broadcast_id=? AND status='active'", (bc["id"],)).fetchone()[0])
            bc["screen_count"] = int(self.conn.execute(
                "SELECT COUNT(*) FROM broadcast_screen WHERE broadcast_id=?",
                (bc["id"],)).fetchone()[0])
            items.append(bc)
        return {"broadcasts": items}

    def get_broadcast(self, broadcast_id: int) -> dict:
        bc = self._broadcast(broadcast_id)
        consents = [dict(r) for r in self.conn.execute(
            """SELECT c.*, p.name AS participant_name
               FROM broadcast_consent c JOIN participant p ON p.pid=c.pid
               WHERE c.broadcast_id=? ORDER BY c.id""",
            (broadcast_id,)).fetchall()]
        screens = [self.screen_public(dict(r)) for r in self.conn.execute(
            "SELECT * FROM broadcast_screen WHERE broadcast_id=? ORDER BY id",
            (broadcast_id,)).fetchall()]
        rows = list(self.current_rows(bc).values())
        return {
            **bc,
            "consents": consents,
            "screens": screens,
            "current_public_rows": rows,
        }

    def register_consent(self, broadcast_id: int, body: dict) -> dict:
        bc = self._broadcast(broadcast_id)
        pid = self._resolve_pid(body.get("participant"))
        display_name = body.get("display_name")
        if not isinstance(display_name, str) or not display_name.strip():
            raise BadRequest("display_name 必填且为非空展示名",
                             code="invalid_display_name")
        display_name = display_name.strip()[:MAX_DISPLAY_NAME]

        existing = self.conn.execute(
            """SELECT * FROM broadcast_consent
               WHERE broadcast_id=? AND pid=? ORDER BY id DESC LIMIT 1""",
            (broadcast_id, pid)).fetchone()
        if existing is not None and existing["status"] == "active":
            if existing["display_name"] != display_name:
                self.conn.execute(
                    "UPDATE broadcast_consent SET display_name=? WHERE id=?",
                    (display_name, existing["id"]))
            return {
                "broadcast_id": broadcast_id,
                "consent_id": existing["id"],
                "participant_id": pid,
                "broadcast_no": existing["broadcast_no"],
                "episode_no": existing["episode_no"],
                "display_name": display_name,
                "status": "active",
                "new_broadcast_number": False,
                "stable_during_consent": True,
            }

        episode_no = int(self.conn.execute(
            "SELECT COALESCE(MAX(episode_no),0)+1 FROM broadcast_consent "
            "WHERE broadcast_id=? AND pid=?", (broadcast_id, pid)).fetchone()[0])
        seq = self._sequence("public_broadcast_no")
        broadcast_no = f"PB{seq:06d}"
        request_id = body.get("request_id")
        cur = self.conn.execute(
            """INSERT INTO broadcast_consent
               (broadcast_id,pid,episode_no,broadcast_no,display_name,
                status,request_id)
               VALUES(?,?,?,?,?, 'active',?)""",
            (broadcast_id, pid, episode_no, broadcast_no, display_name,
             request_id if isinstance(request_id, str) else None))
        return {
            "broadcast_id": broadcast_id,
            "consent_id": int(cur.lastrowid),
            "participant_id": pid,
            "broadcast_no": broadcast_no,
            "episode_no": episode_no,
            "display_name": display_name,
            "status": "active",
            "new_broadcast_number": True,
            "stable_during_consent": True,
        }

    def withdraw_consent(self, broadcast_id: int, body: dict) -> dict:
        bc = self._broadcast(broadcast_id)
        pid = self._resolve_pid(body.get("participant"))
        row = self.conn.execute(
            """SELECT * FROM broadcast_consent
               WHERE broadcast_id=? AND pid=? ORDER BY id DESC LIMIT 1""",
            (broadcast_id, pid)).fetchone()
        if row is None:
            raise NotFound(f"该选手在此播报下没有同意记录: pid={pid}",
                           code="consent_not_found")
        consent = dict(row)
        if consent["status"] == "withdrawn":
            return {
                "broadcast_id": broadcast_id,
                "consent_id": consent["id"],
                "participant_id": pid,
                "broadcast_no": consent["broadcast_no"],
                "status": "withdrawn",
                "changed": False,
                "withdrawn_row_keys": [],
            }

        # 撤回前按已提交签认计算该同意编号下当前仍公开的键，供赛务对账。
        current = self.current_rows(bc)
        prefix = consent["broadcast_no"] + "#S"
        affected_keys = sorted(k for k in current if k.startswith(prefix))
        self.conn.execute(
            "UPDATE broadcast_consent SET status='withdrawn', "
            "withdrawn_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
            (consent["id"],))
        return {
            "broadcast_id": broadcast_id,
            "consent_id": consent["id"],
            "participant_id": pid,
            "broadcast_no": consent["broadcast_no"],
            "status": "withdrawn",
            "changed": True,
            "withdrawn_row_keys": affected_keys,
            "note": "删除只会进入曾领取这些公开键的屏幕的差量页",
        }

    def create_screen(self, broadcast_id: int, body: dict) -> dict:
        self._broadcast(broadcast_id)
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象", code="invalid_body")
        limit = _positive_int(body.get("page_size_limit"), "page_size_limit",
                              maximum=MAX_PAGE_SIZE)
        name = str(body.get("name", "") or "")[:MAX_DISPLAY_NAME]
        credential = "scr_" + secrets.token_urlsafe(24)
        credential_hash = hashlib.sha256(credential.encode("utf-8")).hexdigest()
        cur = self.conn.execute(
            """INSERT INTO broadcast_screen
               (broadcast_id,name,credential_hash,credential_prefix,
                page_size_limit)
               VALUES(?,?,?,?,?)""",
            (broadcast_id, name, credential_hash, credential[:16], limit))
        screen_id = int(cur.lastrowid)
        return {
            "screen_id": screen_id,
            "broadcast_id": broadcast_id,
            "name": name,
            "page_size_limit": limit,
            "credential": credential,
            "credential_prefix": credential[:16] + "…",
            "auth_scheme": "Bearer",
            "auth_header": f"Authorization: Bearer {credential}",
            "next_endpoints": {
                "claim": "POST /api/screens/claim",
                "confirm": "POST /api/screens/confirm",
                "me": "GET /api/screens/me",
            },
            "warning": "凭据明文只返回这一次；服务端仅保存哈希",
        }

    def screen_public(self, screen: dict) -> dict:
        return {
            "screen_id": screen["id"],
            "broadcast_id": screen["broadcast_id"],
            "name": screen["name"],
            "credential_prefix": screen["credential_prefix"],
            "page_size_limit": screen["page_size_limit"],
            "confirmed_page_no": screen["confirmed_page_no"],
            "last_claim_at": screen["last_claim_at"],
            "status": screen["status"],
            "created_at": screen["created_at"],
        }

    def list_screens(self, broadcast_id: int) -> dict:
        self._broadcast(broadcast_id)
        rows = self.conn.execute(
            "SELECT * FROM broadcast_screen WHERE broadcast_id=? ORDER BY id",
            (broadcast_id,)).fetchall()
        return {"broadcast_id": broadcast_id,
                "screens": [self.screen_public(dict(r)) for r in rows]}

    def get_screen_ops(self, broadcast_id: int, screen_id: int) -> dict:
        bc = self._broadcast(broadcast_id)
        row = self.conn.execute(
            "SELECT * FROM broadcast_screen WHERE id=? AND broadcast_id=?",
            (screen_id, broadcast_id)).fetchone()
        if row is None:
            raise NotFound(f"屏幕不存在: broadcast={broadcast_id} screen={screen_id}",
                           code="screen_not_found")
        screen = dict(row)
        pages = []
        for p in self.conn.execute(
                "SELECT * FROM broadcast_page WHERE screen_id=? ORDER BY page_no",
                (screen_id,)).fetchall():
            item = dict(p)
            item["operations"] = json.loads(item.pop("ops_json"))
            pages.append(item)
        delivery = [dict(r) for r in self.conn.execute(
            "SELECT row_key, MIN(page_no) AS first_page_no, "
            "MAX(page_no) AS last_page_no, "
            "SUM(delivered_upsert) AS upsert_pages "
            "FROM broadcast_row_delivery WHERE screen_id=? "
            "GROUP BY row_key ORDER BY row_key", (screen_id,)).fetchall()]
        rows_state = [dict(r) for r in self.conn.execute(
            "SELECT row_key,state,row_json,page_no,updated_at "
            "FROM broadcast_screen_row WHERE screen_id=? ORDER BY row_key",
            (screen_id,)).fetchall()]
        return {
            "broadcast": bc,
            "screen": self.screen_public(screen),
            "pages": pages,
            "confirmed_image": rows_state,
            "delivery_keys": delivery,
        }

    def screen_me(self, screen: dict) -> dict:
        pending = self.conn.execute(
            "SELECT page_no FROM broadcast_page WHERE screen_id=? AND status='pending'",
            (screen["id"],)).fetchone()
        return {
            "screen_id": screen["id"],
            "broadcast_id": screen["broadcast_id"],
            "name": screen["name"],
            "page_size_limit": screen["page_size_limit"],
            "confirmed_page_no": screen["confirmed_page_no"],
            "pending_page_no": None if pending is None else int(pending["page_no"]),
            "last_claim_at": screen["last_claim_at"],
            "status": screen["status"],
        }

    # ------------------------------------------------------------------ #
    # 当前可公开行
    # ------------------------------------------------------------------ #
    def current_rows(self, bc: dict) -> dict[str, dict]:
        _, labels = self._segment_info(bc["route_name"])
        selected = list(bc["seg_indices"])
        placeholders = ",".join("?" for _ in selected)
        consents = self.conn.execute(
            """SELECT id,pid,broadcast_no,display_name
               FROM broadcast_consent
               WHERE broadcast_id=? AND status='active' ORDER BY id""",
            (bc["id"],)).fetchall()
        current: dict[str, dict] = {}
        for consent in consents:
            certs = self.conn.execute(
                f"""SELECT seg_index,duration FROM certification
                    WHERE participant_id=? AND route_name=?
                      AND status='confirmed' AND duration IS NOT NULL
                      AND seg_index IN ({placeholders})
                    ORDER BY seg_index""",
                [consent["pid"], bc["route_name"], *selected]).fetchall()
            broadcast_no = consent["broadcast_no"]
            for cert in certs:
                seg_index = int(cert["seg_index"])
                key = f"{broadcast_no}#S{seg_index:03d}"
                current[key] = {
                    "key": key,
                    "broadcast_no": broadcast_no,
                    "display_name": consent["display_name"],
                    "seg_index": seg_index,
                    "segment_label": labels.get(seg_index, f"赛段 {seg_index}"),
                    "duration_seconds": int(cert["duration"]),
                }
        return current

    # ------------------------------------------------------------------ #
    # 领页 / 确认
    # ------------------------------------------------------------------ #
    def _next_page_no(self, screen_id: int) -> int:
        return int(self.conn.execute(
            "SELECT COALESCE(MAX(page_no),0)+1 FROM broadcast_page "
            "WHERE screen_id=?", (screen_id,)).fetchone()[0])

    def _insert_page(self, screen: dict, page_no: int, ops: list[dict],
                     *, reason: str, supersedes: int | None) -> dict:
        ops_json = canonical_json(ops)
        cur = self.conn.execute(
            """INSERT INTO broadcast_page
               (screen_id,page_no,status,ops_json,op_count,ops_fingerprint,
                reason,supersedes_page_no)
               VALUES(?,?, 'pending',?,?,?,?,?)""",
            (screen["id"], page_no, ops_json, len(ops), fingerprint(ops),
             reason, supersedes))
        page_id = int(cur.lastrowid)
        row = self.conn.execute(
            "SELECT * FROM broadcast_page WHERE id=?", (page_id,)).fetchone()
        return dict(row)

    def _record_delivery(self, screen_id: int, page_no: int,
                         ops: list[dict]) -> None:
        for op in ops:
            is_upsert = 1 if op.get("op") == "upsert" else 0
            self.conn.execute(
                """INSERT INTO broadcast_row_delivery
                   (screen_id,row_key,page_no,op,delivered_upsert)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(screen_id,row_key,page_no) DO UPDATE SET
                     op=excluded.op,
                     delivered_upsert=excluded.delivered_upsert""",
                (screen_id, op["key"], page_no, op["op"], is_upsert))

    def _touch_claim(self, screen_id: int) -> None:
        self.conn.execute(
            "UPDATE broadcast_screen SET last_claim_at="
            "strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
            (screen_id,))

    @staticmethod
    def _page_is_current(ops: list[dict], current: dict[str, dict]) -> bool:
        for op in ops:
            if not isinstance(op, dict):
                return False
            kind = op.get("op")
            key = op.get("key")
            if not isinstance(key, str) or not key:
                return False
            if kind == "upsert":
                row = op.get("row")
                latest = current.get(key)
                if latest is None or not isinstance(row, dict):
                    return False
                if canonical_json(latest) != canonical_json(row):
                    return False
            elif kind == "delete":
                if key in current:
                    return False
            else:
                return False
        return True

    def _result(self, screen: dict, page: dict, ops: list[dict], *,
                repeated: bool = False, has_more: bool | None = None,
                replaces_page_no: int | None = None,
                void_reason: str | None = None) -> dict:
        return {
            "screen_id": screen["id"],
            "page_no": int(page["page_no"]),
            "status": page["status"],
            "operations": ops,
            "operation_count": len(ops),
            "page_size_limit": int(screen["page_size_limit"]),
            "repeated": repeated,
            "has_more": has_more if has_more is not None else False,
            "reason": page.get("reason"),
            "supersedes_page_no": page.get("supersedes_page_no"),
            "replaces_page_no": replaces_page_no,
            "void_reason": void_reason,
            "confirm": {
                "method": "POST",
                "path": "/api/screens/confirm",
                "body": {"page_no": int(page["page_no"])},
            },
        }

    def _correction_ops(self, old_ops: list[dict],
                        current: dict[str, dict]) -> list[dict]:
        """按旧页触及的每个公开键生成当前绝对操作；同键去重并保留首次顺序。"""
        ordered_keys: list[str] = []
        seen: set[str] = set()
        for op in old_ops:
            key = op.get("key") if isinstance(op, dict) else None
            if isinstance(key, str) and key and key not in seen:
                seen.add(key)
                ordered_keys.append(key)
        new_ops: list[dict] = []
        for key in ordered_keys:
            row = current.get(key)
            if row is not None:
                new_ops.append({"op": "upsert", "key": key, "row": row})
            else:
                new_ops.append({"op": "delete", "key": key})
        return new_ops

    def _correct_from_void_or_stale(self, screen: dict, old_page: dict,
                                    current: dict[str, dict], *,
                                    mark_old_void: bool,
                                    void_reason: str) -> dict:
        old_ops = json.loads(old_page["ops_json"])
        new_ops = self._correction_ops(old_ops, current)
        if mark_old_void and old_page["status"] == "pending":
            self.conn.execute(
                """UPDATE broadcast_page
                   SET status='void', void_reason=?,
                       voided_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                   WHERE id=? AND status='pending'""",
                (void_reason, old_page["id"]))
        page_no = self._next_page_no(screen["id"])
        page = self._insert_page(
            screen, page_no, new_ops, reason="correction",
            supersedes=int(old_page["page_no"]))
        self._record_delivery(screen["id"], page_no, new_ops)
        self._touch_claim(screen["id"])
        return self._result(screen, page, new_ops, repeated=False,
                            has_more=False,
                            replaces_page_no=int(old_page["page_no"]),
                            void_reason=void_reason)

    def claim_page(self, screen: dict, body: dict | None = None) -> dict:
        body = body if isinstance(body, dict) else {}
        bc = self._broadcast(int(screen["broadcast_id"]))
        current = self.current_rows(bc)

        # 1) 已有未确认页：仍与当前状态一致就原样重发；否则作废旧页并纠正。
        pending = self.conn.execute(
            "SELECT * FROM broadcast_page WHERE screen_id=? AND status='pending' "
            "ORDER BY page_no DESC LIMIT 1", (screen["id"],)).fetchone()
        if pending is not None:
            old_page = dict(pending)
            old_ops = json.loads(old_page["ops_json"])
            if self._page_is_current(old_ops, current):
                self._touch_claim(screen["id"])
                return self._result(screen, old_page, old_ops, repeated=True)
            return self._correct_from_void_or_stale(
                screen, old_page, current, mark_old_void=True,
                void_reason="stale_operations_on_claim")

        # 2) 没有 pending，但最近一页是未经后继页处理的 void：
        #    它可能已被客户端应用，必须用其触及键的当前操作纠正。
        latest = self.conn.execute(
            "SELECT * FROM broadcast_page WHERE screen_id=? "
            "ORDER BY page_no DESC LIMIT 1", (screen["id"],)).fetchone()
        if latest is not None and latest["status"] == "void":
            return self._correct_from_void_or_stale(
                screen, dict(latest), current, mark_old_void=False,
                void_reason=latest["void_reason"] or "void_page_correction")

        # 3) 从该屏已确认画面求差量；同键多变动已由 current/state 合并。
        state_rows = self.conn.execute(
            "SELECT row_key,state,row_json FROM broadcast_screen_row "
            "WHERE screen_id=?", (screen["id"],)).fetchall()
        state = {r["row_key"]: dict(r) for r in state_rows}
        candidates: list[dict] = []
        for key, row in current.items():
            st = state.get(key)
            if (st is None or st["state"] != "active"
                    or not st["row_json"]
                    or canonical_json(json.loads(st["row_json"]))
                    != canonical_json(row)):
                candidates.append({"op": "upsert", "key": key, "row": row})
        for key, st in state.items():
            if key not in current and st["state"] == "active":
                candidates.append({"op": "delete", "key": key})
        candidates.sort(key=lambda op: op["key"])

        # 页上限在开通屏幕时固定；claim 请求体只保留 {} 以便扩展，
        # 屏端不能用请求参数绕过自己的行数上限。
        selected = candidates[:int(screen["page_size_limit"])]

        self._touch_claim(screen["id"])
        if not selected:
            return {
                "screen_id": screen["id"],
                "page_no": None,
                "status": "up_to_date",
                "operations": [],
                "operation_count": 0,
                "page_size_limit": int(screen["page_size_limit"]),
                "repeated": False,
                "has_more": False,
                "reason": None,
                "supersedes_page_no": None,
                "confirm": None,
            }

        page_no = self._next_page_no(screen["id"])
        page = self._insert_page(screen, page_no, selected, reason="initial",
                                 supersedes=None)
        self._record_delivery(screen["id"], page_no, selected)
        return self._result(screen, page, selected, repeated=False,
                            has_more=len(candidates) > len(selected))

    def confirm_page(self, screen: dict, body: dict) -> dict:
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象", code="invalid_body")
        page_no = _positive_int(body.get("page_no"), "page_no")
        page_row = self.conn.execute(
            "SELECT * FROM broadcast_page WHERE screen_id=? AND page_no=?",
            (screen["id"], page_no)).fetchone()
        if page_row is None:
            raise NotFound(f"屏幕 {screen['id']} 没有页号 {page_no}",
                           code="page_not_found")
        page = dict(page_row)
        ops = json.loads(page["ops_json"])

        if page["status"] == "confirmed":
            return {
                "screen_id": screen["id"],
                "page_no": page_no,
                "status": "confirmed",
                "confirmed": True,
                "replayed": True,
                "operation_count": len(ops),
                "confirmed_at": page["confirmed_at"],
            }

        if page["status"] == "void":
            pending = self.conn.execute(
                "SELECT page_no FROM broadcast_page WHERE screen_id=? "
                "AND status='pending'", (screen["id"],)).fetchone()
            raise PageVoidError(
                f"页 {page_no} 已作废，不能推进确认进度",
                details={"screen_id": screen["id"], "page_no": page_no,
                         "void_reason": page["void_reason"],
                         "pending_page_no": None if pending is None
                         else int(pending["page_no"]),
                         "next_action": "POST /api/screens/claim"},
                code="broadcast_page_void")

        bc = self._broadcast(int(screen["broadcast_id"]))
        current = self.current_rows(bc)
        if not self._page_is_current(ops, current):
            # 标记由 Api 层在捕获 PageStaleError 后提交；这里先落 DML。
            self.conn.execute(
                """UPDATE broadcast_page
                   SET status='void', void_reason='stale_at_confirm',
                       voided_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
                   WHERE id=? AND status='pending'""", (page["id"],))
            raise PageStaleError(
                f"页 {page_no} 中的操作已过时，旧页已作废；请重新领取纠正页",
                details={"screen_id": screen["id"], "page_no": page_no,
                         "void_reason": "stale_at_confirm",
                         "next_action": "POST /api/screens/claim"},
                code="broadcast_page_stale")

        for op in ops:
            key = op["key"]
            if op["op"] == "upsert":
                row_json = canonical_json(op["row"])
                self.conn.execute(
                    """INSERT INTO broadcast_screen_row
                       (screen_id,row_key,state,row_json,page_no,updated_at)
                       VALUES(?,?, 'active', ?, ?,
                              strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                       ON CONFLICT(screen_id,row_key) DO UPDATE SET
                         state='active', row_json=excluded.row_json,
                         page_no=excluded.page_no,
                         updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')""",
                    (screen["id"], key, row_json, page_no))
            else:
                self.conn.execute(
                    """INSERT INTO broadcast_screen_row
                       (screen_id,row_key,state,row_json,page_no,updated_at)
                       VALUES(?,?, 'tombstone', NULL, ?,
                              strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                       ON CONFLICT(screen_id,row_key) DO UPDATE SET
                         state='tombstone', row_json=NULL,
                         page_no=excluded.page_no,
                         updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')""",
                    (screen["id"], key, page_no))

        self.conn.execute(
            """UPDATE broadcast_page SET status='confirmed',
               confirmed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
               WHERE id=? AND status='pending'""", (page["id"],))
        self.conn.execute(
            "UPDATE broadcast_screen SET confirmed_page_no=? WHERE id=?",
            (page_no, screen["id"]))
        confirmed_at = self.conn.execute(
            "SELECT confirmed_at FROM broadcast_page WHERE id=?",
            (page["id"],)).fetchone()[0]
        return {
            "screen_id": screen["id"],
            "page_no": page_no,
            "status": "confirmed",
            "confirmed": True,
            "replayed": False,
            "operation_count": len(ops),
            "applied_keys": [op["key"] for op in ops],
            "confirmed_at": confirmed_at,
        }


def hmac_compare(a: str, b: str) -> bool:
    import hmac
    return hmac.compare_digest(a, b)
