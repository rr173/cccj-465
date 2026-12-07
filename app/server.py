# -*- coding: utf-8 -*-
"""HTTP 后端（仅标准库：http.server + sqlite3 + json）。

本地入口（默认 http://127.0.0.1:8080）：
  GET  /api/health
  POST /api/participants        {"name": "..."}
  POST /api/devices             {"device_key","name","drift_num","drift_den"}
  POST /api/calibrations        {"device_key","local_time","low","high"}
  POST /api/controls            {"code","name","kind":"checkpoint|alternate"}
  POST /api/routes              {"name","version","sequence":[control_code...]}
  POST /api/diversions          {"route_name","effect_time","grace"}
  POST /api/receipts            多设备证据/补证/替换（见下）
  POST /api/adjudicate          {"pid","route_name"} 裁定并签认
  GET  /api/verdict?pid=&route_name=
  GET  /api/certifications?pid=&route_name=
  GET  /api/visits?pid=
  GET  /api/state               全量只读快照（便于重放核对）

赛后奖金结算（金额单位均为分；写操作须带 request_id 幂等编号）：
  POST /api/settlements                         开立结算（固定名单/路线/赛段/名次奖金）
  GET  /api/settlements                         结算列表
  GET  /api/settlements/<sid>                   结算配置与当前榜版
  POST /api/settlements/<sid>/boards            赛务发布新一版奖金榜
  GET  /api/settlements/<sid>/boards            榜版列表
  GET  /api/settlements/<sid>/boards/<bid>      原样查回历史榜（名次/金额/签认依据）
  GET  /api/settlements/<sid>/accounts          当前每人应得/在途/净额/待付/可追收+池可用
  POST /api/settlements/<sid>/batches          财务按有效榜版提交付款批次（整批校验）
  GET  /api/settlements/<sid>/batches           批次与行（含回执/退回）
  POST /api/bank-receipts                       模拟银行回执：{line_no,result:paid|rejected}
  GET  /api/payment-lines/<line_no>             单行详情（回执与退回原记录）
  POST /api/refunds                             登记实收退回：{line_no,amount}
  GET  /api/settlements/<sid>/refunds           退回记录

接驳联程订位（时间为整场整数分钟；写操作须带 request_id，详见 docs/shuttle.md）：
  POST /api/shuttles                           开立接驳场 {transfer_minutes}
  GET  /api/shuttles                           场次列表
  GET  /api/shuttles/<sid>                     全场快照
  POST /api/shuttles/<sid>/buses               登记班车 {bus_no,seats,stops[]}
  GET  /api/shuttles/<sid>/buses               班车停靠时刻
  POST /api/shuttles/<sid>/estimates           更新未报站预计时刻 {updates[]}
  POST /api/shuttles/<sid>/bookings            组订位 {group,size,origin,
                                                 destination,earliest,latest}
  GET  /api/shuttles/<sid>/bookings[/<no>]     预订/腿明细
  POST /api/shuttles/<sid>/reports             依序报站 {bus_no,stop,
                                                 actual_minute,boarded[],updates?}
  GET  /api/shuttles/<sid>/groups[/<g>]        各组已乘/在乘/后续/待安置视图
  GET  /api/shuttles/<sid>/capacity            各班各段剩余座位与占用者
  GET  /api/shuttles/<sid>/ops                 连续 seq 办理顺序日志

成绩播报（详见 docs/broadcast.md；赛务侧与屏端凭据接口分离）：
  POST /api/broadcasts                         开通播报 {route_name,seg_indices[]}
  GET  /api/broadcasts[/<bid>]                 播报列表/详情（赛务侧）
  POST /api/broadcasts/<bid>/consents          登记同意与展示名
  POST /api/broadcasts/<bid>/consents/withdraw 撤回同意
  POST /api/broadcasts/<bid>/screens           开通屏幕，返回一次性凭据
  GET  /api/broadcasts/<bid>/screens[/<sid>]   屏幕/页/投递对账（赛务侧）
  GET  /api/screens/me                         屏端查自身进度（Bearer 凭据）
  POST /api/screens/claim                      屏端领取差量页
  POST /api/screens/confirm                    屏端整页确认 {page_no}

receipts 报文：
  {"participant": 名称或pid, "receipts":[
     {"device_key","local_time","control_code","visit_no","source_key",
      "replaces": 可选，被替换的旧 source_key}]}
- 同 (participant, source_key) 重复上报是幂等的，不会产生新到访；
- replaces 必须由同一设备责任人（device_key 相同）提交，旧记录立即退出
  当前计算（is_current=0）；其余补证与现有事实同时约束。

并发：所有写操作与裁定在应用层同一把全局锁内串行，
因此“补证”和“确认”并发时仍按同一套裁定规则给出确定结果。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from .db import Database
from .adjudication import adjudicate_participant, reconcile_certifications
from .settlement import (
    SettlementService, SettlementApiError, BadRequest, Conflict,
)
from .shuttle import ShuttleService
from .broadcast import BroadcastService, PageStaleError


class Api:
    def __init__(self, db: Database):
        self.db = db
        self.global_lock = threading.RLock()
        self.settlement = SettlementService(db)
        self.shuttle = ShuttleService(db)
        self.broadcast = BroadcastService(db)

    # ------------------------------------------------------------------ #
    # 写请求编号幂等包装：同 (scope, request_id) 同内容重放取原结果，
    # 同号改内容报 409；业务写入与幂等台账在同一事务内提交/回滚。
    # ------------------------------------------------------------------ #
    def settlement_write(self, scope: str, body: dict, fn):
        request_id = body.get("request_id") if isinstance(body, dict) else None
        if not isinstance(request_id, str) or not request_id.strip():
            raise BadRequest("写操作必须携带非空 request_id（请求编号）",
                             code="request_id_required")
        request_id = request_id.strip()
        body_hash = hashlib.sha256(
            json.dumps(body, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")).encode("utf-8")).hexdigest()
        with self.global_lock:
            row = self.db.conn.execute(
                "SELECT body_hash, response_json FROM write_request "
                "WHERE scope=? AND request_id=?", (scope, request_id)).fetchone()
            if row is not None:
                if row["body_hash"] != body_hash:
                    raise Conflict(
                        f"请求编号 {request_id} 已使用且请求内容不同",
                        code="request_id_conflict",
                        details={"scope": scope, "request_id": request_id})
                return json.loads(row["response_json"])
            try:
                result = fn(body)
                self.db.conn.execute(
                    "INSERT INTO write_request(scope,request_id,body_hash,"
                    "response_json) VALUES (?,?,?,?)",
                    (scope, request_id, body_hash,
                     json.dumps(result, ensure_ascii=False, sort_keys=True)))
                self.db.commit()
                return result
            except Exception:
                self.db.rollback()
                raise

    # ---- 赛后奖金结算 HTTP 入口（写） ---------------------------------- #
    def stl_create(self, body: dict) -> dict:
        return self.settlement_write(
            "POST /api/settlements", body, self.settlement.create_settlement)

    def stl_publish(self, sid: int, body: dict) -> dict:
        return self.settlement_write(
            f"POST /api/settlements/{sid}/boards", body,
            lambda b: self.settlement.publish_board(sid, b))

    def stl_submit_batch(self, sid: int, body: dict) -> dict:
        return self.settlement_write(
            f"POST /api/settlements/{sid}/batches", body,
            lambda b: self.settlement.submit_batch(sid, b))

    def stl_report_receipt(self, body: dict) -> dict:
        return self.settlement_write(
            "POST /api/bank-receipts", body, self.settlement.report_receipt)

    def stl_register_refund(self, body: dict) -> dict:
        return self.settlement_write(
            "POST /api/refunds", body, self.settlement.register_refund)

    # ---- 赛后奖金结算 HTTP 入口（读，均在全局锁内快照） ----------------- #
    def stl_list(self) -> dict:
        with self.global_lock:
            return self.settlement.list_settlements()

    def stl_get(self, sid: int) -> dict:
        with self.global_lock:
            return self.settlement.get_settlement(sid)

    def stl_boards(self, sid: int) -> dict:
        with self.global_lock:
            return self.settlement.list_boards(sid)

    def stl_board(self, sid: int, bid: int) -> dict:
        with self.global_lock:
            return self.settlement.get_board(sid, bid)

    def stl_accounts(self, sid: int) -> dict:
        with self.global_lock:
            return self.settlement.accounts(sid)

    def stl_batches(self, sid: int) -> dict:
        with self.global_lock:
            return self.settlement.list_batches(sid)

    def stl_refunds(self, sid: int) -> dict:
        with self.global_lock:
            return self.settlement.list_refunds(sid)

    def stl_line(self, line_no: str) -> dict:
        with self.global_lock:
            return self.settlement.get_line(line_no)

    # ---- 接驳联程订位 HTTP 入口（写，统一 request_id 幂等包装） ---------- #
    def shl_open(self, body: dict) -> dict:
        return self.settlement_write(
            "POST /api/shuttles", body, self.shuttle.create_event)

    def shl_register_bus(self, sid: int, body: dict) -> dict:
        return self.settlement_write(
            f"POST /api/shuttles/{sid}/buses", body,
            lambda b: self.shuttle.register_bus(sid, b))

    def shl_update_estimates(self, sid: int, body: dict) -> dict:
        return self.settlement_write(
            f"POST /api/shuttles/{sid}/estimates", body,
            lambda b: self.shuttle.update_estimates(sid, b))

    def shl_create_booking(self, sid: int, body: dict) -> dict:
        return self.settlement_write(
            f"POST /api/shuttles/{sid}/bookings", body,
            lambda b: self.shuttle.create_booking(sid, b))

    def shl_report(self, sid: int, body: dict) -> dict:
        return self.settlement_write(
            f"POST /api/shuttles/{sid}/reports", body,
            lambda b: self.shuttle.report_stop(sid, b))

    # ---- 接驳联程订位 HTTP 入口（读，均在全局锁内快照） ----------------- #
    def shl_list(self) -> dict:
        with self.global_lock:
            return self.shuttle.list_events()

    def shl_get(self, sid: int) -> dict:
        with self.global_lock:
            return self.shuttle.get_event(sid)

    def shl_buses(self, sid: int) -> dict:
        with self.global_lock:
            return self.shuttle.list_buses(sid)

    def shl_capacity(self, sid: int) -> dict:
        with self.global_lock:
            return self.shuttle.capacity(sid)

    def shl_groups(self, sid: int) -> dict:
        with self.global_lock:
            return self.shuttle.list_groups(sid)

    def shl_group(self, sid: int, token: str) -> dict:
        with self.global_lock:
            return self.shuttle.get_group(sid, token)

    def shl_bookings(self, sid: int) -> dict:
        with self.global_lock:
            return self.shuttle.list_bookings(sid)

    def shl_booking(self, sid: int, ref: str) -> dict:
        with self.global_lock:
            return self.shuttle.get_booking(sid, ref)

    def shl_ops(self, sid: int) -> dict:
        with self.global_lock:
            return self.shuttle.list_ops(sid)

    # ---- 成绩播报：赛务侧写（可选 request_id 幂等） -------------------- #
    def bc_write(self, scope: str, body: dict, fn):
        request_id = body.get("request_id") if isinstance(body, dict) else None
        if isinstance(request_id, str) and request_id.strip():
            return self.settlement_write(scope, body, fn)
        with self.global_lock:
            try:
                result = fn(body)
                self.db.commit()
                return result
            except Exception:
                self.db.rollback()
                raise

    def bc_create(self, body: dict) -> dict:
        return self.bc_write("POST /api/broadcasts", body,
                             self.broadcast.create_broadcast)

    def bc_register_consent(self, bid: int, body: dict) -> dict:
        return self.bc_write(f"POST /api/broadcasts/{bid}/consents", body,
                             lambda b: self.broadcast.register_consent(bid, b))

    def bc_withdraw_consent(self, bid: int, body: dict) -> dict:
        return self.bc_write(
            f"POST /api/broadcasts/{bid}/consents/withdraw", body,
            lambda b: self.broadcast.withdraw_consent(bid, b))

    def bc_create_screen(self, bid: int, body: dict) -> dict:
        return self.bc_write(f"POST /api/broadcasts/{bid}/screens", body,
                             lambda b: self.broadcast.create_screen(bid, b))

    # ---- 成绩播报：赛务侧读 ------------------------------------------- #
    def bc_list(self) -> dict:
        with self.global_lock:
            return self.broadcast.list_broadcasts()

    def bc_get(self, bid: int) -> dict:
        with self.global_lock:
            return self.broadcast.get_broadcast(bid)

    def bc_screens(self, bid: int) -> dict:
        with self.global_lock:
            return self.broadcast.list_screens(bid)

    def bc_screen_ops(self, bid: int, sid: int) -> dict:
        with self.global_lock:
            return self.broadcast.get_screen_ops(bid, sid)

    # ---- 成绩播报：屏端凭据接口（每屏独立 token） ---------------------- #
    def screen_me(self, headers) -> dict:
        with self.global_lock:
            screen = self.broadcast.authenticate_screen(headers)
            return self.broadcast.screen_me(screen)

    def screen_claim(self, headers, body: dict) -> dict:
        with self.global_lock:
            screen = self.broadcast.authenticate_screen(headers)
            try:
                result = self.broadcast.claim_page(screen, body)
                self.db.commit()
                return result
            except Exception:
                self.db.rollback()
                raise

    def screen_confirm(self, headers, body: dict) -> dict:
        with self.global_lock:
            screen = self.broadcast.authenticate_screen(headers)
            try:
                result = self.broadcast.confirm_page(screen, body)
                self.db.commit()
                return result
            except PageStaleError:
                # 服务已把过时页标记为 void；这个状态必须随 409 一起落库。
                self.db.commit()
                raise
            except Exception:
                self.db.rollback()
                raise

    # ------------------------------------------------------------------ #
    # 小工具
    # ------------------------------------------------------------------ #
    def _one(self, sql, args=()):
        row = self.db.conn.execute(sql, args).fetchone()
        if row is None:
            raise LookupError("not_found")
        return row

    def _resolve_participant(self, token) -> int:
        if isinstance(token, int) or (isinstance(token, str) and token.isdigit()):
            return self._one("SELECT pid FROM participant WHERE pid=?",
                             (int(token),))["pid"]
        return self._one("SELECT pid FROM participant WHERE name=?",
                         (token,))["pid"]

    def _device_id(self, key: str) -> int:
        return self._one("SELECT id FROM device WHERE device_key=?",
                         (key,))["id"]

    def _control_id(self, code: str) -> int:
        return self._one("SELECT id FROM control WHERE code=?",
                         (code,))["id"]

    # ------------------------------------------------------------------ #
    # 各入口
    # ------------------------------------------------------------------ #
    def create_participant(self, body: dict) -> dict:
        with self.global_lock:
            cur = self.db.conn.execute(
                "INSERT INTO participant(name) VALUES (?)", (body["name"],))
            self.db.commit()
            return {"pid": cur.lastrowid, "name": body["name"]}

    def create_device(self, body: dict) -> dict:
        num = int(body.get("drift_num", 0))
        den = int(body.get("drift_den", 1))
        if den <= 0 or num < 0:
            raise ValueError("drift_num>=0 且 drift_den>0")
        with self.global_lock:
            cur = self.db.conn.execute(
                "INSERT INTO device(device_key,name,drift_num,drift_den)"
                " VALUES (?,?,?,?)",
                (body["device_key"], body["name"], num, den))
            self.db.commit()
            return {"device_id": cur.lastrowid, **body,
                    "drift_num": num, "drift_den": den}

    def add_calibration(self, body: dict) -> dict:
        with self.global_lock:
            did = self._device_id(body["device_key"])
            low, high = int(body["low"]), int(body["high"])
            if low > high:
                raise ValueError("low > high")
            cur = self.db.conn.execute(
                "INSERT INTO calibration(device_id,local_time,low,high)"
                " VALUES (?,?,?,?)",
                (did, int(body["local_time"]), low, high))
            self.db.commit()
            return {"calibration_id": cur.lastrowid, **body}

    def create_control(self, body: dict) -> dict:
        if body["kind"] not in ("checkpoint", "alternate"):
            raise ValueError("kind 必须是 checkpoint 或 alternate")
        with self.global_lock:
            cur = self.db.conn.execute(
                "INSERT INTO control(code,name,kind) VALUES (?,?,?)",
                (body["code"], body["name"], body["kind"]))
            self.db.commit()
            return {"control_id": cur.lastrowid, **body}

    def create_route(self, body: dict) -> dict:
        with self.global_lock:
            seq = body["sequence"]
            for pos, code in enumerate(seq):
                cid = self._control_id(code)
                self.db.conn.execute(
                    "INSERT INTO route(name,version,position,control_id)"
                    " VALUES (?,?,?,?)",
                    (body["name"], body["version"], pos, cid))
            self.db.commit()
            return {"name": body["name"], "version": body["version"],
                    "sequence": seq}

    def set_diversion(self, body: dict) -> dict:
        with self.global_lock:
            # 校验路线存在
            self._one("SELECT DISTINCT name FROM route WHERE name=?",
                      (body["route_name"],))
            self.db.conn.execute(
                "INSERT INTO diversion(route_name,effect_time,grace)"
                " VALUES (?,?,?)"
                " ON CONFLICT(route_name) DO UPDATE SET"
                " effect_time=excluded.effect_time, grace=excluded.grace",
                (body["route_name"], int(body["effect_time"]),
                 int(body.get("grace", 0))))
            self.db.commit()
            return body

    def submit_receipts(self, body: dict) -> dict:
        pid = self._resolve_participant(body["participant"])
        receipts = body["receipts"]
        accepted, replaced, duplicates = [], [], []
        with self.global_lock:
            for rc in receipts:
                did = self._device_id(rc["device_key"])
                cid = self._control_id(rc["control_code"])
                lt = int(rc["local_time"])
                vno = int(rc["visit_no"])
                skey = rc["source_key"]
                replaced_id = None

                # 明确替换：仅同一设备责任人可替换同一来源记录
                if rc.get("replaces"):
                    old = self.db.conn.execute(
                        "SELECT * FROM receipt WHERE participant_id=? AND source_key=?",
                        (pid, rc["replaces"])).fetchone()
                    if old is None:
                        raise LookupError(
                            f"replaces target not found: {rc['replaces']}")
                    if old["device_id"] != did:
                        raise PermissionError(
                            "只有同一设备责任人可以替换其来源记录")
                    replaced_id = old["id"]
                    self.db.conn.execute(
                        "UPDATE receipt SET is_current=0 WHERE id=?",
                        (replaced_id,))
                    # 被替换记录若占着同 source_key 唯一约束，先让出键名
                    if old["source_key"] == skey:
                        self.db.conn.execute(
                            "UPDATE receipt SET source_key=source_key||'#retired-'||id"
                            " WHERE id=?", (replaced_id,))
                    replaced.append({"source_key": rc["replaces"],
                                     "receipt_id": replaced_id})

                existing = self.db.conn.execute(
                    "SELECT id FROM receipt WHERE participant_id=? AND source_key=?",
                    (pid, skey)).fetchone()
                if existing is not None:
                    # 重复上报：幂等，不产生新到访、不改替换状态
                    duplicates.append({"source_key": skey,
                                       "receipt_id": existing["id"]})
                    continue

                cur = self.db.conn.execute(
                    """INSERT INTO receipt
                       (participant_id,device_id,local_time,control_id,
                        visit_no,source_key,replaced_by)
                       VALUES (?,?,?,?,?,?,?)""",
                    (pid, did, lt, cid, vno, skey, replaced_id))
                accepted.append({"source_key": skey,
                                 "receipt_id": cur.lastrowid,
                                 "visit_no": vno,
                                 "control_code": rc["control_code"]})
            self.db.commit()
            return {"pid": pid, "accepted": accepted,
                    "replaced": replaced, "duplicates": duplicates}

    def adjudicate(self, body: dict) -> dict:
        pid = self._resolve_participant(body["pid"])
        route_name = body["route_name"]
        with self.global_lock:
            verdict = adjudicate_participant(self.db.conn, pid, route_name)
            if not verdict["ok"]:
                return verdict
            actions = reconcile_certifications(
                self.db.conn, pid, route_name, verdict)
            self.db.commit()
            return self._public_verdict(verdict, actions)

    def verdict(self, pid_tok, route_name) -> dict:
        pid = self._resolve_participant(pid_tok)
        with self.global_lock:
            verdict = adjudicate_participant(self.db.conn, pid, route_name)
            if not verdict["ok"]:
                return verdict
            return self._public_verdict(verdict, actions=None)

    def certifications(self, pid_tok, route_name=None) -> dict:
        pid = self._resolve_participant(pid_tok)
        with self.global_lock:
            sql = "SELECT * FROM certification WHERE participant_id=?"
            args: list = [pid]
            if route_name:
                sql += " AND route_name=?"
                args.append(route_name)
            sql += " ORDER BY route_name, seg_index"
            rows = [dict(r) for r in self.db.conn.execute(sql, args).fetchall()]
            return {"pid": pid, "certifications": rows}

    def visits(self, pid_tok) -> dict:
        pid = self._resolve_participant(pid_tok)
        with self.global_lock:
            rows = self.db.conn.execute(
                """SELECT visit_no, c.code AS control_code,
                          GROUP_CONCAT(r.id) AS receipt_ids
                   FROM receipt r JOIN control c ON c.id=r.control_id
                   WHERE participant_id=? AND is_current=1
                   GROUP BY visit_no, c.code ORDER BY visit_no""",
                (pid,)).fetchall()
            return {"pid": pid, "visits": [dict(r) for r in rows]}

    def state(self) -> dict:
        def rows(table):
            return [dict(r) for r in self.db.conn.execute(
                f"SELECT * FROM {table}").fetchall()]
        with self.global_lock:
            return {t: rows(t) for t in (
                "participant", "device", "calibration", "control", "route",
                "diversion", "receipt", "certification",
                "settlement", "settlement_participant", "board_version",
                "board_entry", "board_exclusion", "payment_batch",
                "payment_line", "bank_receipt", "refund", "write_request",
                "shuttle_event", "shuttle_bus", "shuttle_stop",
                "shuttle_group", "shuttle_booking", "shuttle_leg",
                "shuttle_op", "broadcast_event", "broadcast_consent",
                "broadcast_screen", "broadcast_page",
                "broadcast_screen_row", "broadcast_row_delivery")}

    @staticmethod
    def _public_verdict(verdict: dict, actions) -> dict:
        out = {k: v for k, v in verdict.items() if not k.startswith("_")}
        if actions is not None:
            out["certification_actions"] = actions
        return out


class Handler(BaseHTTPRequestHandler):
    server_version = "OrienteeringBackend/1.0"

    def _send(self, code: int, payload) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def _error_response(self, exc: Exception) -> None:
        if isinstance(exc, SettlementApiError):
            self._send(exc.status_code, exc.payload())
        elif isinstance(exc, LookupError):
            self._send(404, {"error": "not_found", "message": str(exc)})
        elif isinstance(exc, PermissionError):
            self._send(403, {"error": "permission_denied", "message": str(exc)})
        elif isinstance(exc, (ValueError, KeyError, TypeError)):
            self._send(400, {"error": type(exc).__name__, "message": str(exc)})
        else:  # 防御性兜底
            self._send(500, {"error": f"{type(exc).__name__}: {exc}"})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        api: Api = self.server.api  # type: ignore[attr-defined]
        try:
            # 路径模式（先具体后宽泛）
            m_board = re.fullmatch(r"/api/settlements/(\d+)/boards/(\d+)", path)
            m_boards = re.fullmatch(r"/api/settlements/(\d+)/boards", path)
            m_settlement = re.fullmatch(r"/api/settlements/(\d+)", path)
            m_accounts = re.fullmatch(r"/api/settlements/(\d+)/accounts", path)
            m_batches = re.fullmatch(r"/api/settlements/(\d+)/batches", path)
            m_refunds = re.fullmatch(r"/api/settlements/(\d+)/refunds", path)
            m_line = re.fullmatch(r"/api/payment-lines/([A-Za-z0-9_-]+)", path)

            # ---- 接驳联程订位路径模式（先具体后宽泛） ----
            m_sh_booking = re.fullmatch(
                r"/api/shuttles/(\d+)/bookings/([A-Za-z0-9_-]+)", path)
            m_sh_group = re.fullmatch(
                r"/api/shuttles/(\d+)/groups/([^/]+)", path)
            m_sh_buses = re.fullmatch(r"/api/shuttles/(\d+)/buses", path)
            m_sh_capacity = re.fullmatch(r"/api/shuttles/(\d+)/capacity", path)
            m_sh_groups = re.fullmatch(r"/api/shuttles/(\d+)/groups", path)
            m_sh_bookings = re.fullmatch(r"/api/shuttles/(\d+)/bookings", path)
            m_sh_ops = re.fullmatch(r"/api/shuttles/(\d+)/ops", path)
            m_sh_event = re.fullmatch(r"/api/shuttles/(\d+)", path)

            # ---- 成绩播报路径模式 ----
            m_bc_screen_ops = re.fullmatch(
                r"/api/broadcasts/(\d+)/screens/(\d+)", path)
            m_bc_screens = re.fullmatch(r"/api/broadcasts/(\d+)/screens", path)
            m_bc = re.fullmatch(r"/api/broadcasts/(\d+)", path)

            if path == "/api/health":
                self._send(200, {"status": "ok"})
            elif path == "/api/verdict":
                self._send(200, api.verdict(q["pid"], q["route_name"]))
            elif path == "/api/certifications":
                self._send(200, api.certifications(
                    q["pid"], q.get("route_name")))
            elif path == "/api/visits":
                self._send(200, api.visits(q["pid"]))
            elif path == "/api/state":
                self._send(200, api.state())
            # ---- 赛后奖金结算只读接口 ----
            elif path == "/api/settlements":
                self._send(200, api.stl_list())
            elif m_board:
                self._send(200, api.stl_board(
                    int(m_board.group(1)), int(m_board.group(2))))
            elif m_boards:
                self._send(200, api.stl_boards(int(m_boards.group(1))))
            elif m_accounts:
                self._send(200, api.stl_accounts(int(m_accounts.group(1))))
            elif m_batches:
                self._send(200, api.stl_batches(int(m_batches.group(1))))
            elif m_refunds:
                self._send(200, api.stl_refunds(int(m_refunds.group(1))))
            elif m_settlement:
                self._send(200, api.stl_get(int(m_settlement.group(1))))
            elif m_line:
                self._send(200, api.stl_line(m_line.group(1)))
            # ---- 接驳联程订位只读接口 ----
            elif path == "/api/shuttles":
                self._send(200, api.shl_list())
            elif m_sh_booking:
                self._send(200, api.shl_booking(
                    int(m_sh_booking.group(1)), m_sh_booking.group(2)))
            elif m_sh_group:
                self._send(200, api.shl_group(
                    int(m_sh_group.group(1)), m_sh_group.group(2)))
            elif m_sh_buses:
                self._send(200, api.shl_buses(int(m_sh_buses.group(1))))
            elif m_sh_capacity:
                self._send(200, api.shl_capacity(int(m_sh_capacity.group(1))))
            elif m_sh_groups:
                self._send(200, api.shl_groups(int(m_sh_groups.group(1))))
            elif m_sh_bookings:
                self._send(200, api.shl_bookings(int(m_sh_bookings.group(1))))
            elif m_sh_ops:
                self._send(200, api.shl_ops(int(m_sh_ops.group(1))))
            elif m_sh_event:
                self._send(200, api.shl_get(int(m_sh_event.group(1))))
            # ---- 成绩播报只读接口（赛务侧；屏端只有 /api/screens/*） ----
            elif path == "/api/screens/me":
                self._send(200, api.screen_me(self.headers))
            elif path == "/api/broadcasts":
                self._send(200, api.bc_list())
            elif m_bc_screen_ops:
                self._send(200, api.bc_screen_ops(
                    int(m_bc_screen_ops.group(1)),
                    int(m_bc_screen_ops.group(2))))
            elif m_bc_screens:
                self._send(200, api.bc_screens(int(m_bc_screens.group(1))))
            elif m_bc:
                self._send(200, api.bc_get(int(m_bc.group(1))))
            else:
                self._send(404, {"error": "unknown_endpoint", "path": path})
        except Exception as exc:  # 统一错误映射
            self._error_response(exc)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        api: Api = self.server.api  # type: ignore[attr-defined]
        legacy_routes = {
            "/api/participants": api.create_participant,
            "/api/devices": api.create_device,
            "/api/calibrations": api.add_calibration,
            "/api/controls": api.create_control,
            "/api/routes": api.create_route,
            "/api/diversions": api.set_diversion,
            "/api/receipts": api.submit_receipts,
            "/api/adjudicate": api.adjudicate,
        }
        try:
            body = self._body()
            # 支持 X-Request-Id 头作为请求编号来源（体字段优先）
            if isinstance(body, dict):
                header_rid = self.headers.get("X-Request-Id")
                if header_rid and not body.get("request_id"):
                    body["request_id"] = header_rid

            if path == "/api/settlements":
                result = api.stl_create(body)
            elif re.fullmatch(r"/api/settlements/\d+/boards", path):
                sid = int(path.split("/")[3])
                result = api.stl_publish(sid, body)
            elif re.fullmatch(r"/api/settlements/\d+/batches", path):
                sid = int(path.split("/")[3])
                result = api.stl_submit_batch(sid, body)
            elif path == "/api/bank-receipts":
                result = api.stl_report_receipt(body)
            elif path == "/api/refunds":
                result = api.stl_register_refund(body)
            # ---- 接驳联程订位写接口（request_id 幂等包装在 Api 层） ----
            elif path == "/api/shuttles":
                result = api.shl_open(body)
            elif re.fullmatch(r"/api/shuttles/\d+/buses", path):
                sid = int(path.split("/")[3])
                result = api.shl_register_bus(sid, body)
            elif re.fullmatch(r"/api/shuttles/\d+/estimates", path):
                sid = int(path.split("/")[3])
                result = api.shl_update_estimates(sid, body)
            elif re.fullmatch(r"/api/shuttles/\d+/bookings", path):
                sid = int(path.split("/")[3])
                result = api.shl_create_booking(sid, body)
            elif re.fullmatch(r"/api/shuttles/\d+/reports", path):
                sid = int(path.split("/")[3])
                result = api.shl_report(sid, body)
            # ---- 成绩播报：赛务开通/同意/撤回/屏幕凭据 ----
            elif path == "/api/broadcasts":
                result = api.bc_create(body)
            elif re.fullmatch(r"/api/broadcasts/\d+/consents/withdraw", path):
                bid = int(path.split("/")[3])
                result = api.bc_withdraw_consent(bid, body)
            elif re.fullmatch(r"/api/broadcasts/\d+/consents", path):
                bid = int(path.split("/")[3])
                result = api.bc_register_consent(bid, body)
            elif re.fullmatch(r"/api/broadcasts/\d+/screens", path):
                bid = int(path.split("/")[3])
                result = api.bc_create_screen(bid, body)
            # ---- 成绩播报：屏端凭独立凭据领页/确认 ----
            elif path == "/api/screens/claim":
                result = api.screen_claim(self.headers, body)
            elif path == "/api/screens/confirm":
                result = api.screen_confirm(self.headers, body)
            elif path in legacy_routes:
                # 现有赛段签认等入口保持原行为；若带 request_id 则同样幂等
                if isinstance(body, dict) and body.get("request_id"):
                    rid = body["request_id"]
                    result = api.settlement_write(
                        f"POST {path}#{rid}", body, legacy_routes[path])
                else:
                    result = legacy_routes[path](body)
            else:
                self._send(404, {"error": "unknown_endpoint", "path": path})
                return
            self._send(200, result)
        except Exception as exc:  # 统一错误映射
            self._error_response(exc)

    def log_message(self, fmt, *args) -> None:  # 精简日志
        import sys
        sys.stderr.write("[http] " + fmt % args + "\n")


def serve(db_path: str, host: str = "127.0.0.1", port: int = 8080) -> None:
    db = Database(db_path)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.api = Api(db)  # type: ignore[attr-defined]
    print(f"backend listening on http://{host}:{port} (db={db_path})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        db.close()
