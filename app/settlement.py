# -*- coding: utf-8 -*-
"""赛后奖金结算领域服务（仅标准库 + 现有 SQLite 连接）。

金额约定：所有金额均为非负整数“分”；付款行金额、退回金额必须为正整数。

核心规则（与任务规格逐条对应）：
- 一场结算开立时固定：参赛名单、已有路线与纳入计奖的赛段、各名次奖金额；
  奖金池 = 各名次奖金额之和。
- 赛务每次“明确发布”一版榜：取发布时名单内选手的现行赛段签认
  （certification 表当前行）；指定赛段全部 confirmed 才入榜；
  总秒数 = 各指定赛段 duration 之和，升序排列。
- 同总秒数并列，占用连续名次；并列组平分所占用名次的奖金之和；
  未设奖金的名次按 0；除不尽余分按 pid 升序各加 1 分。
- 每版榜的名次、金额、签认依据以 JSON 快照原样留档，可随时查回。
- 新批次只能引用当前有效（最新发布、active）榜版；批次一旦出单，
  收款人/金额/榜版固定；每行有独立 line_no。
- 提交批次时在同一事务内校验：每选手
  “本批合计 + 已有在途 + 实付净额 <= 当前应得”；
  全场“在途合计 + 实付净额合计 <= 奖金池”。任一行不合格整批拒绝、不留数据。
- 银行回执按 line_no 报整行 paid/rejected，可分次乱序；
  pending -> 终态；终态重报同结果记 duplicate，改报相反结果冲突。
  paid 计入实付；rejected 释放占用。
- 退回只能登记在收到退回之后，必须引用 paid 行；单笔不超过该行未退额，
  且不超过该收款人“实付净额高出当前应得”的部分。
- 当前账户视图给出每人应得/在途/实付净额/扣除在途尚需付款/可追收超额，
  以及奖金池实际可用额。未进当前榜者应得为 0，历史付款与退回仍可查。

并发与持久化：所有写方法由 Api.settlement_write 在 Api.global_lock 内
串行化并与幂等台账同一事务提交；本模块方法不自行 commit，由调用方
（HTTP 幂等包装或测试中的 Api 入口）统一提交，失败回滚。
"""
from __future__ import annotations

import json
from typing import Any

from .adjudication import _build_segments, _load_routes


