# -*- coding: utf-8 -*-
"""接驳联程订位领域服务（仅标准库 + 现有 SQLite 连接）。

业务规则（与任务规格逐条对应）：

- 每场接驳（shuttle_event）开立时规定换乘预留正整数分钟 transfer_minutes；
  登记班车（shuttle_bus，每场 <=12）：唯一编号 bus_no、座位数 seats、
  按顺序行驶的停靠点（shuttle_stop，每班 2..6 站）及预计到站分钟；
  停靠点必须是已有 checkpoint；同一班不重复停靠同一检查点；
  登记时刻各站分钟严格递增。
- 容量按“班车相邻停靠点之间的段”单独计算；一条腿从上车位置 i 到下车位置 j
  对段 i..j-1 每段都按整组人数占座；成功订位即占座。
- 以组（shuttle_group）为单位预订：人数、起终点检查点、最早可上车分钟、
  最迟到达分钟，组员同行。一程可直达（1 腿）或换一班车（2 腿，同检查点
  换乘且间隔 >= transfer_minutes）；全程至多两班车（含已乘/在乘）。
- 初次订位在“时间可行 + 容量可行”的行程中选预计最早到达者；并列按
  (各腿) 班车编号自然序、上/下车站序号比较；无可行行程直接拒绝（整请求回滚）。
- 调度员可更新尚未报站站点的预计时刻；更新后同一班车有效分钟
  （已报站取实际、未报取预计）须严格递增。
- 班车依序报站（每次报下一个未报站）；报文含实际到站分钟与本站整组实到
  上车的预订编号，可同时更新本车后续预计时刻。实际分钟按整场办理顺序
  不倒退（event.clock_minute 水位）。
- 只有“尚未报站且预计分钟不早于当前分钟”的站点可作为新行程的上车站。
- 当前预订是实到上车依据：报站名单中的预订必须匹配在该站该班 planned 的腿，
  否则整报拒绝；名单外、原定在本站上车的 planned 腿视为 missed（未乘释放）。
  在乘腿保持占座到其原下车站报站，届时 alighted 并释放本腿段占用。
- 时刻/报站变化后运行恢复扫查：已乘路段按实际记账；在乘组保有到原下车站
  的全部座位；仍可兑现的预订链保留；只对余程断开（及此前待安置）的组
  重新找车。恢复起点：未上过车=原起点（用最早可上车约束）；已下车=实际
  下车点（实际分钟+换乘预留）；在乘=本程原下车站（预计下车分钟+换乘预留）。
  已乘/在乘车计入最多两班限制。若仅剩到终点的一段在乘，继续乘坐（即使晚到）。
- 恢复分配先最大化可在期限内到达的组数；同数时按原订位顺序 ord 逐组优先
  安置较早组；再按该顺序逐组取排序键最优（预计到达、班号、上下车站序号）
  的行程。找不到余程的组 lifecycle=unplaced（待安置），释放用不到的未乘座位。
- 所有写方法由 Api 的 request_id 幂等包装在 global_lock + 单事务内调用，
  本模块不自行 commit；失败抛错由包装回滚，重启后凭 SQLite 库继续办理。
"""
from __future__ import annotations

import json
from typing import Any

from .settlement import BadRequest, NotFound, Conflict


# 领域硬上限
MAX_BUSES_PER_EVENT = 12
MAX_STOPS_PER_BUS = 6
MIN_STOPS_PER_BUS = 2
MAX_GROUPS_ACTIVE = 12


class NoFeasibleItinerary(Conflict):
    """初次订位没有任何可行行程（HTTP 409，整请求拒绝、不留数据）。"""
    code = "no_feasible_itinerary"


# --------------------------------------------------------------------------- #
# 纯函数小工具
# --------------------------------------------------------------------------- #
def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _nonneg_int(value: Any, field: str) -> int:
    if not _is_int(value):
        raise BadRequest(f"{field} 必须是非负整数分钟", code="invalid_minute")
    if value < 0:
        raise BadRequest(f"{field} 不能为负", code="invalid_minute")
    return value


def _positive_int(value: Any, field: str) -> int:
    if not _is_int(value):
        raise BadRequest(f"{field} 必须是正整数", code="invalid_integer")
    if value <= 0:
        raise BadRequest(f"{field} 必须为正整数", code="invalid_integer")
    return value


def _bus_sort_key(bus_no: str) -> tuple:
    """班次编号排序键：纯数字按数值比较（B2 < B10），其余按字符串自然序。"""
    s = str(bus_no).strip()
    if s.isdigit():
        return (0, int(s))
    return (1, s)


def _rank_json(rank: tuple) -> str:
    def conv(x):
        if isinstance(x, tuple):
            return [conv(v) for v in x]
        return x
    return json.dumps(conv(rank), ensure_ascii=False, separators=(",", ":"))


def _rank_from_json(text: str) -> tuple:
    def back(x):
        if isinstance(x, list):
            # 班号键序列化为 [kind, value]
            if len(x) == 2 and isinstance(x[0], int) and x[0] in (0, 1) \
                    and isinstance(x[1], (int, str)):
                return (x[0], x[1])
            return tuple(back(v) for v in x)
        return x
    return back(json.loads(text))


# --------------------------------------------------------------------------- #
# 服务
# --------------------------------------------------------------------------- #
class ShuttleService:
    def __init__(self, db):
        self.db = db
        self.conn = db.conn

    # ------------------------------------------------------------------ #
    # 通用取数 / 发号 / 日志
    # ------------------------------------------------------------------ #
    def _seq(self, name: str) -> int:
        self.conn.execute(
            "INSERT INTO app_sequence(name,next_val) VALUES(?,1) "
            "ON CONFLICT(name) DO UPDATE SET next_val=next_val+1", (name,))
        return int(self.conn.execute(
            "SELECT next_val FROM app_sequence WHERE name=?", (name,)).fetchone()[0])

    def _next_op_seq(self, sid: int) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 AS n FROM shuttle_op WHERE event_id=?",
            (sid,)).fetchone()
        return int(row["n"])

    def _insert_op(self, sid: int, seq: int, op_type: str, request_id: str | None,
                   summary: str, detail: dict) -> None:
        self.conn.execute(
            "INSERT INTO shuttle_op(event_id,seq,op_type,request_id,summary,"
            "detail_json) VALUES(?,?,?,?,?,?)",
            (sid, seq, op_type, request_id, summary,
             json.dumps(detail, ensure_ascii=False, sort_keys=True)))

    def _event(self, sid: int) -> dict:
        row = self.conn.execute("SELECT * FROM shuttle_event WHERE id=?",
                                (sid,)).fetchone()
        if row is None:
            raise NotFound(f"接驳场次不存在: id={sid}", code="shuttle_event_not_found")
        return dict(row)

    def _checkpoint(self, code: Any, field: str = "control_code") -> dict:
        if not isinstance(code, str) or not code.strip():
            raise BadRequest(f"{field} 必须是检查点 code 字符串",
                             code="invalid_control")
        code = code.strip()
        row = self.conn.execute("SELECT * FROM control WHERE code=?",
                                (code,)).fetchone()
        if row is None:
            raise NotFound(f"检查点不存在: {code}", code="control_not_found")
        if row["kind"] != "checkpoint":
            raise BadRequest(
                f"停靠点必须使用已有检查点(kind=checkpoint)，{code} 是 "
                f"{row['kind']}", code="stop_must_be_checkpoint")
        return dict(row)

    def _bus_row(self, sid: int, bus_no: Any) -> dict:
        if isinstance(bus_no, bool) or bus_no is None:
            raise BadRequest("bus_no 必填", code="invalid_bus_no")
        bus_no = str(bus_no).strip()
        row = self.conn.execute(
            "SELECT * FROM shuttle_bus WHERE event_id=? AND bus_no=?",
            (sid, bus_no)).fetchone()
        if row is None:
            raise NotFound(f"班车不存在: 场次 {sid} 编号 {bus_no}",
                           code="bus_not_found")
        return dict(row)

    def _stop_row(self, bus: dict, selector: Any) -> dict:
        """selector：整数/数字串=站序号 position；字符串=检查点 code。"""
        sql = ("SELECT s.*, c.code AS control_code, c.name AS control_name,"
               " c.kind AS control_kind FROM shuttle_stop s "
               "JOIN control c ON c.id=s.control_id WHERE s.bus_id=? AND ")
        args: list[Any] = [bus["id"]]
        if _is_int(selector) or (isinstance(selector, str)
                                 and selector.strip().isdigit()):
            sql += "s.position=?"
            args.append(int(selector))
        elif isinstance(selector, str) and selector.strip():
            sql += "c.code=?"
            args.append(selector.strip())
        else:
            raise BadRequest("stop 必须是站序号(整数)或检查点 code",
                             code="invalid_stop_selector")
        row = self.conn.execute(sql, args).fetchone()
        if row is None:
            raise NotFound(
                f"停靠点不存在: 班车 {bus['bus_no']} 站点 {selector}",
                code="stop_not_found")
        return dict(row)

    def _world(self, sid: int) -> dict:
        """加载整场当前世界：事件 + 各班（含站点）+ stop 索引。"""
        ev = self._event(sid)
        buses: list[dict] = []
        stop_by_id: dict[int, dict] = {}
        for b in self.conn.execute(
                "SELECT * FROM shuttle_bus WHERE event_id=? ORDER BY ord,id",
                (sid,)).fetchall():
            bus = dict(b)
            stops = [dict(r) for r in self.conn.execute(
                """SELECT s.*, c.code AS control_code, c.name AS control_name,
                          c.kind AS control_kind
                   FROM shuttle_stop s JOIN control c ON c.id=s.control_id
                   WHERE s.bus_id=? ORDER BY s.position""", (bus["id"],)).fetchall()]
            bus["stops"] = stops
            buses.append(bus)
            for s in stops:
                stop_by_id[s["id"]] = s
        return {"event": ev, "buses": buses, "stop_by_id": stop_by_id}

    def _group_row(self, sid: int, token: Any) -> dict:
        if _is_int(token) or (isinstance(token, str) and token.strip().isdigit()):
            row = self.conn.execute(
                "SELECT * FROM shuttle_group WHERE event_id=? AND id=?",
                (sid, int(token))).fetchone()
        elif isinstance(token, str) and token.strip():
            row = self.conn.execute(
                "SELECT * FROM shuttle_group WHERE event_id=? AND code=?",
                (sid, token.strip())).fetchone()
        else:
            raise BadRequest("组标识必须是组 id 或组编号", code="invalid_group")
        if row is None:
            raise NotFound(f"组不存在: {token}", code="group_not_found")
        return dict(row)

    def _booking_row(self, sid: int, ref: Any) -> dict:
        if _is_int(ref) or (isinstance(ref, str) and ref.strip().isdigit()
                            and not str(ref).strip().startswith("SB")):
            row = self.conn.execute(
                "SELECT * FROM shuttle_booking WHERE event_id=? AND id=?",
                (sid, int(ref))).fetchone()
        else:
            no = str(ref).strip()
            row = self.conn.execute(
                "SELECT * FROM shuttle_booking WHERE event_id=? AND booking_no=?",
                (sid, no)).fetchone()
        if row is None:
            raise NotFound(f"预订不存在: {ref}", code="booking_not_found")
        return dict(row)

    # ------------------------------------------------------------------ #
    # 1. 开立接驳场次
    # ------------------------------------------------------------------ #
    def create_event(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise BadRequest("请求体必须是 JSON 对象")
        transfer = _positive_int(body.get("transfer_minutes"), "transfer_minutes")
        name = body.get("name") or ""
        if not isinstance(name, str):
            raise BadRequest("name 必须是字符串", code="invalid_name")
        code = body.get("code")
        if code is None or not str(code).strip():
            code = f"SH{self._seq('shuttle_event'):04d}"
        else:
            code = str(code).strip()
            if len(code) > 32:
                raise BadRequest("code 长度不超过 32", code="invalid_code")
            exists = self.conn.execute(
                "SELECT 1 FROM shuttle_event WHERE code=?", (code,)).fetchone()
            if exists:
                raise Conflict(f"接驳场次编号已存在: {code}",
                               code="shuttle_event_code_exists")
        cur = self.conn.execute(
            "INSERT INTO shuttle_event(code,name,transfer_minutes,request_id)"
            " VALUES(?,?,?,?)",
            (code, name.strip(), transfer, body.get("request_id")))
        sid = int(cur.lastrowid)
        result = {
            "event_id": sid, "code": code, "name": name.strip(),
            "transfer_minutes": transfer, "clock_minute": 0,
            "limits": {"max_buses": MAX_BUSES_PER_EVENT,
                       "max_stops_per_bus": MAX_STOPS_PER_BUS,
                       "max_active_groups": MAX_GROUPS_ACTIVE},
        }
        self._insert_op(sid, 1, "open", body.get("request_id"),
                        f"开立接驳场 {code}，换乘预留 {transfer} 分钟", result)
        return result

    # ------------------------------------------------------------------ #
    # 2. 登记班车
    # ------------------------------------------------------------------ #
    def register_bus(self, sid: int, body: dict) -> dict:
        ev = self._event(sid)
        rid = body.get("request_id")
        bus_no = body.get("bus_no")
        if isinstance(bus_no, bool) or bus_no is None or not str(bus_no).strip():
            raise BadRequest("bus_no（班车唯一编号）必填", code="invalid_bus_no")
        bus_no = str(bus_no).strip()
        if len(bus_no) > 32:
            raise BadRequest("bus_no 长度不超过 32", code="invalid_bus_no")
        seats = _positive_int(body.get("seats"), "seats")
        stops_in = body.get("stops")
        if not isinstance(stops_in, list) or not stops_in:
            raise BadRequest("stops 必须是非空数组（按行驶顺序）",
                             code="missing_stops")
        if len(stops_in) > MAX_STOPS_PER_BUS:
            raise BadRequest(
                f"每班最多 {MAX_STOPS_PER_BUS} 站，收到 {len(stops_in)}",
                code="bus_stop_limit")
        if len(stops_in) < MIN_STOPS_PER_BUS:
            raise BadRequest(f"每班至少 {MIN_STOPS_PER_BUS} 站（相邻点才有段）",
                             code="bus_stop_minimum")
        if self.conn.execute(
                "SELECT 1 FROM shuttle_bus WHERE event_id=? AND bus_no=?",
                (sid, bus_no)).fetchone():
            raise Conflict(f"班车编号在场内已存在: {bus_no}",
                           code="bus_no_exists")
        bus_count = self.conn.execute(
            "SELECT COUNT(*) AS n FROM shuttle_bus WHERE event_id=?",
            (sid,)).fetchone()["n"]
        if bus_count >= MAX_BUSES_PER_EVENT:
            raise BadRequest(
                f"每场最多 {MAX_BUSES_PER_EVENT} 班车", code="bus_limit_reached")

        # 校验停靠点：必须是 checkpoint、不重复、分钟严格递增
        parsed: list[dict] = []
        seen_controls: set[int] = set()
        prev_min: int | None = None
        for idx, item in enumerate(stops_in, start=1):
            if not isinstance(item, dict):
                raise BadRequest(f"stops[{idx-1}] 必须是对象",
                                 code="invalid_stop")
            cp = self._checkpoint(item.get("control_code"),
                                  f"stops[{idx-1}].control_code")
            minute = _nonneg_int(item.get("minute"),
                                 f"stops[{idx-1}].minute")
            if cp["id"] in seen_controls:
                raise BadRequest(
                    f"同一班车不重复停靠同一检查点: {cp['code']}",
                    code="duplicate_stop_control",
                    details={"control_code": cp["code"]})
            seen_controls.add(cp["id"])
            if prev_min is not None and minute <= prev_min:
                raise BadRequest(
                    "同一班车各站预计分钟必须严格递增",
                    code="minutes_not_strictly_increasing",
                    details={"position": idx, "previous_minute": prev_min,
                             "minute": minute})
            prev_min = minute
            parsed.append({"control_id": cp["id"], "control_code": cp["code"],
                           "minute": minute})

        seq = self._next_op_seq(sid)
        ord_no = bus_count + 1
        cur = self.conn.execute(
            "INSERT INTO shuttle_bus(event_id,bus_no,seats,ord,request_id)"
            " VALUES(?,?,?,?,?)", (sid, bus_no, seats, ord_no, rid))
        bus_id = int(cur.lastrowid)
        for pos, st in enumerate(parsed, start=1):
            self.conn.execute(
                "INSERT INTO shuttle_stop(bus_id,event_id,position,control_id,"
                "est_minute) VALUES(?,?,?,?,?)",
                (bus_id, sid, pos, st["control_id"], st["minute"]))

        recovery = self._run_recovery(sid, trigger="bus_register",
                                      request_id=rid, op_seq=seq)
        bus_view = self._bus_view(self._bus_row(sid, bus_no))
        result = {"event_id": sid, "bus": bus_view, "recovery": recovery}
        self._insert_op(
            sid, seq, "register_bus", rid,
            f"登记班车 {bus_no}（{seats} 座，{len(parsed)} 站）", result)
        return result

    # ------------------------------------------------------------------ #
    # 3. 调度员更新预计时刻（尚未报站站点）
    # ------------------------------------------------------------------ #
    def update_estimates(self, sid: int, body: dict) -> dict:
        """更新尚未报站站点的预计时刻（可跨班车批量；逐班校验严格递增）。"""
        ev = self._event(sid)
        rid = body.get("request_id")
        updates = body.get("updates")
        if not isinstance(updates, list) or not updates:
            raise BadRequest("updates 必须是非空数组", code="missing_updates")

        # bus_id -> {stop_id: new_minute}
        proposed: dict[int, dict[int, int]] = {}
        changed: list[dict] = []
        for idx, u in enumerate(updates):
            if not isinstance(u, dict):
                raise BadRequest(f"updates[{idx}] 必须是对象",
                                 code="invalid_update")
            bus = self._bus_row(sid, u.get("bus_no"))
            stop = self._stop_row(bus, u.get("stop"))
            if stop["actual_minute"] is not None:
                raise Conflict(
                    f"站点 {bus['bus_no']}#{stop['position']} 已报站，"
                    "实际时刻不可用预计更新覆盖",
                    code="stop_already_reported",
                    details={"bus_no": bus["bus_no"],
                             "position": stop["position"],
                             "actual_minute": stop["actual_minute"]})
            minute = _nonneg_int(u.get("minute"), f"updates[{idx}].minute")
            proposed.setdefault(bus["id"], {})[stop["id"]] = minute
            changed.append({"bus_no": bus["bus_no"], "bus_id": bus["id"],
                             "position": stop["position"],
                             "control_code": stop["control_code"],
                             "old_minute": stop["est_minute"],
                             "new_minute": minute})

        # 逐班车校验更新后有效分钟严格递增（已报站用实际，未报用新预计）
        for bus_id, changes in proposed.items():
            bus = self.conn.execute(
                "SELECT * FROM shuttle_bus WHERE id=?", (bus_id,)).fetchone()
            stops = self.conn.execute(
                "SELECT * FROM shuttle_stop WHERE bus_id=? ORDER BY position",
                (bus_id,)).fetchall()
            eff: list[tuple[int, int]] = []
            for s in stops:
                if s["actual_minute"] is not None:
                    m = int(s["actual_minute"])
                elif s["id"] in changes:
                    m = changes[s["id"]]
                else:
                    m = int(s["est_minute"])
                eff.append((int(s["position"]), m))
            for k in range(1, len(eff)):
                if eff[k][1] <= eff[k - 1][1]:
                    raise BadRequest(
                        f"更新后班车 {bus['bus_no']} 各站分钟须严格递增："
                        f"第 {eff[k-1][0]} 站 {eff[k-1][1]} >="
                        f" 第 {eff[k][0]} 站 {eff[k][1]}",
                        code="minutes_not_strictly_increasing",
                        details={"bus_no": bus["bus_no"],
                                 "at_position": eff[k][0]})

        # 全部校验通过后落库
        for bus_id, changes in proposed.items():
            for stop_id, minute in changes.items():
                self.conn.execute(
                    "UPDATE shuttle_stop SET est_minute=? WHERE id=?",
                    (minute, stop_id))

        seq = self._next_op_seq(sid)
        recovery = self._run_recovery(sid, trigger="estimate_update",
                                      request_id=rid, op_seq=seq)
        result = {"event_id": sid, "clock_minute": self._event(sid)["clock_minute"],
                  "updated": changed, "recovery": recovery}
        self._insert_op(
            sid, seq, "update_estimates", rid,
            f"更新 {len(changed)} 个站点预计时刻", result)
        return result

    # ------------------------------------------------------------------ #
    # 4. 组初次订位
    # ------------------------------------------------------------------ #
    def create_booking(self, sid: int, body: dict) -> dict:
        ev = self._event(sid)
        rid = body.get("request_id")
        code = body.get("group")
        if not isinstance(code, str) or not code.strip():
            raise BadRequest("group（组编号）必填", code="invalid_group")
        code = code.strip()
        if len(code) > 64:
            raise BadRequest("group 长度不超过 64", code="invalid_group")
        size = _positive_int(body.get("size"), "size")
        origin = self._checkpoint(body.get("origin"), "origin")
        dest = self._checkpoint(body.get("destination"), "destination")
        if origin["id"] == dest["id"]:
            raise BadRequest("起终点不能是同一检查点", code="origin_equals_destination")
        earliest = _nonneg_int(body.get("earliest", 0), "earliest")
        latest = _nonneg_int(body.get("latest"), "latest")
        if latest < earliest:
            # 约束本身不可能满足；仍交给选路给出 no_feasible，保持“无行程即拒绝”
            pass

        if self.conn.execute(
                "SELECT 1 FROM shuttle_group WHERE event_id=? AND code=?",
                (sid, code)).fetchone():
            raise Conflict(f"组 {code} 在本场已有初次订位；余程改订由报站/"
                           "时刻变化后的恢复流程处理",
                           code="group_exists")
        active_n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM shuttle_group "
            "WHERE event_id=? AND lifecycle!='arrived'", (sid,)).fetchone()["n"]
        if active_n >= MAX_GROUPS_ACTIVE:
            raise BadRequest(
                f"每场最多同时处理 {MAX_GROUPS_ACTIVE} 个尚未到终点的组",
                code="active_group_limit",
                details={"active_groups": active_n})

        world = self._world(sid)
        occ = self._occupancy(sid)
        seats = {b["id"]: int(b["seats"]) for b in world["buses"]}
        candidates = self._enumerate_itineraries(
            world, origin_cid=origin["id"], dest_cid=dest["id"],
            lower_min=earliest,
            latest_min=latest, size=size, used_bus_ids=set(),
            max_legs=2, clock=ev["clock_minute"], transfer=ev["transfer_minutes"])

        chosen = None
        blocked: list[dict] = []
        for c in candidates:  # 已按规格排序
            if self._candidate_fits(c, occ, seats):
                chosen = c
                break
            blocked.append({"rank": _rank_json(c["rank"]),
                            "arrival_minute": c["arrival"],
                            "reason": "segment_capacity"})
        if chosen is None:
            raise NoFeasibleItinerary(
                f"组 {code}（{size} 人，{origin['code']}→{dest['code']}，"
                f"最早 {earliest}，最迟 {latest}）没有可行行程",
                details={"time_feasible_itineraries": len(candidates),
                         "capacity_blocked": blocked[:10],
                         "clock_minute": ev["clock_minute"],
                         "transfer_minutes": ev["transfer_minutes"]})

        seq = self._next_op_seq(sid)
        ord_no = int(self.conn.execute(
            "SELECT COALESCE(MAX(ord),0)+1 AS n FROM shuttle_group WHERE event_id=?",
            (sid,)).fetchone()["n"])
        gcur = self.conn.execute(
            "INSERT INTO shuttle_group(event_id,code,size,origin_control_id,"
            "dest_control_id,earliest,latest,ord,lifecycle,request_id)"
            " VALUES(?,?,?,?,?,?,?,?, 'active',?)",
            (sid, code, size, origin["id"], dest["id"], earliest, latest,
             ord_no, rid))
        gid = int(gcur.lastrowid)
        booking_no = f"SB{self._seq('shuttle_booking'):06d}"
        bcur = self.conn.execute(
            "INSERT INTO shuttle_booking(event_id,booking_no,group_id,kind,"
            "request_id) VALUES(?,?,?, 'initial',?)",
            (sid, booking_no, gid, rid))
        bid = int(bcur.lastrowid)
        self._insert_legs(bid, gid, chosen, start_chain_seq=1)
        self.conn.execute(
            "UPDATE shuttle_group SET initial_booking_id=? WHERE id=?",
            (bid, gid))

        view = self._booking_view(self._booking_row(sid, booking_no))
        result = {"event_id": sid, "booking": view,
                  "selection": {"rule": "earliest_estimated_arrival",
                                "candidates_considered": len(candidates),
                                "capacity_blocked": len(blocked)}}
        self._insert_op(
            sid, seq, "create_booking", rid,
            f"组 {code} {size} 人订位 {booking_no}："
            + " / ".join(f"{l['bus_no']}({l['board']['control_code']}→"
                         f"{l['alight']['control_code']})"
                         for l in view["legs"]),
            result)
        return result

    # ------------------------------------------------------------------ #
    # 5. 班车依序报站
    # ------------------------------------------------------------------ #
    def report_stop(self, sid: int, body: dict) -> dict:
        ev = self._event(sid)
        rid = body.get("request_id")
        bus = self._bus_row(sid, body.get("bus_no"))
        stop = self._stop_row(bus, body.get("stop"))
        actual = _nonneg_int(body.get("actual_minute"), "actual_minute")
        boarded_refs = body.get("boarded", [])
        if not isinstance(boarded_refs, list):
            raise BadRequest("boarded 必须是预订编号数组", code="invalid_boarded")

        # 依序报站：目标必须是本班第一个未报站
        next_row = self.conn.execute(
            "SELECT position FROM shuttle_stop WHERE bus_id=? "
            "AND actual_minute IS NULL ORDER BY position LIMIT 1",
            (bus["id"],)).fetchone()
        if stop["actual_minute"] is not None:
            raise Conflict(
                f"站点 {bus['bus_no']}#{stop['position']} 已报站（实际 "
                f"{stop['actual_minute']}），重复报站请用相同 request_id 重放",
                code="stop_already_reported")
        if next_row is None or stop["position"] != next_row["position"]:
            raise BadRequest(
                "班车必须依序报站：下一应报站序号为 "
                f"{next_row['position'] if next_row else '?'}，"
                f"本次为 {stop['position']}",
                code="reports_must_be_sequential")

        # 实际分钟按整场办理顺序不倒退
        clock = int(ev["clock_minute"])
        if actual < clock:
            raise Conflict(
                f"实际到站分钟 {actual} 早于本场已办理的当前分钟水位 {clock}",
                code="actual_minute_rewind",
                details={"actual_minute": actual, "clock_minute": clock})

        seq = self._next_op_seq(sid)

        # 内联后续预计时刻更新：只允许本车、后续站、未报站；与报站实际时刻
        # 一起做“严格递增”校验，全部通过后与报站在同一事务内落库。
        inline_updates = body.get("updates")
        if inline_updates is not None and not isinstance(inline_updates, list):
            raise BadRequest("updates 必须是数组", code="invalid_update")
        if inline_updates:
            proposed: dict[int, int] = {}
            for u in inline_updates:
                st = self._stop_row(bus, u.get("stop"))
                if st["position"] <= stop["position"]:
                    raise BadRequest("报站内联更新只能针对后续站点",
                                     code="inline_update_not_following")
                if st["actual_minute"] is not None:
                    raise Conflict("后续站点已报站", code="stop_already_reported")
                proposed[st["id"]] = _nonneg_int(u.get("minute"),
                                                 "updates.minute")
            stops = self.conn.execute(
                "SELECT * FROM shuttle_stop WHERE bus_id=? ORDER BY position",
                (bus["id"],)).fetchall()
            eff = []
            for s in stops:
                if s["id"] == stop["id"]:
                    m = actual
                elif s["actual_minute"] is not None:
                    m = int(s["actual_minute"])
                elif s["id"] in proposed:
                    m = proposed[s["id"]]
                else:
                    m = int(s["est_minute"])
                eff.append((int(s["position"]), m))
            for k in range(1, len(eff)):
                if eff[k][1] <= eff[k - 1][1]:
                    raise BadRequest(
                        "报站同时更新后，班车各站分钟须严格递增",
                        code="minutes_not_strictly_increasing",
                        details={"at_position": eff[k][0]})
            for stop_id, minute in proposed.items():
                self.conn.execute(
                    "UPDATE shuttle_stop SET est_minute=? WHERE id=?",
                    (minute, stop_id))

        # 落报站
        self.conn.execute(
            "UPDATE shuttle_stop SET actual_minute=?, report_seq=?, "
            "reported_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
            (actual, seq, stop["id"]))
        self.conn.execute(
            "UPDATE shuttle_event SET clock_minute=? WHERE id=?",
            (actual, sid))

        # 实到上车名单校验 + 置 onboard
        boarded_legs: list[dict] = []
        seen_refs: set[str] = set()
        for ref in boarded_refs:
            key = str(ref)
            if key in seen_refs:
                raise BadRequest(f"boarded 名单中预订编号重复: {ref}",
                                 code="duplicate_boarded_booking")
            seen_refs.add(key)
            booking = self._booking_row(sid, ref)
            leg = self.conn.execute(
                "SELECT * FROM shuttle_leg WHERE booking_id=? AND bus_id=? "
                "AND board_stop_id=? AND status='planned'",
                (booking["id"], bus["id"], stop["id"])).fetchone()
            if leg is None:
                raise BadRequest(
                    f"预订 {booking['booking_no']} 没有在班车 {bus['bus_no']} "
                    f"第 {stop['position']} 站（{stop['control_code']}）"
                    "的当前有效上车腿；当前预订是实到上车的依据",
                    code="boarded_booking_mismatch",
                    details={"booking_no": booking["booking_no"],
                             "bus_no": bus["bus_no"],
                             "position": stop["position"],
                             "control_code": stop["control_code"]})
            self.conn.execute(
                "UPDATE shuttle_leg SET status='onboard', board_actual_minute=? "
                "WHERE id=?", (actual, leg["id"]))
            boarded_legs.append(dict(leg))

        boarded_leg_ids = {l["id"] for l in boarded_legs}

        # 本站下车：在乘且下车站为本站的腿 -> alighted
        alighted_rows = self.conn.execute(
            "SELECT l.*, b.booking_no AS booking_no, g.code AS group_code "
            "FROM shuttle_leg l "
            "JOIN shuttle_booking b ON b.id=l.booking_id "
            "JOIN shuttle_group g ON g.id=l.group_id "
            "WHERE l.bus_id=? AND l.alight_stop_id=? AND l.status='onboard'",
            (bus["id"], stop["id"])).fetchall()
        alighted = []
        for r in alighted_rows:
            self.conn.execute(
                "UPDATE shuttle_leg SET status='alighted', "
                "alight_actual_minute=? WHERE id=?", (actual, r["id"]))
            alighted.append(dict(r))

        # 原定本站上车但不在实到名单 -> missed（未乘释放）
        missed_rows = self.conn.execute(
            "SELECT l.*, b.booking_no AS booking_no, g.code AS group_code "
            "FROM shuttle_leg l "
            "JOIN shuttle_booking b ON b.id=l.booking_id "
            "JOIN shuttle_group g ON g.id=l.group_id "
            "WHERE l.bus_id=? AND l.board_stop_id=? AND l.status='planned'",
            (bus["id"], stop["id"])).fetchall()
        missed = []
        for r in missed_rows:
            self.conn.execute(
                "UPDATE shuttle_leg SET status='missed' WHERE id=?", (r["id"],))
            missed.append(dict(r))

        recovery = self._run_recovery(sid, trigger="report",
                                      request_id=rid, op_seq=seq)

        result = {
            "event_id": sid,
            "op_seq": seq,
            "clock_minute": actual,
            "stop": {"bus_no": bus["bus_no"], "position": stop["position"],
                     "control_code": stop["control_code"],
                     "actual_minute": actual},
            "boarded": [{"booking_no": self._booking_no_of_leg(l),
                         "group_code": self._group_code_of_leg(l),
                         "leg_id": l["id"],
                         "board_actual_minute": actual}
                        for l in boarded_legs],
            "alighted": [{"booking_no": r["booking_no"],
                          "group_code": r["group_code"], "leg_id": r["id"],
                          "alight_actual_minute": actual} for r in alighted],
            "missed_boarding": [{"booking_no": r["booking_no"],
                                  "group_code": r["group_code"],
                                  "leg_id": r["id"]} for r in missed],
            "recovery": recovery,
        }
        self._insert_op(
            sid, seq, "report", rid,
            f"报站 班车{bus['bus_no']} {stop['control_code']}@"
            f"{stop['position']} 实际{actual}：上车 {len(boarded_legs)}、"
            f"下车 {len(alighted)}、漏乘 {len(missed)}", result)
        return result

    def _booking_no_of_leg(self, leg: dict) -> str:
        return self.conn.execute(
            "SELECT booking_no FROM shuttle_booking WHERE id=?",
            (leg["booking_id"],)).fetchone()["booking_no"]

    def _group_code_of_leg(self, leg: dict) -> str:
        return self.conn.execute(
            "SELECT code FROM shuttle_group WHERE id=?",
            (leg["group_id"],)).fetchone()["code"]

    # ------------------------------------------------------------------ #
    # 恢复扫查 + 精确字典序分配
    # ------------------------------------------------------------------ #
    def _occupancy(self, sid: int) -> dict[tuple[int, int], int]:
        """当前 active 腿（planned/onboard）在各 (班车, 段序号) 上的占用。"""
        occ: dict[tuple[int, int], int] = {}
        rows = self.conn.execute(
            "SELECT bus_id, board_position, alight_position, size "
            "FROM shuttle_leg WHERE event_id=? AND status IN ('planned','onboard')",
            (sid,)).fetchall()
        for r in rows:
            for seg in range(int(r["board_position"]), int(r["alight_position"])):
                key = (int(r["bus_id"]), seg)
                occ[key] = occ.get(key, 0) + int(r["size"])
        return occ

    def _enumerate_itineraries(self, world: dict, *, origin_cid: int,
                               dest_cid: int, lower_min: int,
                               latest_min: int, size: int,
                               used_bus_ids: set[int], max_legs: int,
                               clock: int, transfer: int) -> list[dict]:
        """枚举余程可行行程（仅时间/换乘/上车点资格/终点；容量由调用方检查）。

        每条行程的最后一条腿必须在 dest_cid 下车。
        返回按规格排序的候选：(到达分钟, 逐腿 [班号键, 上车站序号, 下车站序号])。
        """
        candidates: list[dict] = []
        buses = [b for b in world["buses"] if b["id"] not in used_bus_ids]

        def eligible_board(s: dict) -> bool:
            # 尚未报站 且 预计分钟不早于当前分钟
            return s["actual_minute"] is None and int(s["est_minute"]) >= clock

        def make_leg(bus: dict, bs: dict, as_: dict) -> dict:
            return {
                "bus_id": bus["id"], "bus_no": bus["bus_no"],
                "seats": int(bus["seats"]),
                "board_stop_id": bs["id"], "alight_stop_id": as_["id"],
                "board_position": int(bs["position"]),
                "alight_position": int(as_["position"]),
                "board_code": bs["control_code"], "alight_code": as_["control_code"],
                "board_minute": int(bs["est_minute"]),
                "alight_minute": int(as_["est_minute"]),
            }

        def demand_of(legs: list[dict]) -> list[tuple[int, int, int]]:
            dem: list[tuple[int, int, int]] = []
            for l in legs:
                for seg in range(l["board_position"], l["alight_position"]):
                    dem.append((l["bus_id"], seg, size))
            return dem

        # ---- 直达：一条腿，origin 站上，终点方向任意后续站下（由 latest 约束）
        for b in buses:
            stops = b["stops"]
            for i, bs in enumerate(stops):
                if bs["control_id"] != origin_cid:
                    continue
                if not eligible_board(bs) or int(bs["est_minute"]) < lower_min:
                    continue
                for j in range(i + 1, len(stops)):
                    as_ = stops[j]
                    if int(as_["control_id"]) != dest_cid:
                        continue  # 直达行程必须到组的终点
                    arrival = int(as_["est_minute"])
                    if arrival > latest_min:
                        continue
                    leg = make_leg(b, bs, as_)
                    rank = (arrival, _bus_sort_key(b["bus_no"]),
                            int(bs["position"]), int(as_["position"]))
                    candidates.append({
                        "rank": rank, "arrival": arrival,
                        "legs": [leg], "demand": demand_of([leg]),
                        "transfers": 0})

        # ---- 一次换乘：leg1 origin -> M；leg2 M -> 终点方向
        if max_legs >= 2:
            for a in buses:
                sa = a["stops"]
                for i, bs in enumerate(sa):
                    if bs["control_id"] != origin_cid:
                        continue
                    if not eligible_board(bs) or int(bs["est_minute"]) < lower_min:
                        continue
                    for j in range(i + 1, len(sa)):
                        as_a = sa[j]
                        m_cid = as_a["control_id"]
                        arr_a = int(as_a["est_minute"])
                        for b2 in buses:
                            if b2["id"] == a["id"]:
                                continue
                            sb = b2["stops"]
                            for k, bs2 in enumerate(sb):
                                if bs2["control_id"] != m_cid:
                                    continue
                                if not eligible_board(bs2):
                                    continue
                                board2 = int(bs2["est_minute"])
                                if board2 < arr_a + transfer:
                                    continue
                                for l in range(k + 1, len(sb)):
                                    as_b = sb[l]
                                    if int(as_b["control_id"]) != dest_cid:
                                        continue  # 换乘行程末腿必须到终点
                                    arrival = int(as_b["est_minute"])
                                    if arrival > latest_min:
                                        continue
                                    leg1 = make_leg(a, bs, as_a)
                                    leg2 = make_leg(b2, bs2, as_b)
                                    rank = (arrival,
                                            _bus_sort_key(a["bus_no"]),
                                            int(bs["position"]), int(as_a["position"]),
                                            _bus_sort_key(b2["bus_no"]),
                                            int(bs2["position"]), int(as_b["position"]))
                                    candidates.append({
                                        "rank": rank, "arrival": arrival,
                                        "legs": [leg1, leg2],
                                        "demand": demand_of([leg1, leg2]),
                                        "transfers": 1})

        candidates.sort(key=lambda c: c["rank"])
        # 同一容量需求签名只保留排序键最优的一条（容量效果完全相同，
        # 次优行程在任何分配中都不可能更优），大幅缩小恢复搜索。
        dedup: dict[tuple, dict] = {}
        for c in candidates:
            sig = tuple(sorted(c["demand"]))
            old = dedup.get(sig)
            if old is None or c["rank"] < old["rank"]:
                dedup[sig] = c
        return sorted(dedup.values(), key=lambda c: c["rank"])

    @staticmethod
    def _candidate_fits(c: dict, occ: dict, seats: dict[int, int]) -> bool:
        for bus_id, seg, size in c["demand"]:
            if occ.get((bus_id, seg), 0) + size > seats.get(bus_id, 0):
                return False
        return True

    def _evaluate_group(self, g: dict, world: dict) -> dict:
        """评估一个非 arrived 组的当前链；必要时释放断开的未乘腿。

        返回 {"kind": "arrived"|"keep"|"replan", ...}。
        本方法在调用方事务内直接 UPDATE 腿状态 / 组 lifecycle。
        """
        sid = g["event_id"]
        T = int(world["event"]["transfer_minutes"])
        clock = int(world["event"]["clock_minute"])
        latest = int(g["latest"])
        dest_cid = int(g["dest_control_id"])
        stop_by_id = world["stop_by_id"]

        legs = [dict(r) for r in self.conn.execute(
            "SELECT * FROM shuttle_leg WHERE group_id=? ORDER BY chain_seq,id",
            (g["id"],)).fetchall()]
        riding = [l for l in legs if l["status"] == "onboard"]
        planned = [l for l in legs if l["status"] == "planned"]
        done = [l for l in legs if l["status"] == "alighted"]
        used = {int(l["bus_id"]) for l in legs
                if l["status"] in ("alighted", "onboard")}

        def alight_cid(l):
            return int(stop_by_id[l["alight_stop_id"]]["control_id"])

        def board_cid(l):
            return int(stop_by_id[l["board_stop_id"]]["control_id"])

        def release(leg_ids: list[int]) -> None:
            if leg_ids:
                self.conn.executemany(
                    "UPDATE shuttle_leg SET status='released' WHERE id=?",
                    [(i,) for i in leg_ids])

        def leg_feasible_after(leg: dict, prev_alight_min: int) -> tuple[bool, str]:
            """检查一条未来腿相对上一段实际/预计下车时刻的接续。"""
            bs = stop_by_id[leg["board_stop_id"]]
            as_ = stop_by_id[leg["alight_stop_id"]]
            if bs["actual_minute"] is not None or int(bs["est_minute"]) < clock:
                return False, "boarding_stop_closed_or_past"
            board_min = int(bs["est_minute"])
            if board_min < prev_alight_min + T:
                return False, "transfer_time_insufficient"
            if int(as_["est_minute"]) > latest:
                return False, "arrive_after_latest"
            return True, "ok"

        # 1) 已到终点：没有在乘/计划腿，且有腿在终点下车
        if not planned and not riding and any(
                alight_cid(l) == dest_cid for l in done):
            self.conn.execute(
                "UPDATE shuttle_group SET lifecycle='arrived' WHERE id=?",
                (g["id"],))
            return {"kind": "arrived"}

        # 2) 正在车上
        if riding:
            ob = riding[0]
            as_stop = stop_by_id[ob["alight_stop_id"]]
            if int(as_stop["control_id"]) == dest_cid:
                # 仅剩到终点的一段在乘：继续乘坐，即使预计晚到
                return {"kind": "keep", "reason": "riding_final_leg_to_destination"}
            alight_min = (int(ob["alight_actual_minute"])
                          if ob["alight_actual_minute"] is not None
                          else int(as_stop["est_minute"]))
            nxts = sorted(
                [l for l in planned if l["chain_seq"] > ob["chain_seq"]],
                key=lambda l: l["chain_seq"])
            if nxts:
                nxt = nxts[0]
                bs = stop_by_id[nxt["board_stop_id"]]
                same_point = int(bs["control_id"]) == int(as_stop["control_id"])
                ok, why = (leg_feasible_after(nxt, alight_min)
                           if same_point else (False, "transfer_point_mismatch"))
                if ok and len(nxts) == 1:
                    return {"kind": "keep", "reason": "remaining_chain_feasible"}
                release([l["id"] for l in nxts])
                return {"kind": "replan",
                        "origin_cid": int(as_stop["control_id"]),
                        "lower_min": alight_min + T,
                        "used_bus_ids": used,
                        "broken_reason": why if not same_point else
                                         "remaining_chain_broken",
                        "released": [l["id"] for l in nxts]}
            return {"kind": "replan",
                    "origin_cid": int(as_stop["control_id"]),
                    "lower_min": alight_min + T,
                    "used_bus_ids": used,
                    "broken_reason": "no_remainder_booking",
                    "released": []}

        # 3) 已下车（有 alighted 腿，无在乘）
        if done:
            last = max(done, key=lambda l: int(l["chain_seq"]))
            ps = stop_by_id[last["alight_stop_id"]]
            actual_alight = int(last["alight_actual_minute"]
                                if last["alight_actual_minute"] is not None else
                                int(ps["actual_minute"] or ps["est_minute"]))
            nxts = sorted(
                [l for l in planned if l["chain_seq"] > last["chain_seq"]],
                key=lambda l: l["chain_seq"])
            if nxts:
                nxt = nxts[0]
                bs = stop_by_id[nxt["board_stop_id"]]
                same_point = int(bs["control_id"]) == int(ps["control_id"])
                ok, why = (leg_feasible_after(nxt, actual_alight)
                           if same_point else (False, "transfer_point_mismatch"))
                if ok and len(nxts) == 1:
                    return {"kind": "keep", "reason": "remaining_chain_feasible"}
                release([l["id"] for l in nxts])
                return {"kind": "replan",
                        "origin_cid": int(ps["control_id"]),
                        "lower_min": actual_alight + T,
                        "used_bus_ids": used,
                        "broken_reason": why if not same_point else
                                         "remaining_chain_broken",
                        "released": [l["id"] for l in nxts]}
            return {"kind": "replan",
                    "origin_cid": int(ps["control_id"]),
                    "lower_min": actual_alight + T,
                    "used_bus_ids": used,
                    "broken_reason": "no_remainder_booking",
                    "released": []}

        # 4) 从未上过车：校验整条 planned 链（可能含 missed 之后的残链）
        if planned:
            ordered = sorted(planned, key=lambda l: int(l["chain_seq"]))
            cur_cid = int(g["origin_control_id"])
            prev_alight: int | None = None
            chain_ok = True
            why = "chain_broken"
            for i, leg in enumerate(ordered):
                bs = stop_by_id[leg["board_stop_id"]]
                as_ = stop_by_id[leg["alight_stop_id"]]
                if int(bs["control_id"]) != cur_cid:
                    chain_ok = False
                    why = "chain_gap"
                    break
                if bs["actual_minute"] is not None or int(bs["est_minute"]) < clock:
                    chain_ok = False
                    why = "boarding_stop_closed_or_past"
                    break
                board_min = int(bs["est_minute"])
                if i == 0:
                    if board_min < int(g["earliest"]):
                        chain_ok = False
                        why = "board_before_earliest"
                        break
                else:
                    if board_min < int(prev_alight) + T:
                        chain_ok = False
                        why = "transfer_time_insufficient"
                        break
                if int(as_["est_minute"]) > latest:
                    chain_ok = False
                    why = "arrive_after_latest"
                    break
                cur_cid = int(as_["control_id"])
                prev_alight = int(as_["est_minute"])
            if chain_ok:
                return {"kind": "keep", "reason": "initial_chain_feasible"}
            release([l["id"] for l in ordered])
            return {"kind": "replan",
                    "origin_cid": int(g["origin_control_id"]),
                    "lower_min": int(g["earliest"]),
                    "used_bus_ids": set(),
                    "broken_reason": why,
                    "released": [l["id"] for l in ordered]}

        # 5) 没有任何活腿（此前待安置且未重新成功）：从原起点重来
        return {"kind": "replan",
                "origin_cid": int(g["origin_control_id"]),
                "lower_min": int(g["earliest"]),
                "used_bus_ids": set(),
                "broken_reason": "previously_unplaced",
                "released": []}

    @staticmethod
    def _add_demand(c: dict, occ: dict) -> dict:
        new_occ = dict(occ)
        for bus_id, seg, size in c["demand"]:
            new_occ[(bus_id, seg)] = new_occ.get((bus_id, seg), 0) + size
        return new_occ

    def _max_placeable(self, lists: list[list[dict]], occ0: dict,
                       seats: dict[int, int]) -> int:
        """容量约束下最多能安置多少组（精确分支限界；n<=12）。

        仅求数量，搜索顺序按候选数最少的组优先（MRV）以尽快找到上界；
        上界剪枝 ``已安置 + 剩余组数 <=  incumbent`` 保证结果精确。
        """
        n = len(lists)
        if n == 0:
            return 0
        order = sorted(range(n), key=lambda i: len(lists[i]))
        best = 0

        def dfs(k: int, occ: dict, count: int) -> None:
            nonlocal best
            if count + (n - k) <= best:
                return
            if k == n:
                if count > best:
                    best = count
                return
            gi = order[k]
            dfs(k + 1, occ, count)  # 本组不安置
            for c in lists[gi]:
                if self._candidate_fits(c, occ, seats):
                    dfs(k + 1, self._add_demand(c, occ), count + 1)
                    if best == n:  # 绝对上界已达，无需再搜
                        return

        dfs(0, dict(occ0), 0)
        return best

    def _can_reach(self, lists: list[list[dict]], occ0: dict,
                   seats: dict[int, int], need: int) -> bool:
        """是否存在至少安置 need 组的分配（精确 DFS，达到 need 即成功）。"""
        if need <= 0:
            return True
        n = len(lists)
        order = sorted(range(n), key=lambda i: len(lists[i]))

        def dfs(k: int, occ: dict, count: int) -> bool:
            if count >= need:
                return True
            if count + (n - k) < need:
                return False
            if k == n:
                return count >= need
            gi = order[k]
            if dfs(k + 1, occ, count):  # 跳过本组
                return True
            for c in lists[gi]:
                if self._candidate_fits(c, occ, seats) and \
                        dfs(k + 1, self._add_demand(c, occ), count + 1):
                    return True
            return False

        return dfs(0, dict(occ0), 0)

    def _optimize(self, groups: list[dict], states: list[dict],
                  cand_lists: list[list[dict]], occ0: dict,
                  seats: dict[int, int]) -> list[dict | None]:
        """按规格字典序的恢复分配，返回与 groups（原订位顺序）对齐的候选/None。

        构造方式（与规则的 tie-break 逐条对应）：
        1. 先用精确 oracle 求最大可安置组数 K（“先让最多的组能在期限内到达”）；
        2. 按 ord 逐组贪心：只要存在与已固定前缀相容、且能凑齐 K 的方案，
           就安置本组（“按原订位顺序逐组比较，优先安排较早预订的组”）；
        3. 本组在候选排序（预计到达、班号、上下车站序号）中取第一个仍能
           完成 K 组的行程（“逐组取预计更早到达的行程，再比较班车编号和
           上下车站序号”）；否则本组留空 -> 待安置。
        """
        n = len(groups)
        if n == 0:
            return []
        k_max = self._max_placeable(cand_lists, occ0, seats)
        choices: list[dict | None] = [None] * n
        occ = dict(occ0)
        placed_prefix = 0
        for i in range(n):
            need_after = k_max - placed_prefix - 1
            chosen: dict | None = None
            for c in cand_lists[i]:  # cand_lists[i] 已按规格排序
                if not self._candidate_fits(c, occ, seats):
                    continue
                new_occ = self._add_demand(c, occ)
                if self._can_reach(cand_lists[i + 1:], new_occ, seats,
                                   max(0, need_after)):
                    chosen = c
                    break
            if chosen is not None:
                choices[i] = chosen
                occ = self._add_demand(chosen, occ)
                placed_prefix += 1
        return choices

    def _run_recovery(self, sid: int, *, trigger: str,
                      request_id: str | None, op_seq: int) -> dict:
        """恢复扫查主流程：评估 -> 释放 -> 枚举 -> 字典序分配 -> 落新预订。"""
        world = self._world(sid)
        seats = {b["id"]: int(b["seats"]) for b in world["buses"]}
        groups = [dict(r) for r in self.conn.execute(
            "SELECT * FROM shuttle_group WHERE event_id=? "
            "AND lifecycle!='arrived' ORDER BY ord,id", (sid,)).fetchall()]

        candidates_g: list[dict] = []
        states: list[dict] = []
        retained: list[dict] = []
        for g in groups:
            decision = self._evaluate_group(g, world)
            if decision["kind"] == "arrived":
                continue
            if decision["kind"] == "keep":
                self.conn.execute(
                    "UPDATE shuttle_group SET lifecycle='active' WHERE id=?",
                    (g["id"],))
                retained.append({"group_code": g["code"],
                                "reason": decision["reason"]})
                continue
            candidates_g.append(g)
            states.append(decision)

        occ0 = self._occupancy(sid)
        cand_lists: list[list[dict]] = []
        for g, st in zip(candidates_g, states):
            cands = self._enumerate_itineraries(
                world,
                origin_cid=st["origin_cid"],
                dest_cid=int(g["dest_control_id"]),
                lower_min=st["lower_min"],
                latest_min=int(g["latest"]),
                size=int(g["size"]),
                used_bus_ids=set(st["used_bus_ids"]),
                max_legs=2 - len(st["used_bus_ids"]),
                clock=int(world["event"]["clock_minute"]),
                transfer=int(world["event"]["transfer_minutes"]))
            cand_lists.append(cands)

        choices = self._optimize(candidates_g, states, cand_lists, occ0, seats)

        placed: list[dict] = []
        unplaced: list[dict] = []
        for idx, (g, st, c) in enumerate(
                zip(candidates_g, states, choices)):
            if c is None:
                self.conn.execute(
                    "UPDATE shuttle_group SET lifecycle='unplaced' WHERE id=?",
                    (g["id"],))
                unplaced.append({
                    "group_code": g["code"], "size": int(g["size"]),
                    "reason": st["broken_reason"],
                    "candidate_itineraries": len(cand_lists[idx])})
                continue
            booking_no = f"SB{self._seq('shuttle_booking'):06d}"
            bcur = self.conn.execute(
                "INSERT INTO shuttle_booking(event_id,booking_no,group_id,"
                "kind,recovery_seq,trigger,reason,request_id) "
                "VALUES(?,?,?, 'recovery',?,?,?,?)",
                (sid, booking_no, g["id"], op_seq, trigger,
                 st["broken_reason"], request_id))
            bid = int(bcur.lastrowid)
            max_chain = self.conn.execute(
                "SELECT COALESCE(MAX(chain_seq),0) AS m FROM shuttle_leg "
                "WHERE group_id=?", (g["id"],)).fetchone()["m"]
            self._insert_legs(bid, g["id"], c, start_chain_seq=int(max_chain) + 1)
            self.conn.execute(
                "UPDATE shuttle_group SET lifecycle='active' WHERE id=?",
                (g["id"],))
            view = self._booking_view(self._booking_row(sid, booking_no))
            placed.append({
                "group_code": g["code"], "size": int(g["size"]),
                "booking_no": booking_no, "booking_id": bid,
                "reason": st["broken_reason"],
                "itinerary": [{"bus_no": l["bus_no"],
                               "board": l["board"]["control_code"],
                               "alight": l["alight"]["control_code"],
                               "board_minute": l["board"]["minute"],
                               "alight_minute": l["alight"]["minute"]}
                              for l in view["legs"]]})

        return {"trigger": trigger, "op_seq": op_seq,
                "clock_minute": int(world["event"]["clock_minute"]),
                "retained": retained, "placed": placed,
                "unplaced": unplaced,
                "summary": {"candidate_groups": len(candidates_g),
                            "placed_groups": len(placed),
                            "unplaced_groups": len(unplaced),
                            "retained_groups": len(retained)}}

    def _insert_legs(self, booking_id: int, group_id: int, cand: dict,
                     start_chain_seq: int) -> None:
        for seq, leg in enumerate(cand["legs"], start=1):
            self.conn.execute(
                """INSERT INTO shuttle_leg(booking_id,event_id,group_id,leg_seq,
                   chain_seq,bus_id,board_stop_id,alight_stop_id,board_position,
                   alight_position,size,status,rank_key)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?, 'planned',?)""",
                (booking_id,
                 self.conn.execute("SELECT event_id FROM shuttle_booking WHERE id=?",
                                   (booking_id,)).fetchone()["event_id"],
                 group_id, seq, start_chain_seq + seq - 1,
                 leg["bus_id"], leg["board_stop_id"], leg["alight_stop_id"],
                 leg["board_position"], leg["alight_position"],
                 cand.get("size") or self._group_size(group_id),
                 _rank_json(cand["rank"])))

    def _group_size(self, gid: int) -> int:
        return int(self.conn.execute(
            "SELECT size FROM shuttle_group WHERE id=?", (gid,)).fetchone()["size"])

    # ------------------------------------------------------------------ #
    # 读模型 / 视图
    # ------------------------------------------------------------------ #
    def _leg_view(self, r: dict) -> dict:
        stop_by_id_cache: dict[int, dict] = {}
        def stop(sid_: int) -> dict:
            if sid_ not in stop_by_id_cache:
                stop_by_id_cache[sid_] = dict(self.conn.execute(
                    """SELECT s.*, c.code AS control_code, c.name AS control_name
                       FROM shuttle_stop s JOIN control c ON c.id=s.control_id
                       WHERE s.id=?""", (sid_,)).fetchone())
            return stop_by_id_cache[sid_]
        bs, as_ = stop(r["board_stop_id"]), stop(r["alight_stop_id"])
        bus = self.conn.execute("SELECT bus_no,seats FROM shuttle_bus WHERE id=?",
                                 (r["bus_id"],)).fetchone()
        return {
            "leg_id": r["id"], "leg_seq": r["leg_seq"],
            "chain_seq": r["chain_seq"], "status": r["status"],
            "bus_id": r["bus_id"], "bus_no": bus["bus_no"], "seats": bus["seats"],
            "size": r["size"],
            "board": {"position": r["board_position"],
                      "control_code": bs["control_code"],
                      "control_name": bs["control_name"],
                      "estimated_minute": bs["est_minute"],
                      "actual_minute": bs["actual_minute"],
                      "minute": (r["board_actual_minute"]
                                 if r["board_actual_minute"] is not None
                                 else bs["est_minute"])},
            "alight": {"position": r["alight_position"],
                       "control_code": as_["control_code"],
                       "control_name": as_["control_name"],
                       "estimated_minute": as_["est_minute"],
                       "actual_minute": as_["actual_minute"],
                       "minute": (r["alight_actual_minute"]
                                  if r["alight_actual_minute"] is not None
                                  else as_["est_minute"])},
            "segments": [{"seg_no": seg,
                          "from_position": seg, "to_position": seg + 1}
                         for seg in range(r["board_position"],
                                          r["alight_position"])],
            "board_actual_minute": r["board_actual_minute"],
            "alight_actual_minute": r["alight_actual_minute"],
            "rank_key": _rank_from_json(r["rank_key"]),
        }

    def _booking_view(self, row: dict) -> dict:
        legs = [dict(r) for r in self.conn.execute(
            "SELECT * FROM shuttle_leg WHERE booking_id=? ORDER BY leg_seq",
            (row["id"],)).fetchall()]
        g = self.conn.execute("SELECT * FROM shuttle_group WHERE id=?",
                             (row["group_id"],)).fetchone()
        leg_views = [self._leg_view(l) for l in legs]
        final_minute = None
        if leg_views:
            last = leg_views[-1]["alight"]
            final_minute = last["minute"]
        return {
            "booking_id": row["id"], "booking_no": row["booking_no"],
            "kind": row["kind"], "recovery_seq": row["recovery_seq"],
            "trigger": row["trigger"], "reason": row["reason"],
            "request_id": row["request_id"], "created_at": row["created_at"],
            "group_id": row["group_id"], "group_code": g["code"],
            "group_size": g["size"],
            "origin": self._control_code(g["origin_control_id"]),
            "destination": self._control_code(g["dest_control_id"]),
            "legs": leg_views,
            "arrival_minute": final_minute,
        }

    def _control_code(self, cid: int) -> str:
        return self.conn.execute("SELECT code FROM control WHERE id=?",
                                 (cid,)).fetchone()["code"]

    def _bus_view(self, row: dict) -> dict:
        stops = [dict(r) for r in self.conn.execute(
            """SELECT s.*, c.code AS control_code, c.name AS control_name
               FROM shuttle_stop s JOIN control c ON c.id=s.control_id
               WHERE s.bus_id=? ORDER BY s.position""", (row["id"],)).fetchall()]
        occ = self._occupancy_map_for_bus(row["id"])
        seg_views = []
        for k in range(len(stops) - 1):
            seg_no = k + 1
            a, b = stops[k], stops[k + 1]
            used = occ.get(seg_no, 0)
            seg_views.append({
                "seg_no": seg_no,
                "from_position": a["position"], "from_code": a["control_code"],
                "to_position": b["position"], "to_code": b["control_code"],
                "capacity": int(row["seats"]), "occupied": used,
                "remaining": int(row["seats"]) - used,
                "passed": b["actual_minute"] is not None or a["actual_minute"] is not None,
            })
        return {
            "bus_id": row["id"], "bus_no": row["bus_no"],
            "seats": int(row["seats"]), "ord": row["ord"],
            "stops": [{
                "position": s["position"], "control_code": s["control_code"],
                "control_name": s["control_name"],
                "estimated_minute": s["est_minute"],
                "actual_minute": s["actual_minute"],
                "reported": s["actual_minute"] is not None,
                "report_seq": s["report_seq"],
            } for s in stops],
            "segments": seg_views,
        }

    def _occupancy_map_for_bus(self, bus_id: int) -> dict[int, int]:
        out: dict[int, int] = {}
        rows = self.conn.execute(
            "SELECT board_position, alight_position, size FROM shuttle_leg "
            "WHERE bus_id=? AND status IN ('planned','onboard')", (bus_id,)).fetchall()
        for r in rows:
            for seg in range(int(r["board_position"]), int(r["alight_position"])):
                out[seg] = out.get(seg, 0) + int(r["size"])
        return out

    def capacity(self, sid: int) -> dict:
        self._event(sid)
        buses = [dict(r) for r in self.conn.execute(
            "SELECT * FROM shuttle_bus WHERE event_id=? ORDER BY ord,id",
            (sid,)).fetchall()]
        bus_views = [self._bus_view(b) for b in buses]
        # 每段占用者明细
        occupants: dict[tuple[int, int], list[dict]] = {}
        rows = self.conn.execute(
            """SELECT l.*, b.booking_no AS booking_no, g.code AS group_code
               FROM shuttle_leg l
               JOIN shuttle_booking b ON b.id=l.booking_id
               JOIN shuttle_group g ON g.id=l.group_id
               WHERE l.event_id=? AND l.status IN ('planned','onboard')
               ORDER BY g.ord, b.id, l.leg_seq""", (sid,)).fetchall()
        for r in rows:
            for seg in range(int(r["board_position"]), int(r["alight_position"])):
                occupants.setdefault((r["bus_id"], seg), []).append({
                    "booking_no": r["booking_no"], "group_code": r["group_code"],
                    "size": r["size"], "leg_status": r["status"],
                    "board": r["board_position"], "alight": r["alight_position"]})
        for bv in bus_views:
            bid = bv["bus_id"]
            for seg in bv["segments"]:
                seg["occupants"] = occupants.get((bid, seg["seg_no"]), [])
        return {"event_id": sid, "buses": bus_views}

    def list_events(self) -> dict:
        rows = self.conn.execute(
            "SELECT * FROM shuttle_event ORDER BY id").fetchall()
        events = []
        for r in rows:
            e = dict(r)
            e["bus_count"] = self.conn.execute(
                "SELECT COUNT(*) n FROM shuttle_bus WHERE event_id=?",
                (r["id"],)).fetchone()["n"]
            e["group_count"] = self.conn.execute(
                "SELECT COUNT(*) n FROM shuttle_group WHERE event_id=?",
                (r["id"],)).fetchone()["n"]
            e["active_group_count"] = self.conn.execute(
                "SELECT COUNT(*) n FROM shuttle_group WHERE event_id=? "
                "AND lifecycle='active'", (r["id"],)).fetchone()["n"]
            e["unplaced_group_count"] = self.conn.execute(
                "SELECT COUNT(*) n FROM shuttle_group WHERE event_id=? "
                "AND lifecycle='unplaced'", (r["id"],)).fetchone()["n"]
            e["arrived_group_count"] = self.conn.execute(
                "SELECT COUNT(*) n FROM shuttle_group WHERE event_id=? "
                "AND lifecycle='arrived'", (r["id"],)).fetchone()["n"]
            e["booking_count"] = self.conn.execute(
                "SELECT COUNT(*) n FROM shuttle_booking WHERE event_id=?",
                (r["id"],)).fetchone()["n"]
            events.append(e)
        return {"events": events}

    def get_event(self, sid: int) -> dict:
        ev = self._event(sid)
        return {
            "event": ev,
            "limits": {"max_buses": MAX_BUSES_PER_EVENT,
                       "max_stops_per_bus": MAX_STOPS_PER_BUS,
                       "max_active_groups": MAX_GROUPS_ACTIVE},
            "buses": self.capacity(sid)["buses"],
            "groups": self.list_groups(sid)["groups"],
            "bookings": self.list_bookings(sid)["bookings"],
            "ops": self.list_ops(sid)["ops"],
        }

    def list_buses(self, sid: int) -> dict:
        self._event(sid)
        return {"event_id": sid, "buses": self.capacity(sid)["buses"]}

    def list_bookings(self, sid: int) -> dict:
        self._event(sid)
        rows = self.conn.execute(
            "SELECT * FROM shuttle_booking WHERE event_id=? ORDER BY id",
            (sid,)).fetchall()
        return {"event_id": sid,
                "bookings": [self._booking_view(dict(r)) for r in rows]}

    def get_booking(self, sid: int, ref: str) -> dict:
        row = self._booking_row(sid, ref)
        return {"booking": self._booking_view(row)}

    def _group_view(self, g: dict) -> dict:
        bookings = [dict(r) for r in self.conn.execute(
            "SELECT * FROM shuttle_booking WHERE group_id=? ORDER BY id",
            (g["id"],)).fetchall()]
        all_legs = [dict(r) for r in self.conn.execute(
            "SELECT * FROM shuttle_leg WHERE group_id=? ORDER BY chain_seq,id",
            (g["id"],)).fetchall()]
        leg_views = [self._leg_view(l) for l in all_legs]
        ridden = [v for v in leg_views if v["status"] == "alighted"]
        on_board = [v for v in leg_views if v["status"] == "onboard"]
        upcoming = [v for v in leg_views if v["status"] == "planned"]
        dead = [v for v in leg_views if v["status"] in ("missed", "released")]

        if g["lifecycle"] == "arrived":
            state = "arrived"
        elif on_board:
            state = "onboard"
        elif g["lifecycle"] == "unplaced" and not upcoming:
            state = "unplaced"
        elif upcoming:
            state = "booked"
        elif g["lifecycle"] == "unplaced":
            state = "unplaced"
        else:
            state = "active"

        next_ride = None
        if upcoming:
            nxt = sorted(upcoming, key=lambda v: v["chain_seq"])[0]
            next_ride = {
                "booking_no": self._booking_no_of_leg(
                    {"booking_id": self.conn.execute(
                        "SELECT booking_id FROM shuttle_leg WHERE id=?",
                        (nxt["leg_id"],)).fetchone()["booking_id"]}),
                "bus_no": nxt["bus_no"],
                "board_stop": nxt["board"],
                "alight_stop": nxt["alight"],
                "board_minute": nxt["board"]["minute"],
            }
        current = None
        if on_board:
            ob = on_board[0]
            current = {"kind": "onboard", "bus_no": ob["bus_no"],
                       "at_stop": ob["board"], "heading_to": ob["alight"],
                       "alight_minute": ob["alight"]["minute"]}
        elif ridden:
            last = ridden[-1]
            current = {"kind": "alighted", "bus_no": last["bus_no"],
                       "at_stop": last["alight"],
                       "alight_minute": last["alight"]["minute"]}

        return {
            "group_id": g["id"], "code": g["code"], "size": g["size"],
            "ord": g["ord"], "lifecycle": g["lifecycle"], "state": state,
            "origin": self._control_code(g["origin_control_id"]),
            "destination": self._control_code(g["dest_control_id"]),
            "earliest": g["earliest"], "latest": g["latest"],
            "current": current, "next_ride": next_ride,
            "ridden_legs": [{"booking_no": self._booking_no_of_leg(
                                {"booking_id": self.conn.execute(
                                    "SELECT booking_id FROM shuttle_leg WHERE id=?",
                                    (v["leg_id"],)).fetchone()["booking_id"]}),
                             "bus_no": v["bus_no"],
                             "board_code": v["board"]["control_code"],
                             "alight_code": v["alight"]["control_code"],
                             "board_actual_minute": v["board_actual_minute"],
                             "alight_actual_minute": v["alight_actual_minute"],
                             "status": v["status"]} for v in ridden],
            "on_board_legs": [{
                "booking_no": self._booking_no_of_leg(
                    {"booking_id": self.conn.execute(
                        "SELECT booking_id FROM shuttle_leg WHERE id=?",
                        (v["leg_id"],)).fetchone()["booking_id"]}),
                "bus_no": v["bus_no"],
                "board_code": v["board"]["control_code"],
                "alight_code": v["alight"]["control_code"],
                "board_actual_minute": v["board_actual_minute"],
                "alight_eta_minute": v["alight"]["estimated_minute"]}
                for v in on_board],
            "upcoming_legs": [{
                "booking_no": self._booking_no_of_leg(
                    {"booking_id": self.conn.execute(
                        "SELECT booking_id FROM shuttle_leg WHERE id=?",
                        (v["leg_id"],)).fetchone()["booking_id"]}),
                "bus_no": v["bus_no"],
                "board_code": v["board"]["control_code"],
                "alight_code": v["alight"]["control_code"],
                "board_eta_minute": v["board"]["estimated_minute"],
                "alight_eta_minute": v["alight"]["estimated_minute"]}
                for v in upcoming],
            "released_or_missed_legs": [{
                "booking_no": self._booking_no_of_leg(
                    {"booking_id": self.conn.execute(
                        "SELECT booking_id FROM shuttle_leg WHERE id=?",
                        (v["leg_id"],)).fetchone()["booking_id"]}),
                "bus_no": v["bus_no"], "status": v["status"],
                "board_code": v["board"]["control_code"],
                "alight_code": v["alight"]["control_code"]} for v in dead],
            "bookings": [self._booking_view(r) for r in bookings],
        }

    def list_groups(self, sid: int) -> dict:
        self._event(sid)
        rows = self.conn.execute(
            "SELECT * FROM shuttle_group WHERE event_id=? ORDER BY ord,id",
            (sid,)).fetchall()
        return {"event_id": sid,
                "groups": [self._group_view(dict(r)) for r in rows]}

    def get_group(self, sid: int, token: str) -> dict:
        g = self._group_row(sid, token)
        return {"group": self._group_view(g)}

    def list_ops(self, sid: int) -> dict:
        self._event(sid)
        rows = self.conn.execute(
            "SELECT * FROM shuttle_op WHERE event_id=? ORDER BY seq", (sid,)).fetchall()
        ops = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.pop("detail_json"))
            ops.append(d)
        return {"event_id": sid, "ops": ops}