# --------------------------------------------------------------------------- #
# 错误类型（由 HTTP 层映射状态码；进程内调用可直接捕获）
# --------------------------------------------------------------------------- #
class SettlementApiError(Exception):
    status_code = 400
    code = "settlement_error"

    def __init__(self, message: str, details: Any = None, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.details = details
        if code:
            self.code = code

    def payload(self) -> dict:
        out = {"error": self.code, "message": self.message}
        if self.details is not None:
            out["details"] = self.details
        return out


class BadRequest(SettlementApiError):
    status_code = 400
    code = "bad_request"


class NotFound(SettlementApiError):
    status_code = 404
    code = "not_found"


class Conflict(SettlementApiError):
    status_code = 409
    code = "conflict"


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _as_positive_fen(value: Any, field: str) -> int:
    """金额必须是正整数分（拒绝 bool、浮点、字符串、负数与 0）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadRequest(f"{field} 必须是正整数分", code="invalid_amount")
    if value <= 0:
        raise BadRequest(f"{field} 必须为正数（分）", code="invalid_amount")
    return value


def _as_nonneg_fen(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BadRequest(f"{field} 必须是非负整数分", code="invalid_amount")
    if value < 0:
        raise BadRequest(f"{field} 不能为负", code="invalid_amount")
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class SettlementService:
    """绑定一个 Database 连接；所有方法在调用方持有的全局锁内运行。"""

    def __init__(self, db):
        self.db = db
        self.conn = db.conn

    # ------------------------------------------------------------------ #
    # 通用取数
    # ------------------------------------------------------------------ #
    def _next_seq(self, name: str) -> int:
        self.conn.execute(
            "INSERT INTO app_sequence(name,next_val) VALUES(?,1) "
            "ON CONFLICT(name) DO UPDATE SET next_val=next_val+1",
            (name,))
        row = self.conn.execute(
            "SELECT next_val FROM app_sequence WHERE name=?", (name,)).fetchone()
        return int(row["next_val"])

    def _resolve_pid(self, token: Any) -> int:
        if isinstance(token, bool):
            raise BadRequest("参赛选手标识无效", code="invalid_participant")
        if isinstance(token, int):
            pid = token
        elif isinstance(token, str) and token.strip().isdigit():
            pid = int(token.strip())
        elif isinstance(token, str):
            row = self.conn.execute(
                "SELECT pid FROM participant WHERE name=?", (token,)).fetchone()
            if row is None:
                raise NotFound(f"选手不存在: {token}", code="participant_not_found")
            return int(row["pid"])
        else:
            raise BadRequest("参赛选手必须是 pid 或姓名", code="invalid_participant")
        row = self.conn.execute(
            "SELECT pid FROM participant WHERE pid=?", (pid,)).fetchone()
        if row is None:
            raise NotFound(f"选手不存在: pid={pid}", code="participant_not_found")
        return pid

    def _get_settlement_row(self, sid: int):
        row = self.conn.execute(
            "SELECT * FROM settlement WHERE id=?", (sid,)).fetchone()
        if row is None:
            raise NotFound(f"结算不存在: id={sid}", code="settlement_not_found")
        return row

    def _get_board_row(self, sid: int, bid: int):
        row = self.conn.execute(
            "SELECT * FROM board_version WHERE id=?", (bid,)).fetchone()
        if row is None or row["settlement_id"] != sid:
            raise NotFound(f"榜版不存在: settlement={sid} board={bid}",
                            code="board_not_found")
        return row

    def _roster(self, sid: int) -> list[dict]:
        rows = self.conn.execute(
            """SELECT sp.pid AS pid, sp.position AS position, p.name AS name
               FROM settlement_participant sp JOIN participant p ON p.pid=sp.pid
               WHERE sp.settlement_id=? ORDER BY sp.position""", (sid,)).fetchall()
        return [dict(r) for r in rows]

    def _rank_prizes_map(self, stl_row) -> dict[int, int]:
        raw = json.loads(stl_row["rank_prizes"])
        if isinstance(raw, list):
            return {i + 1: _as_nonneg_fen(v, f"rank_prizes[{i}]")
                    for i, v in enumerate(raw)}
        if isinstance(raw, dict):
            out: dict[int, int] = {}
            for k, v in raw.items():
                try:
                    rank = int(k)
                except (TypeError, ValueError):
                    raise BadRequest("名次奖金的键必须是正整数名次",
                                     code="invalid_rank_prizes")
                if rank <= 0:
                    raise BadRequest("名次必须从 1 开始", code="invalid_rank_prizes")
                out[rank] = _as_nonneg_fen(v, f"rank_prizes[{k}]")
            return out
        raise BadRequest("rank_prizes 必须是数组或对象", code="invalid_rank_prizes")

    # ------------------------------------------------------------------ #
    # 开立结算
    # ------------------------------------------------------------------ #
    def create_settlement(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        route_name = body.get("route_name")
        if not isinstance(route_name, str) or not route_name.strip():
            raise BadRequest("route_name 必填（已有路线名）", code="missing_route")
        route_name = route_name.strip()
        route_row = self.conn.execute(
            "SELECT DISTINCT name FROM route WHERE name=?", (route_name,)).fetchone()
        if route_row is None:
            raise NotFound(f"路线不存在: {route_name}", code="route_not_found")

        # 赛段序号必须落在该路线实际切出的赛段范围内
        control_kind = {r["id"]: r["kind"]
                        for r in self.conn.execute("SELECT id, kind FROM control")}
        route_spec = _load_routes(self.conn).get(route_name)
        seg_count = len(_build_segments(route_spec, control_kind)) if route_spec else 0
        seg_input = body.get("segments")
        if not isinstance(seg_input, list) or not seg_input:
            raise BadRequest("segments 必须是非空赛段序号数组",
                             code="missing_segments")
        seg_indices: list[int] = []
        for item in seg_input:
            if isinstance(item, bool) or not isinstance(item, int):
                raise BadRequest("赛段序号必须是整数", code="invalid_segments")
            if item < 1 or item > seg_count:
                raise BadRequest(
                    f"赛段序号 {item} 超出路线 {route_name} 的 1..{seg_count}",
                    code="segment_out_of_range",
                    details={"route_segment_count": seg_count})
            if item not in seg_indices:
                seg_indices.append(item)
        seg_indices.sort()

        # 名次奖金额（先归一化校验，再存 JSON）
        prizes_raw = body.get("rank_prizes")
        if prizes_raw is None:
            raise BadRequest("rank_prizes 必填（各名次奖金额，单位分）",
                             code="missing_rank_prizes")
        prizes_for_store: dict[str, int]
        if isinstance(prizes_raw, list):
            prizes_norm = [_as_nonneg_fen(v, "rank_prizes") for v in prizes_raw]
            if not prizes_norm:
                raise BadRequest("rank_prizes 不能为空", code="invalid_rank_prizes")
            prizes_for_store = {str(i + 1): v for i, v in enumerate(prizes_norm)}
        elif isinstance(prizes_raw, dict):
            prizes_for_store = {}
            for k, v in prizes_raw.items():
                try:
                    rank = int(k)
                except (TypeError, ValueError):
                    raise BadRequest("名次奖金的键必须是正整数名次",
                                     code="invalid_rank_prizes")
                if rank <= 0:
                    raise BadRequest("名次必须从 1 开始", code="invalid_rank_prizes")
                prizes_for_store[str(rank)] = _as_nonneg_fen(
                    v, f"rank_prizes[{rank}]")
            if not prizes_for_store:
                raise BadRequest("rank_prizes 不能为空", code="invalid_rank_prizes")
        else:
            raise BadRequest("rank_prizes 必须是数组或对象",
                             code="invalid_rank_prizes")
        pool_total = sum(prizes_for_store.values())

        # 固定名单：解析为 pid 并按出现顺序去重
        roster_input = body.get("participants")
        if not isinstance(roster_input, list) or not roster_input:
            raise BadRequest("participants 必须是非空参赛名单（pid 或姓名）",
                             code="missing_participants")
        roster_pids: list[int] = []
        for token in roster_input:
            pid = self._resolve_pid(token)
            if pid not in roster_pids:
                roster_pids.append(pid)

        seq = self._next_seq("settlement")
        code = f"STL{seq:04d}"
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            name = f"{route_name} 赛后奖金结算 {code}"
        cur = self.conn.execute(
            """INSERT INTO settlement
               (code,name,route_name,seg_indices,rank_prizes,pool_total,
                status,request_id)
               VALUES (?,?,?,?,?,?,'open',?)""",
            (code, name.strip(), route_name,
             _canonical_json(seg_indices), _canonical_json(prizes_for_store),
             pool_total, body.get("request_id")))
        sid = int(cur.lastrowid)
        for pos, pid in enumerate(roster_pids, start=1):
            self.conn.execute(
                "INSERT INTO settlement_participant(settlement_id,pid,position)"
                " VALUES (?,?,?)", (sid, pid, pos))
        return self.get_settlement(sid)

    # ------------------------------------------------------------------ #
    # 发布榜版
    # ------------------------------------------------------------------ #
    def _build_rankings(self, stl_row) -> tuple[list[dict], list[dict]]:
        sid = int(stl_row["id"])
        seg_indices: list[int] = json.loads(stl_row["seg_indices"])
        prizes = self._rank_prizes_map(stl_row)
        roster = self._roster(sid)

        ranked: list[dict] = []
        excluded: list[dict] = []
        placeholders = ",".join("?" * len(seg_indices))

        for person in roster:
            pid = person["pid"]
            cert_rows = self.conn.execute(
                f"""SELECT seg_index, status, duration, route_version,
                           evidence_fp, updated_at
                    FROM certification
                    WHERE participant_id=? AND route_name=?
                      AND seg_index IN ({placeholders})""",
                (pid, stl_row["route_name"], *seg_indices)).fetchall()
            cert_by_idx = {r["seg_index"]: dict(r) for r in cert_rows}

            basis: list[dict] = []
            problems: list[dict] = []
            for idx in seg_indices:
                cert = cert_by_idx.get(idx)
                if cert is None:
                    problems.append({"seg_index": idx,
                                     "status": "missing",
                                     "reason": "no_certification"})
                    continue
                snap = {
                    "seg_index": idx,
                    "status": cert["status"],
                    "duration": cert["duration"],
                    "route_version": cert["route_version"],
                    "evidence_fp": cert["evidence_fp"],
                    "cert_updated_at": cert["updated_at"],
                }
                basis.append(snap)
                if cert["status"] != "confirmed" or cert["duration"] is None:
                    problems.append({
                        "seg_index": idx,
                        "status": cert["status"],
                        "reason": "segment_not_confirmed",
                        "duration": cert["duration"],
                        "route_version": cert["route_version"],
                    })
            if problems:
                excluded.append({
                    "pid": pid, "name": person["name"],
                    "reason": "designated_segments_not_all_confirmed",
                    "problems": problems,
                })
                continue

            total_seconds = sum(int(b["duration"]) for b in basis)
            ranked.append({
                "pid": pid, "name": person["name"],
                "total_seconds": total_seconds, "basis": basis,
            })

        # 总秒数升序；同秒数按 pid 升序作为稳定次序（余分分配也按 pid）
        ranked.sort(key=lambda r: (r["total_seconds"], r["pid"]))

        rankings: list[dict] = []
        i = 0
        rank_cursor = 1
        while i < len(ranked):
            j = i + 1
            while j < len(ranked) and ranked[j]["total_seconds"] == ranked[i]["total_seconds"]:
                j += 1
            group = ranked[i:j]
            group_size = len(group)
            rank_start = rank_cursor
            rank_end = rank_cursor + group_size - 1
            occupied = list(range(rank_start, rank_end + 1))
            group_prize = sum(prizes.get(r, 0) for r in occupied)
            base, remainder = divmod(group_prize, group_size)
            # 余分按选手 ID 升序各加 1 分
            bonus_pids = {g["pid"] for g in sorted(group, key=lambda g: g["pid"])[:remainder]}
            per_rank_prize = {str(r): prizes.get(r, 0) for r in occupied}
            for g in group:
                bonus = 1 if g["pid"] in bonus_pids else 0
                amount = base + bonus
                alloc = {
                    "occupied_ranks": occupied,
                    "rank_prizes": per_rank_prize,
                    "group_prize_total": group_prize,
                    "group_size": group_size,
                    "base_amount": base,
                    "remainder_fen": remainder,
                    "remainder_bonus": bonus,
                    "remainder_bonus_rule": "余分按 pid 升序各加 1 分",
                    "amount": amount,
                }
                rankings.append({
                    "pid": g["pid"], "name": g["name"],
                    "rank": rank_start,
                    "rank_start": rank_start,
                    "rank_end": rank_end,
                    "occupied_ranks": occupied,
                    "group_size": group_size,
                    "total_seconds": g["total_seconds"],
                    "rank_prize_total": group_prize,
                    "base_amount": base,
                    "remainder": remainder,
                    "remainder_bonus": bonus,
                    "amount": amount,
                    "alloc_detail": alloc,
                    "basis": g["basis"],
                })
            rank_cursor = rank_end + 1
            i = j

        return rankings, excluded

    def publish_board(self, sid: int, body: dict) -> dict:
        stl = self._get_settlement_row(sid)
        rankings, excluded = self._build_rankings(stl)

        version_no = int(self.conn.execute(
            "SELECT COALESCE(MAX(version_no),0)+1 AS v FROM board_version "
            "WHERE settlement_id=?", (sid,)).fetchone()["v"])
        cur = self.conn.execute(
            """INSERT INTO board_version(settlement_id,version_no,status,request_id)
               VALUES (?,?,'active',?)""",
            (sid, version_no, body.get("request_id") if isinstance(body, dict) else None))
        board_id = int(cur.lastrowid)

        # 旧版让位（历史行原样保留，仅状态变为 superseded）
        self.conn.execute(
            "UPDATE board_version SET status='superseded' "
            "WHERE settlement_id=? AND id<>? AND status='active'",
            (sid, board_id))
        self.conn.execute(
            "UPDATE settlement SET current_board_id=? WHERE id=?", (board_id, sid))

        for r in rankings:
            self.conn.execute(
                """INSERT INTO board_entry
                   (board_id,settlement_id,pid,rank,rank_end,group_size,
                    total_seconds,rank_prize_total,base_amount,remainder,
                    remainder_bonus,amount,alloc_detail,basis)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (board_id, sid, r["pid"], r["rank"], r["rank_end"],
                 r["group_size"], r["total_seconds"], r["rank_prize_total"],
                 r["base_amount"], r["remainder"], r["remainder_bonus"],
                 r["amount"], _canonical_json(r["alloc_detail"]),
                 _canonical_json(r["basis"])))
        for e in excluded:
            self.conn.execute(
                """INSERT INTO board_exclusion(board_id,settlement_id,pid,reason,detail)
                   VALUES (?,?,?,?,?)""",
                (board_id, sid, e["pid"], e["reason"],
                 _canonical_json(e["problems"])))
        return self.get_board(sid, board_id)

    # ------------------------------------------------------------------ #
    # 付款批次
    # ------------------------------------------------------------------ #
    def _money_aggregates(self, sid: int) -> dict:
        """返回每选手与全场的在途/已付/退回聚合（全部以分计）。"""
        inflight: dict[int, int] = {}
        for r in self.conn.execute(
                "SELECT pid, COALESCE(SUM(amount),0) AS s FROM payment_line "
                "WHERE settlement_id=? AND status='pending' GROUP BY pid", (sid,)):
            inflight[int(r["pid"])] = int(r["s"])
        paid: dict[int, int] = {}
        for r in self.conn.execute(
                "SELECT pid, COALESCE(SUM(amount),0) AS s FROM payment_line "
                "WHERE settlement_id=? AND status='paid' GROUP BY pid", (sid,)):
            paid[int(r["pid"])] = int(r["s"])
        refunded: dict[int, int] = {}
        for r in self.conn.execute(
                "SELECT pid, COALESCE(SUM(amount),0) AS s FROM refund "
                "WHERE settlement_id=? GROUP BY pid", (sid,)):
            refunded[int(r["pid"])] = int(r["s"])

        pool_inflight = sum(inflight.values())
        pool_paid = sum(paid.values())
        pool_refunded = sum(refunded.values())
        return {
            "inflight": inflight, "paid": paid, "refunded": refunded,
            "pool_inflight": pool_inflight,
            "pool_net_paid": pool_paid - pool_refunded,
            "pool_paid_gross": pool_paid,
            "pool_refunded": pool_refunded,
        }

    def submit_batch(self, sid: int, body: dict) -> dict:
        stl = self._get_settlement_row(sid)
        board_id = body.get("board_id") if isinstance(body, dict) else None
        if isinstance(board_id, bool) or not isinstance(board_id, int):
            raise BadRequest("board_id 必填（财务所见榜版）", code="missing_board_id")
        board = self._get_board_row(sid, board_id)
        if board["status"] != "active":
            raise Conflict(
                f"榜版 v{board['version_no']} 已被更新榜版替代；"
                "提交新批次时榜版必须仍有效（当前最新版）",
                code="board_not_active",
                details={"board_id": board_id, "version_no": board["version_no"],
                         "current_board_id": stl["current_board_id"]})

        lines_in = body.get("lines") if isinstance(body, dict) else None
        if not isinstance(lines_in, list) or not lines_in:
            raise BadRequest("lines 必须是非空数组，每行含 participant 与 amount",
                             code="missing_lines")

        roster_pids = {p["pid"] for p in self._roster(sid)}
        parsed: list[tuple[int, int]] = []
        batch_by_pid: dict[int, int] = {}
        for pos, ln in enumerate(lines_in, start=1):
            if not isinstance(ln, dict):
                raise BadRequest(f"第 {pos} 行必须是对象", code="invalid_line")
            amount = _as_positive_fen(ln.get("amount"), f"lines[{pos-1}].amount")
            pid = self._resolve_pid(ln.get("participant"))
            if pid not in roster_pids:
                raise BadRequest(
                    f"收款选手 pid={pid} 不在本结算固定名单内",
                    code="payee_not_in_roster",
                    details={"pid": pid})
            parsed.append((pid, amount))
            batch_by_pid[pid] = batch_by_pid.get(pid, 0) + amount

        # 当前应得 = 当前有效榜版金额（未入当前榜者为 0）
        entitlement: dict[int, int] = {}
        for r in self.conn.execute(
                "SELECT pid, amount FROM board_entry WHERE board_id=?",
                (stl["current_board_id"],)):
            entitlement[int(r["pid"])] = int(r["amount"])
        agg = self._money_aggregates(sid)
        names = {p["pid"]: p["name"] for p in self._roster(sid)}

        violations: list[dict] = []
        for pid, batch_sum in sorted(batch_by_pid.items()):
            net_paid = agg["paid"].get(pid, 0) - agg["refunded"].get(pid, 0)
            used = agg["inflight"].get(pid, 0) + net_paid
            cap = entitlement.get(pid, 0)
            if batch_sum + used > cap:
                violations.append({
                    "type": "participant_over_entitlement",
                    "pid": pid, "name": names.get(pid),
                    "batch_amount": batch_sum,
                    "existing_in_flight": agg["inflight"].get(pid, 0),
                    "net_paid": net_paid,
                    "current_entitlement": cap,
                    "already_occupied": used,
                    "available_before_batch": max(0, cap - used),
                    "excess": batch_sum + used - cap,
                })

        batch_total = sum(a for _, a in parsed)
        pool_occupied = agg["pool_inflight"] + agg["pool_net_paid"]
        if batch_total + pool_occupied > int(stl["pool_total"]):
            violations.append({
                "type": "pool_exceeded",
                "batch_total": batch_total,
                "pool_total": int(stl["pool_total"]),
                "pool_in_flight": agg["pool_inflight"],
                "pool_net_paid": agg["pool_net_paid"],
                "pool_available_before_batch":
                    int(stl["pool_total"]) - pool_occupied,
                "excess": batch_total + pool_occupied - int(stl["pool_total"]),
            })

        if violations:
            # 整批拒绝：此处尚未写入任何批次/行
            raise BadRequest("批次校验失败，整批拒绝（未产生任何付款行）",
                             code="batch_rejected", details={"violations": violations})

        batch_seq = self._next_seq("payment_batch")
        batch_no = f"B{batch_seq:04d}"
        cur = self.conn.execute(
            """INSERT INTO payment_batch
               (settlement_id,batch_no,board_id,request_id,line_count,total_amount)
               VALUES (?,?,?,?,?,?)""",
            (sid, batch_no, board_id, body.get("request_id"),
             len(parsed), batch_total))
        batch_id = int(cur.lastrowid)
        line_views: list[dict] = []
        for seq, (pid, amount) in enumerate(parsed, start=1):
            line_seq = self._next_seq("payment_line")
            line_no = f"PL{line_seq:06d}"
            lcur = self.conn.execute(
                """INSERT INTO payment_line
                   (batch_id,settlement_id,line_no,seq,pid,amount,board_id,status)
                   VALUES (?,?,?,?,?,?,?,'pending')""",
                (batch_id, sid, line_no, seq, pid, amount, board_id))
            line_views.append({
                "line_id": int(lcur.lastrowid), "line_no": line_no,
                "seq": seq, "pid": pid, "name": names.get(pid),
                "amount": amount, "board_id": board_id,
                "status": "pending",
            })
        return self.get_batch(batch_id)

    # ------------------------------------------------------------------ #
    # 银行回执
    # ------------------------------------------------------------------ #
    def report_receipt(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        line_no = body.get("line_no")
        result = body.get("result")
        if not isinstance(line_no, str) or not line_no.strip():
            raise BadRequest("line_no 必填（付款行独立编号）", code="missing_line_no")
        if result not in ("paid", "rejected"):
            raise BadRequest("result 必须是 paid 或 rejected（整行到账/拒付）",
                             code="invalid_receipt_result")
        line = self.conn.execute(
            "SELECT * FROM payment_line WHERE line_no=?", (line_no.strip(),)).fetchone()
        if line is None:
            raise NotFound(f"付款行不存在: {line_no}", code="line_not_found")

        request_id = body.get("request_id")
        bank_ref = body.get("bank_ref")
        bank_ref = bank_ref if isinstance(bank_ref, str) else None

        if line["status"] == "pending":
            self.conn.execute(
                "UPDATE payment_line SET status=?, result_at="
                "strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
                (result, line["id"]))
            cur = self.conn.execute(
                """INSERT INTO bank_receipt(line_id,request_id,result,bank_ref,duplicate)
                   VALUES (?,?,?,?,0)""",
                (line["id"], request_id, result, bank_ref))
            action = "transitioned"
            duplicate = 0
            receipt_id = int(cur.lastrowid)
        elif line["status"] == result:
            # 已终结行重报同一结果：允许，留 duplicate 回执记录
            cur = self.conn.execute(
                """INSERT INTO bank_receipt(line_id,request_id,result,bank_ref,duplicate)
                   VALUES (?,?,?,?,1)""",
                (line["id"], request_id, result, bank_ref))
            action = "replayed_same_result"
            duplicate = 1
            receipt_id = int(cur.lastrowid)
        else:
            raise Conflict(
                f"行 {line_no} 已终结为 {line['status']}，不能改报 {result}",
                code="receipt_result_conflict",
                details={"line_no": line_no, "terminal_status": line["status"],
                         "reported_result": result})

        fresh = self.conn.execute(
            "SELECT * FROM payment_line WHERE id=?", (line["id"],)).fetchone()
        return {
            "receipt_id": receipt_id,
            "line_no": line_no,
            "line_id": line["id"],
            "batch_id": line["batch_id"],
            "settlement_id": line["settlement_id"],
            "pid": line["pid"],
            "amount": int(line["amount"]),
            "status": fresh["status"],
            "action": action,
            "duplicate": duplicate,
            "bank_ref": bank_ref,
        }

    # ------------------------------------------------------------------ #
    # 退回登记
    # ------------------------------------------------------------------ #
    def register_refund(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        line_no = body.get("line_no")
        amount = _as_positive_fen(body.get("amount"), "amount")
        reason = body.get("reason")
        reason = reason if isinstance(reason, str) else None
        if not isinstance(line_no, str) or not line_no.strip():
            raise BadRequest("退回必须引用原到账行 line_no", code="missing_line_no")

        line = self.conn.execute(
            "SELECT * FROM payment_line WHERE line_no=?", (line_no.strip(),)).fetchone()
        if line is None:
            raise NotFound(f"原到账行不存在: {line_no}", code="line_not_found")
        if line["status"] != "paid":
            raise BadRequest(
                f"行 {line_no} 当前状态为 {line['status']}；只有已到账(paid)行"
                "才能登记实收退回",
                code="refund_requires_paid_line",
                details={"line_no": line_no, "status": line["status"]})

        sid = int(line["settlement_id"])
        pid = int(line["pid"])
        line_refunded = int(self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM refund WHERE line_id=?",
            (line["id"],)).fetchone()["s"])
        line_remaining = int(line["amount"]) - line_refunded
        if amount > line_remaining:
            raise BadRequest(
                f"退回 {amount} 分超过该行尚未退回额 {line_remaining} 分",
                code="refund_exceeds_line_remaining",
                details={"line_no": line_no, "line_amount": int(line["amount"]),
                         "already_refunded": line_refunded,
                         "remaining": line_remaining, "requested": amount})

        # 收款人实付净额（登记前）与当前应得
        paid_total = int(self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM payment_line "
            "WHERE pid=? AND status='paid'", (pid,)).fetchone()["s"])
        pid_refunded = int(self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM refund WHERE pid=?",
            (pid,)).fetchone()["s"])
        net_paid = paid_total - pid_refunded
        stl = self._get_settlement_row(sid)
        entitlement_row = self.conn.execute(
            "SELECT amount FROM board_entry WHERE board_id=? AND pid=?",
            (stl["current_board_id"], pid)).fetchone()
        entitlement = int(entitlement_row["amount"]) if entitlement_row else 0
        recoverable = max(0, net_paid - entitlement)
        if amount > recoverable:
            raise BadRequest(
                f"退回 {amount} 分超过该收款人当前可追收超额 {recoverable} 分"
                f"（实付净额 {net_paid} - 当前应得 {entitlement}）",
                code="refund_exceeds_recoverable_excess",
                details={"pid": pid, "net_paid": net_paid,
                         "current_entitlement": entitlement,
                         "recoverable_excess": recoverable, "requested": amount})

        seq = self._next_seq("refund")
        refund_no = f"RF{seq:06d}"
        cur = self.conn.execute(
            """INSERT INTO refund(refund_no,settlement_id,line_id,pid,amount,
                                  reason,request_id)
               VALUES (?,?,?,?,?,?,?)""",
            (refund_no, sid, line["id"], pid, amount, reason,
             body.get("request_id")))
        refund_id = int(cur.lastrowid)
        return self.get_refund(refund_id)

    # ------------------------------------------------------------------ #
    # 读视图
    # ------------------------------------------------------------------ #
    def _board_view(self, row) -> dict:
        sid = int(row["settlement_id"])
        stl = self._get_settlement_row(sid)
        entries = [dict(r) for r in self.conn.execute(
            "SELECT * FROM board_entry WHERE board_id=? ORDER BY rank, pid",
            (row["id"],)).fetchall()]
        rankings = []
        for e in entries:
            rankings.append({
                "pid": e["pid"],
                "name": self.conn.execute(
                    "SELECT name FROM participant WHERE pid=?", (e["pid"],)
                ).fetchone()["name"],
                "rank": e["rank"],
                "rank_start": e["rank"],
                "rank_end": e["rank_end"],
                "occupied_ranks": json.loads(e["alloc_detail"])["occupied_ranks"],
                "group_size": e["group_size"],
                "total_seconds": e["total_seconds"],
                "rank_prize_total": e["rank_prize_total"],
                "base_amount": e["base_amount"],
                "remainder": e["remainder"],
                "remainder_bonus": e["remainder_bonus"],
                "amount": e["amount"],
                "allocation": json.loads(e["alloc_detail"]),
                "basis": json.loads(e["basis"]),
            })
        exclusions = []
        for x in self.conn.execute(
                "SELECT * FROM board_exclusion WHERE board_id=? ORDER BY pid",
                (row["id"],)).fetchall():
            exclusions.append({
                "pid": x["pid"],
                "name": self.conn.execute(
                    "SELECT name FROM participant WHERE pid=?", (x["pid"],)
                ).fetchone()["name"],
                "reason": x["reason"],
                "problems": json.loads(x["detail"]),
            })
        allocated = sum(r["amount"] for r in rankings)
        return {
            "board_id": int(row["id"]),
            "settlement_id": sid,
            "version_no": row["version_no"],
            "board_ref": f"v{row['version_no']}",
            "status": row["status"],
            "published_at": row["published_at"],
            "request_id": row["request_id"],
            "route_name": stl["route_name"],
            "segments": json.loads(stl["seg_indices"]),
            "rank_prizes": json.loads(stl["rank_prizes"]),
            "pool_total": int(stl["pool_total"]),
            "rankings": rankings,
            "excluded": exclusions,
            "ranked_count": len(rankings),
            "excluded_count": len(exclusions),
            "allocated_total": allocated,
            "unallocated_total": int(stl["pool_total"]) - allocated,
        }

    def get_board(self, sid: int, bid: int) -> dict:
        row = self._get_board_row(sid, bid)
        return self._board_view(row)

    def list_boards(self, sid: int) -> dict:
        self._get_settlement_row(sid)
        rows = self.conn.execute(
            """SELECT bv.*,
                      (SELECT COUNT(*) FROM board_entry be WHERE be.board_id=bv.id)
                          AS entry_count,
                      (SELECT COALESCE(SUM(amount),0) FROM board_entry be
                       WHERE be.board_id=bv.id) AS allocated_total
               FROM board_version bv WHERE settlement_id=?
               ORDER BY version_no""", (sid,)).fetchall()
        return {"settlement_id": sid, "boards": [dict(r) for r in rows]}

    def get_settlement(self, sid: int) -> dict:
        stl = self._get_settlement_row(sid)
        roster = self._roster(sid)
        current = None
        if stl["current_board_id"] is not None:
            brow = self.conn.execute(
                "SELECT id,version_no,status,published_at FROM board_version "
                "WHERE id=?", (stl["current_board_id"],)).fetchone()
            current = dict(brow) if brow else None
        return {
            "settlement_id": int(stl["id"]),
            "code": stl["code"],
            "name": stl["name"],
            "status": stl["status"],
            "route_name": stl["route_name"],
            "segments": json.loads(stl["seg_indices"]),
            "rank_prizes": json.loads(stl["rank_prizes"]),
            "pool_total": int(stl["pool_total"]),
            "roster": roster,
            "roster_count": len(roster),
            "current_board": current,
            "created_at": stl["created_at"],
            "request_id": stl["request_id"],
        }

    def list_settlements(self) -> dict:
        rows = self.conn.execute(
            """SELECT s.*,
                      (SELECT COUNT(*) FROM settlement_participant sp
                       WHERE sp.settlement_id=s.id) AS roster_count,
                      (SELECT COUNT(*) FROM board_version bv
                       WHERE bv.settlement_id=s.id) AS board_count
               FROM settlement s ORDER BY s.id""").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["segments"] = json.loads(r["seg_indices"])
            d["rank_prizes"] = json.loads(r["rank_prizes"])
            d["pool_total"] = int(r["pool_total"])
            out.append(d)
        return {"settlements": out}

    def _line_view(self, row) -> dict:
        name = self.conn.execute(
            "SELECT name FROM participant WHERE pid=?", (row["pid"],)).fetchone()
        receipts = [dict(r) for r in self.conn.execute(
            "SELECT id,request_id,result,bank_ref,duplicate,created_at "
            "FROM bank_receipt WHERE line_id=? ORDER BY id", (row["id"],)).fetchall()]
        refunds = [dict(r) for r in self.conn.execute(
            "SELECT id,refund_no,amount,reason,request_id,created_at "
            "FROM refund WHERE line_id=? ORDER BY id", (row["id"],)).fetchall()]
        refunded_row = self.conn.execute(
            "SELECT COALESCE(SUM(amount),0) AS s FROM refund WHERE line_id=?",
            (row["id"],)).fetchone()
        refunded = int(refunded_row["s"])
        return {
            "line_id": int(row["id"]),
            "line_no": row["line_no"],
            "batch_id": int(row["batch_id"]),
            "settlement_id": int(row["settlement_id"]),
            "seq": row["seq"],
            "pid": int(row["pid"]),
            "name": name["name"] if name else None,
            "amount": int(row["amount"]),
            "board_id": int(row["board_id"]),
            "status": row["status"],
            "result_at": row["result_at"],
            "created_at": row["created_at"],
            "refunded_amount": refunded,
            "refundable_remaining": int(row["amount"]) - refunded,
            "receipts": receipts,
            "refunds": refunds,
        }

    def get_batch(self, batch_id: int) -> dict:
        b = self.conn.execute(
            "SELECT * FROM payment_batch WHERE id=?", (batch_id,)).fetchone()
        if b is None:
            raise NotFound(f"批次不存在: id={batch_id}", code="batch_not_found")
        lines = self.conn.execute(
            "SELECT * FROM payment_line WHERE batch_id=? ORDER BY seq",
            (batch_id,)).fetchall()
        return {
            "batch_id": int(b["id"]),
            "batch_no": b["batch_no"],
            "settlement_id": int(b["settlement_id"]),
            "board_id": int(b["board_id"]),
            "request_id": b["request_id"],
            "line_count": b["line_count"],
            "total_amount": int(b["total_amount"]),
            "created_at": b["created_at"],
            "lines": [self._line_view(l) for l in lines],
        }

    def list_batches(self, sid: int) -> dict:
        self._get_settlement_row(sid)
        batches = self.conn.execute(
            "SELECT id FROM payment_batch WHERE settlement_id=? ORDER BY id",
            (sid,)).fetchall()
        return {"settlement_id": sid,
                "batches": [self.get_batch(int(b["id"])) for b in batches]}

    def get_line(self, line_no: str) -> dict:
        row = self.conn.execute(
            "SELECT * FROM payment_line WHERE line_no=?", (line_no,)).fetchone()
        if row is None:
            raise NotFound(f"付款行不存在: {line_no}", code="line_not_found")
        return self._line_view(row)

    def get_refund(self, refund_id: int) -> dict:
        r = self.conn.execute(
            "SELECT * FROM refund WHERE id=?", (refund_id,)).fetchone()
        if r is None:
            raise NotFound(f"退回不存在: id={refund_id}", code="refund_not_found")
        line = self.conn.execute(
            "SELECT line_no FROM payment_line WHERE id=?", (r["line_id"],)).fetchone()
        return {
            "refund_id": int(r["id"]),
            "refund_no": r["refund_no"],
            "settlement_id": int(r["settlement_id"]),
            "line_id": int(r["line_id"]),
            "line_no": line["line_no"] if line else None,
            "pid": int(r["pid"]),
            "amount": int(r["amount"]),
            "reason": r["reason"],
            "request_id": r["request_id"],
            "created_at": r["created_at"],
        }

    def list_refunds(self, sid: int) -> dict:
        self._get_settlement_row(sid)
        rows = self.conn.execute(
            """SELECT r.*, l.line_no AS line_no, p.name AS name
               FROM refund r
               JOIN payment_line l ON l.id=r.line_id
               JOIN participant p ON p.pid=r.pid
               WHERE r.settlement_id=? ORDER BY r.id""", (sid,)).fetchall()
        return {"settlement_id": sid,
                "refunds": [{
                    "refund_id": int(r["id"]), "refund_no": r["refund_no"],
                    "line_id": int(r["line_id"]), "line_no": r["line_no"],
                    "pid": int(r["pid"]), "name": r["name"],
                    "amount": int(r["amount"]), "reason": r["reason"],
                    "request_id": r["request_id"], "created_at": r["created_at"],
                } for r in rows]}

    # ------------------------------------------------------------------ #
    # 当前结算查询（财务查清：谁补发、谁退回、还有多少钱能付）
    # ------------------------------------------------------------------ #
    def accounts(self, sid: int) -> dict:
        stl = self._get_settlement_row(sid)
        current_board_id = stl["current_board_id"]
        current_version = None
        entitlement: dict[int, int] = {}
        if current_board_id is not None:
            cb = self.conn.execute(
                "SELECT version_no FROM board_version WHERE id=?",
                (current_board_id,)).fetchone()
            current_version = int(cb["version_no"]) if cb else None
            for r in self.conn.execute(
                    "SELECT pid, amount FROM board_entry WHERE board_id=?",
                    (current_board_id,)):
                entitlement[int(r["pid"])] = int(r["amount"])

        agg = self._money_aggregates(sid)
        accounts = []
        for person in self._roster(sid):
            pid = person["pid"]
            ent = entitlement.get(pid, 0)
            inflight = agg["inflight"].get(pid, 0)
            paid_gross = agg["paid"].get(pid, 0)
            refunded = agg["refunded"].get(pid, 0)
            net_paid = paid_gross - refunded
            accounts.append({
                "pid": pid,
                "name": person["name"],
                "roster_position": person["position"],
                "entitlement": ent,                       # 当前应得
                "in_flight": inflight,                   # 在途（已出单未终结）
                "paid_gross": paid_gross,                # 已到账总额
                "refunded": refunded,                    # 已实收退回总额
                "net_paid": net_paid,                    # 实付净额 = 到账 - 退回
                "still_payable": max(0, ent - net_paid - inflight),
                # 扣除在途后尚需付款（若为负说明在途+实付已超应得，待回执/退回处理）
                "recoverable_excess": max(0, net_paid - ent),
                # 现在可追收的实付超额（只认已实付，未决在途不算）
                "on_board_current": pid in entitlement,
            })

        pool_total = int(stl["pool_total"])
        pool_net_paid = agg["pool_net_paid"]
        pool_inflight = agg["pool_inflight"]
        return {
            "settlement_id": sid,
            "code": stl["code"],
            "name": stl["name"],
            "route_name": stl["route_name"],
            "current_board_id": current_board_id,
            "current_version_no": current_version,
            "pool": {
                "total": pool_total,                    # 奖金池初始额
                "in_flight": pool_inflight,             # 全场在途占用
                "paid_gross": agg["pool_paid_gross"],
                "refunded": agg["pool_refunded"],
                "net_paid": pool_net_paid,              # 实付净额合计
                "available": pool_total - pool_inflight - pool_net_paid,
                # 奖金池实际可用额（在途与实付净额均占用；待收退回不腾池）
            },
            "accounts": accounts,
        }
