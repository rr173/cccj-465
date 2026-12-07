# -*- coding: utf-8 -*-
"""接驳联程订位规格测试（进程内 Api + 真实 SQLite 临时库 + 真实 HTTP 线程）。

运行：python3 -I scripts/shuttle_tests.py

覆盖：
  1. 开立/班车登记校验与硬上限（12 班 / 6 站 / 12 组、检查点、不重复停靠、
     分钟严格递增、request_id 幂等）
  2. 初次订位选最早到达 + 班号/站序 tie-break；容量按相邻段独立计算；
     无可行行程 409 且整请求回滚不留组
  3. 核心叙事：一组已上第一辆车 → 前车延误 → 原第二车断连 → 恢复换订
     第三辆车；第一辆车给该组的座位一直保留到原下车站实际报站下车
  4. 报站规则：依序、实际分钟整场不倒退、名单必须匹配当前预订、
     错配整报回滚；漏乘组重新找车/待安置
  5. 恢复分配器：最大安置数、原订位顺序优先、行程键字典序（白盒）
  6. 此前待安置组在新班车登记后被一起重新安置
  7. 12 个未到终点组上限；到终点后释放名额
  8. 重启（同库重新打开）后状态与办理可继续
  9. 并发订位的容量串行不变量
 10. 真实 HTTP 路由 / 状态码 / 幂等重放
 11. 最大规模（12 班 × 6 站 × 12 组、每组数百候选）恢复性能
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import Database
from app.server import Api, Handler
from app.shuttle import (
    ShuttleService, NoFeasibleItinerary,
    MAX_BUSES_PER_EVENT, MAX_STOPS_PER_BUS, MAX_GROUPS_ACTIVE,
)
from app.settlement import BadRequest, Conflict, NotFound, SettlementApiError

PASS = 0


def ok(msg: str) -> None:
    global PASS
    PASS += 1
    print(f"  ok: {msg}")


def section(name: str) -> None:
    print(f"\n== {name} ==")


def expect_error(fn, code: str | None = None, status: int | None = None):
    try:
        fn()
    except SettlementApiError as e:
        if code is not None:
            assert e.code == code, f"期望 code={code} 实际 {e.code}（{e.message}）"
        if status is not None:
            assert e.status_code == status, (e.status_code, e.payload())
        return e
    raise AssertionError(f"期望抛出错误 {code or status}，但调用成功")


# --------------------------------------------------------------------------- #
# 搭建辅助
# --------------------------------------------------------------------------- #
def fresh_api(tmp: str, tag: str) -> tuple[Api, Database]:
    db = Database(f"{tmp}/{tag}.db")
    return Api(db), db


def mk_checkpoints(api: Api, codes=("CP_S", "CP_T", "CP_E")) -> None:
    for c in codes:
        api.create_control({"code": c, "name": f"检查点-{c}", "kind": "checkpoint"})


def open_event(api: Api, rid: str = "open", transfer: int = 5,
               code: str | None = None) -> dict:
    body = {"request_id": rid, "name": "接驳测试场", "transfer_minutes": transfer}
    if code:
        body["code"] = code
    return api.shl_open(body)


def reg_bus(api: Api, sid: int, rid: str, bno: str, seats: int,
            stops: list[tuple[str, int]]) -> dict:
    return api.shl_register_bus(sid, {
        "request_id": rid, "bus_no": bno, "seats": seats,
        "stops": [{"control_code": c, "minute": m} for c, m in stops]})


def book(api: Api, sid: int, rid: str, group: str, size: int,
         origin: str, dest: str, earliest: int = 0, latest: int = 1000) -> dict:
    return api.shl_create_booking(sid, {
        "request_id": rid, "group": group, "size": size,
        "origin": origin, "destination": dest,
        "earliest": earliest, "latest": latest})


def report(api: Api, sid: int, rid: str, bno: str, stop, actual: int,
           boarded: list[str] | None = None, updates: list[dict] | None = None) -> dict:
    body = {"request_id": rid, "bus_no": bno, "stop": stop,
            "actual_minute": actual, "boarded": boarded or []}
    if updates is not None:
        body["updates"] = updates
    return api.shl_report(sid, body)


def update_est(api: Api, sid: int, rid: str, updates: list[dict]) -> dict:
    return api.shl_update_estimates(sid, {"request_id": rid, "updates": updates})


def seg(cap: dict, bno: str, segno: int) -> dict:
    b = next(b for b in cap["buses"] if b["bus_no"] == bno)
    return next(s for s in b["segments"] if s["seg_no"] == segno)


def build_narrative(api: Api, prefix: str = "n") -> dict:
    """任务要求的核心叙事世界：S/T/E 三点；
    B1 只跑 S→T（6 座），原订 B2 T→E（8 座），延误后换 B3 T→E（8 座）。"""
    mk_checkpoints(api)
    ev = open_event(api, f"{prefix}-open", transfer=5)
    sid = ev["event_id"]
    reg_bus(api, sid, f"{prefix}-bus1", "1", 6, [("CP_S", 0), ("CP_T", 10)])
    reg_bus(api, sid, f"{prefix}-bus2", "2", 8, [("CP_T", 15), ("CP_E", 25)])
    reg_bus(api, sid, f"{prefix}-bus3", "3", 8, [("CP_T", 30), ("CP_E", 40)])
    reg_bus(api, sid, f"{prefix}-bus4", "4", 4, [("CP_T", 35), ("CP_E", 45)])
    b_g1 = book(api, sid, f"{prefix}-bk-g1", "G1", 4, "CP_S", "CP_E", 0, 60)
    b_g2 = book(api, sid, f"{prefix}-bk-g2", "G2", 2, "CP_S", "CP_E", 0, 60)
    return {"sid": sid, "g1": b_g1["booking"]["booking_no"],
            "g2": b_g2["booking"]["booking_no"]}


# --------------------------------------------------------------------------- #
# 1. 开立与登记校验 / 上限
# --------------------------------------------------------------------------- #
def test_creation_and_limits() -> None:
    section("1. 开立场次与班车登记校验、硬上限")
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "create")
        mk_checkpoints(api, ("CP_S", "CP_T", "CP_E", "CP1", "CP2", "CP3",
                            "CP4", "CP5", "CP6", "X", "Y"))
        api.create_control({"code": "ALT", "name": "替代点", "kind": "alternate"})

        expect_error(lambda: api.shl_open({"transfer_minutes": 5}),
                     code="request_id_required")
        for bad in (0, -1, 1.5, True, "5"):
            expect_error(lambda b=bad: api.shl_open(
                {"request_id": f"open-bad-{b!r}", "transfer_minutes": b}),
                code="invalid_integer")
        ev = open_event(api, "open-1", transfer=5, code="SH-DEMO")
        assert ev["code"] == "SH-DEMO" and ev["clock_minute"] == 0
        assert ev["limits"]["max_buses"] == MAX_BUSES_PER_EVENT == 12
        ok("开立接驳场（含正整数换乘分钟与上限声明）")
        expect_error(lambda: open_event(api, "open-2", code="SH-DEMO"),
                     code="shuttle_event_code_exists")

        sid = ev["event_id"]
        expect_error(lambda: reg_bus(api, sid, "bus-bad-cp", "B", 10,
                                     [("NOPE", 0), ("CP_T", 5)]),
                     code="control_not_found")
        expect_error(lambda: reg_bus(api, sid, "bus-alt", "B", 10,
                                     [("CP_S", 0), ("ALT", 5)]),
                     code="stop_must_be_checkpoint")
        expect_error(lambda: reg_bus(api, sid, "bus-one", "B", 10,
                                     [("CP_S", 0)]), code="bus_stop_minimum")
        seven = [("CP1", 0), ("CP2", 5), ("CP3", 10), ("CP4", 15),
                 ("CP5", 20), ("CP6", 25), ("CP_S", 30)]
        expect_error(lambda: reg_bus(api, sid, "bus-seven", "B", 10, seven),
                     code="bus_stop_limit")
        expect_error(lambda: reg_bus(api, sid, "bus-dupctl", "B", 10,
                                     [("CP_S", 0), ("CP_T", 5), ("CP_S", 9)]),
                     code="duplicate_stop_control")
        expect_error(lambda: reg_bus(api, sid, "bus-flat", "B", 10,
                                     [("CP_S", 0), ("CP_T", 10), ("CP_E", 10)]),
                     code="minutes_not_strictly_increasing")
        expect_error(lambda: reg_bus(api, sid, "bus-back", "B", 10,
                                     [("CP_S", 10), ("CP_T", 5)]),
                     code="minutes_not_strictly_increasing")
        expect_error(lambda: reg_bus(api, sid, "bus-seats0", "B", 0,
                                     [("CP_S", 0), ("CP_T", 5)]),
                     code="invalid_integer")
        ok("停靠点/站数/重复点/分钟递增/座位数校验全部生效且失败回滚")

        reg_bus(api, sid, "bus-ok", "B1", 10, [("CP_S", 0), ("CP_T", 5)])
        expect_error(lambda: reg_bus(api, sid, "bus-dupno", "B1", 10,
                                     [("CP_S", 0), ("CP_T", 5)]),
                     code="bus_no_exists")
        ok("班车编号场内唯一")

        # 每场最多 12 班：已登记 1 班 B1，再登记 11 班到 12，第 13 班拒绝
        for i in range(1, 12):
            reg_bus(api, sid, f"bus-limit-{i}", f"L{i:02d}", 4,
                    [("X", 0), ("Y", 3 + i)])
        expect_error(lambda: reg_bus(api, sid, "bus-over", "L13", 4,
                                     [("X", 0), ("Y", 99)]),
                     code="bus_limit_reached")
        n_buses = len(api.shl_buses(sid)["buses"])
        assert n_buses == 12, n_buses
        ok("每场 12 班上限")

        # 失败的写请求不产生幂等台账条目之外的残留：ops 只有 open + 12 登记
        ops = api.shl_ops(sid)["ops"]
        assert [o["op_type"] for o in ops].count("register_bus") == 12
        db.close()


# --------------------------------------------------------------------------- #
# 2. 初次订位选路 / tie-break / 段容量 / 无可行拒绝
# --------------------------------------------------------------------------- #
def test_initial_selection_and_capacity() -> None:
    section("2. 初次订位选路、排序键与按段容量")
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "booking")
        mk_checkpoints(api)

        # 同到达、同班序号位置：班号自然序 "2" < "10"（数字比较）
        ev = open_event(api, "open-tie", transfer=5)
        sid = ev["event_id"]
        reg_bus(api, sid, "b10", "10", 10, [("CP_S", 0), ("CP_E", 20)])
        reg_bus(api, sid, "b2", "2", 10, [("CP_S", 0), ("CP_E", 20)])
        r = book(api, sid, "bk-tie", "G-tie", 1, "CP_S", "CP_E", 0, 100)
        assert r["booking"]["legs"][0]["bus_no"] == "2", r["booking"]["legs"]
        assert r["selection"]["candidates_considered"] >= 2
        ok("到达相同按班号数值序：选 2 而非 10")

        # 最早到达优先于班号
        ev2 = open_event(api, "open-fast", transfer=5)
        sid2 = ev2["event_id"]
        reg_bus(api, sid2, "slow1", "1", 10, [("CP_S", 0), ("CP_E", 30)])
        reg_bus(api, sid2, "fast2", "2", 10, [("CP_S", 0), ("CP_E", 20)])
        r2 = book(api, sid2, "bk-fast", "G-fast", 1, "CP_S", "CP_E", 0, 100)
        assert r2["booking"]["legs"][0]["bus_no"] == "2"
        assert r2["booking"]["arrival_minute"] == 20
        ok("最早预计到达优先（即使班号更大）")

        # 一次换乘 + 换乘预留分钟约束
        ev3 = open_event(api, "open-tr", transfer=5)
        sid3 = ev3["event_id"]
        reg_bus(api, sid3, "A", "A", 10, [("CP_S", 0), ("CP_T", 10)])
        reg_bus(api, sid3, "B-ok", "B", 10, [("CP_T", 15), ("CP_E", 25)])
        reg_bus(api, sid3, "C-tight", "C", 10, [("CP_T", 12), ("CP_E", 22)])
        r3 = book(api, sid3, "bk-tr", "G-tr", 1, "CP_S", "CP_E", 0, 100)
        buses = [l["bus_no"] for l in r3["booking"]["legs"]]
        assert buses == ["A", "B"], buses  # C 换乘间隔 12-10=2 < 5 不可行
        assert r3["booking"]["arrival_minute"] == 25
        ok("直达/换乘枚举与本场正整数换乘分钟校验，选最早可行联程")

        # 容量按相邻段独立：S-M-E 三班段
        ev4 = open_event(api, "open-cap", transfer=5)
        sid4 = ev4["event_id"]
        reg_bus(api, sid4, "B", "B", 4,
                [("CP_S", 0), ("CP_T", 10), ("CP_E", 20)])
        g1 = book(api, sid4, "bk-g1", "G1", 3, "CP_S", "CP_T", 0, 100)
        g2 = book(api, sid4, "bk-g2", "G2", 3, "CP_T", "CP_E", 0, 100)
        assert g1["booking"]["legs"][0]["segments"][0]["seg_no"] == 1
        cap = api.shl_capacity(sid4)
        assert seg(cap, "B", 1)["occupied"] == 3 and seg(cap, "B", 1)["remaining"] == 1
        assert seg(cap, "B", 2)["occupied"] == 3 and seg(cap, "B", 2)["remaining"] == 1
        ok("相邻段单独计占用：S→T 与 T→E 各 3 人互不阻塞")

        # 跨两段的整组行程受两段容量同时约束
        err = expect_error(
            lambda: book(api, sid4, "bk-g3", "G3", 2, "CP_S", "CP_E", 0, 100),
            code="no_feasible_itinerary", status=409)
        assert err.details["time_feasible_itineraries"] == 1
        assert err.details["capacity_blocked"][0]["reason"] == "segment_capacity"
        assert [g["code"] for g in api.shl_groups(sid4)["groups"]] == ["G1", "G2"]
        ok("整组跨段任一段容量不足即拒绝；失败回滚不留组")

        # 人数超过全车座位 -> 无可行
        expect_error(lambda: book(api, sid4, "bk-big", "G-big", 9,
                                  "CP_S", "CP_E", 0, 100),
                     code="no_feasible_itinerary")
        ok("组人数超过座位数时直接拒绝")
        db.close()


# --------------------------------------------------------------------------- #
# 3. 核心叙事：延误换车 + 第一辆车座位保留到实际下车
# --------------------------------------------------------------------------- #
def test_narrative_delay_recovery_retention() -> None:
    section("3. 核心叙事：已上车组延误换订，原车座位保留至实际下车")
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "narr")
        ctx = build_narrative(api)
        sid = ctx["sid"]
        g1no, g2no = ctx["g1"], ctx["g2"]
        assert (g1no, g2no) == ("SB000001", "SB000002")

        # 初单结构：G1/G2 都是 B1(S→T) + B2(T→E)，预计 25 到
        bk1 = api.shl_booking(sid, g1no)["booking"]
        assert [l["bus_no"] for l in bk1["legs"]] == ["1", "2"]
        assert bk1["arrival_minute"] == 25
        cap0 = api.shl_capacity(sid)
        assert seg(cap0, "1", 1)["occupied"] == 6 and seg(cap0, "1", 1)["remaining"] == 0
        assert seg(cap0, "2", 1)["occupied"] == 6 and seg(cap0, "2", 1)["remaining"] == 2
        ok("初单占座：B1 段恰满（4+2），B2 段占 6/8")

        # B1 在 S 站报站（实际 0），两组整组实到上车
        r_s = report(api, sid, "n-rep-s", "1", "CP_S", 0, [g1no, g2no])
        assert [b["booking_no"] for b in r_s["boarded"]] == [g1no, g2no]
        assert r_s["clock_minute"] == 0
        g1 = api.shl_group(sid, "G1")["group"]
        assert g1["state"] == "onboard"
        assert g1["on_board_legs"][0]["bus_no"] == "1"
        assert g1["next_ride"]["booking_no"] == g1no
        assert g1["next_ride"]["bus_no"] == "2"
        ok("S 站报站：两组 B1 腿转在乘，下一程仍为原订 B2")

        # 调度员把 B1 的 T 站预计 10 改为 25（前车晚到 15 分钟）
        u = update_est(api, sid, "n-delay", [
            {"bus_no": "1", "stop": "CP_T", "minute": 25}])
        rec = u["recovery"]
        assert rec["summary"] == {"candidate_groups": 2, "placed_groups": 2,
                                  "unplaced_groups": 0, "retained_groups": 0}, rec
        placed = {p["group_code"]: p for p in rec["placed"]}
        assert placed["G1"]["booking_no"] == "SB000003"
        assert placed["G2"]["booking_no"] == "SB000004"
        assert [i["bus_no"] for i in placed["G1"]["itinerary"]] == ["3"]
        assert placed["G1"]["itinerary"][0]["board_minute"] == 30
        ok("延误使 B2 接续断开（25+5>15），恢复把两组改订 B3（T@30→E@40）")

        # 幂等重放同一时刻更新：返回原恢复结果与原预订号，不重复占座
        u_replay = update_est(api, sid, "n-delay", [
            {"bus_no": "1", "stop": "CP_T", "minute": 25}])
        assert [p["booking_no"] for p in u_replay["recovery"]["placed"]] == \
               ["SB000003", "SB000004"]
        ok("写请求 request_id 重放取原结果")

        # ★ 关键不变量：B1 给两组预留的 S→T 座位仍按在乘记账，一直保留
        cap = api.shl_capacity(sid)
        s1 = seg(cap, "1", 1)
        assert s1["occupied"] == 6 and s1["remaining"] == 0, s1
        occ_bookings = sorted(o["booking_no"] for o in s1["occupants"])
        assert occ_bookings == ["SB000001", "SB000002"]
        assert all(o["leg_status"] == "onboard" for o in s1["occupants"])
        # 原 B2 未乘腿已释放；B3 新腿占座
        assert seg(cap, "2", 1)["occupied"] == 0
        s3 = seg(cap, "3", 1)
        assert s3["occupied"] == 6 and s3["remaining"] == 2
        assert sorted(o["booking_no"] for o in s3["occupants"]) == \
               ["SB000003", "SB000004"]
        ok("★ 恢复后第一辆车 B1 座位仍保留给在乘两组（6/6），B2 余座释放，B3 占新座")

        g1 = api.shl_group(sid, "G1")["group"]
        assert g1["state"] == "onboard"
        assert (g1["on_board_legs"][0]["booking_no"],
                g1["on_board_legs"][0]["bus_no"],
                g1["on_board_legs"][0]["alight_code"],
                g1["on_board_legs"][0]["alight_eta_minute"]) == \
               ("SB000001", "1", "CP_T", 25)
        assert (g1["next_ride"]["booking_no"], g1["next_ride"]["bus_no"],
                g1["next_ride"]["board_stop"]["control_code"],
                g1["next_ride"]["board_minute"]) == \
               ("SB000003", "3", "CP_T", 30)
        dead = {(d["booking_no"], d["bus_no"], d["status"])
                for d in g1["released_or_missed_legs"]}
        assert ("SB000001", "2", "released") in dead
        ok("组视图同时给出已乘/在乘(B1)/后续订位(B3)/已释放旧 B2 腿")

        # B1 在 T 站报站实际 25：两组在原下车站下车 -> B1 段座位此时才释放
        r_t = report(api, sid, "n-rep-t", "1", 2, 25, [])
        assert sorted(a["booking_no"] for a in r_t["alighted"]) == \
               [g1no, g2no]
        assert r_t["recovery"]["summary"]["retained_groups"] == 2
        cap = api.shl_capacity(sid)
        assert seg(cap, "1", 1)["occupied"] == 0 and seg(cap, "1", 1)["remaining"] == 6
        assert seg(cap, "3", 1)["occupied"] == 6
        ok("★ B1 原下车站报站后视为下车，B1 预留座位此刻才释放（此前一直保留）")

        # B3 在 T 站报站实际 30，两组凭恢复预订实到上车；内联更新 E 时刻 40→42
        r_b3t = report(api, sid, "n-rep-b3t", "3", "CP_T", 30,
                       ["SB000003", "SB000004"],
                       updates=[{"stop": "CP_E", "minute": 42}])
        assert [b["booking_no"] for b in r_b3t["boarded"]] == \
               ["SB000003", "SB000004"]
        assert r_b3t["stop"]["actual_minute"] == 30
        b3 = next(b for b in api.shl_buses(sid)["buses"] if b["bus_no"] == "3")
        e_stop = next(s for s in b3["stops"] if s["control_code"] == "CP_E")
        assert e_stop["estimated_minute"] == 42
        ok("B3 T 站报站并内联更新后续 E 预计时刻为 42（严格递增 30<42）")

        # B3 在 E 站报站实际 42 -> 两组到终点
        r_e = report(api, sid, "n-rep-b3e", "3", "CP_E", 42, [])
        assert sorted(a["booking_no"] for a in r_e["alighted"]) == \
               ["SB000003", "SB000004"]
        groups = {g["code"]: g for g in api.shl_groups(sid)["groups"]}
        assert groups["G1"]["lifecycle"] == "arrived" and groups["G1"]["state"] == "arrived"
        assert groups["G2"]["lifecycle"] == "arrived"
        cap = api.shl_capacity(sid)
        assert all(s["occupied"] == 0 for b in cap["buses"] for s in b["segments"])
        ops = api.shl_ops(sid)["ops"]
        assert [o["seq"] for o in ops] == list(range(1, len(ops) + 1))
        assert [o["op_type"] for o in ops] == [
            "open", "register_bus", "register_bus", "register_bus", "register_bus",
            "create_booking", "create_booking", "report", "update_estimates",
            "report", "report", "report"]
        ok("终点报站后两组 arrived、全场段占用清零；办理日志 seq 连续可解释")
        db.close()


# --------------------------------------------------------------------------- #
# 4. 报站规则：依序 / 不倒退 / 名单匹配 / 回滚 / 漏乘
# --------------------------------------------------------------------------- #
def test_report_validation_and_missed() -> None:
    section("4. 报站校验、原子回滚与漏乘重新找车")
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "report")
        mk_checkpoints(api)
        sid = open_event(api, "r-open", transfer=5)["event_id"]
        reg_bus(api, sid, "r-b1", "1", 10,
                [("CP_S", 0), ("CP_T", 10), ("CP_E", 20)])
        reg_bus(api, sid, "r-b2", "2", 10, [("CP_T", 15), ("CP_E", 25)])
        book(api, sid, "r-g1", "G1", 1, "CP_S", "CP_E", 0, 100)  # 选 B1 直达(20)

        # 不依序：直接报第 3 站 E
        expect_error(lambda: report(api, sid, "r-seq-bad", "1", "CP_E", 20),
                     code="reports_must_be_sequential")
        # 名单引用不存在的预订
        expect_error(lambda: report(api, sid, "r-bad-ref", "1", "CP_S", 0,
                                     ["SB999999"]), code="booking_not_found")
        # 名单预订与本站腿不匹配（SB000001 的腿是 S→E，不在 S 站 planned 之外…
        # 它在 S 站确有 planned 上车腿，故先正常报 S 上车，再在 T 站错挂该单）
        r0 = report(api, sid, "r-s", "1", "CP_S", 0, ["SB000001"])
        assert r0["boarded"][0]["booking_no"] == "SB000001"
        expect_error(lambda: report(api, sid, "r-mismatch", "1", "CP_T", 10,
                                    ["SB000001"]),
                     code="boarded_booking_mismatch")
        # 失败回滚：T 站仍未报、时钟仍 0、SB1 腿仍 onboard
        st_t = next(s for b in api.shl_buses(sid)["buses"]
                    if b["bus_no"] == "1" for s in b["stops"]
                    if s["position"] == 2)
        assert st_t["actual_minute"] is None
        assert api.shl_get(sid)["event"]["clock_minute"] == 0
        leg = api.shuttle.conn.execute(
            "SELECT status FROM shuttle_leg WHERE booking_id="
            "(SELECT id FROM shuttle_booking WHERE booking_no='SB000001')"
        ).fetchone()["status"]
        assert leg == "onboard"
        ok("错配报站整请求回滚：站点/时钟/腿状态均不变")

        # 实际分钟倒退（先报 T=10 推进时钟，再尝试 E=5）
        report(api, sid, "r-t", "1", "CP_T", 10, [])
        expect_error(lambda: report(api, sid, "r-rewind", "1", "CP_E", 5),
                     code="actual_minute_rewind", status=409)
        st_e = next(s for b in api.shl_buses(sid)["buses"]
                    if b["bus_no"] == "1" for s in b["stops"]
                    if s["position"] == 3)
        assert st_e["actual_minute"] is None
        ok("实际分钟按整场办理顺序不倒退，倒退报站拒绝且不落库")

        # 已报站不可用预计更新覆盖；重复报站冲突
        expect_error(lambda: update_est(api, sid, "r-upd-reported", [
            {"bus_no": "1", "stop": "CP_T", "minute": 12}]),
            code="stop_already_reported")
        expect_error(lambda: report(api, sid, "r-t-dup", "1", "CP_T", 11),
                     code="stop_already_reported", status=409)
        # 预计更新破坏严格递增 -> 回滚
        expect_error(lambda: update_est(api, sid, "r-upd-badseq", [
            {"bus_no": "2", "stop": "CP_E", "minute": 10}]),
            code="minutes_not_strictly_increasing")
        e2 = next(s for b in api.shl_buses(sid)["buses"]
                  if b["bus_no"] == "2" for s in b["stops"]
                  if s["control_code"] == "CP_E")
        assert e2["estimated_minute"] == 25
        ok("已报站不可改、重复报站冲突、更新破坏递增时回滚")

        # 正常报 E=20 -> G1 到达
        r_e = report(api, sid, "r-e", "1", "CP_E", 20, [])
        assert r_e["alighted"][0]["group_code"] == "G1"
        assert api.shl_group(sid, "G1")["group"]["lifecycle"] == "arrived"
        db.close()

    # 漏乘场景：两个组同订 B1+B2；S 站只报 G1 上车
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "missed")
        mk_checkpoints(api)
        sid = open_event(api, "m-open", transfer=5)["event_id"]
        reg_bus(api, sid, "m-b1", "1", 10, [("CP_S", 0), ("CP_T", 10)])
        reg_bus(api, sid, "m-b2", "2", 10, [("CP_T", 15), ("CP_E", 25)])
        reg_bus(api, sid, "m-b3", "3", 10, [("CP_T", 30), ("CP_E", 40)])
        book(api, sid, "m-g1", "G1", 2, "CP_S", "CP_E", 0, 100)
        book(api, sid, "m-g2", "G2", 1, "CP_S", "CP_E", 0, 100)
        r = report(api, sid, "m-s", "1", "CP_S", 0, ["SB000001"])
        assert [m["group_code"] for m in r["missed_boarding"]] == ["G2"]
        rec = r["recovery"]
        g2 = api.shl_group(sid, "G2")["group"]
        assert g2["lifecycle"] == "unplaced" and g2["state"] == "unplaced"
        assert rec["unplaced"][0]["group_code"] == "G2"
        assert rec["unplaced"][0]["candidate_itineraries"] == 0
        # G1 的 B1+B2 链仍可兑现 -> 保留
        g1 = api.shl_group(sid, "G1")["group"]
        assert g1["state"] == "onboard" and g1["next_ride"]["bus_no"] == "2"
        # G2 未乘的 B1/B2 腿均已释放（B2 段无 G2 占用）
        cap = api.shl_capacity(sid)
        assert seg(cap, "2", 1)["occupied"] == 2  # 仅 G1 的 2 人
        ok("原定上车站未在实到名单的组判漏乘，残链释放并进入恢复；"
           "本站已报导致无车可接 -> 待安置，其余组预订保留")
        db.close()


# --------------------------------------------------------------------------- #
# 5. 恢复分配器字典序（白盒）
# --------------------------------------------------------------------------- #
def test_optimizer_lex_order() -> None:
    section("5. 恢复分配器：最大数 -> 原订位顺序 -> 行程键")
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "opt")
        svc: ShuttleService = api.shuttle

        def cand(demand, rank):
            return {"rank": tuple(rank), "demand": [tuple(d) for d in demand]}

        # 5a. 同一瓶颈段容量 2、两组各 2 人：最多安置 1 组，优先 ord 早的 G0
        lists = [
            [cand([(1, 1, 2)], (1,))],
            [cand([(1, 1, 2)], (1,))],
        ]
        choices = svc._optimize([{}, {}], [{}, {}], lists, {}, {1: 2})
        assert choices[0] is not None and choices[1] is None
        assert svc._max_placeable(lists, {}, {1: 2}) == 1
        ok("容量只够一组时安置原订位顺序更早的组")

        # 5b. 两组都能到终点（K=2）：G0 的最优行程占 seg1 会挤掉 G1，
        #     字典序最优要求 G0 退选 seg2 的次优行程，把 seg1 留给 G1
        lists2 = [
            [cand([(1, 1, 1)], (1,)), cand([(1, 2, 1)], (2,))],
            [cand([(1, 1, 1)], (1,))],
        ]
        choices2 = svc._optimize([{}, {}], [{}, {}], lists2, {}, {1: 1})
        assert choices2[0]["rank"] == (2,), choices2[0]["rank"]
        assert choices2[1]["rank"] == (1,)
        assert svc._max_placeable(lists2, {}, {1: 1}) == 2
        ok("最大安置数优先；同数时按顺序为较早组选仍能凑齐 K 的最优行程")

        # 5c. 无候选组 -> None，且不影响其他组
        lists3 = [[], [cand([(2, 1, 1)], (1,))]]
        choices3 = svc._optimize([{}, {}], [{}, {}], lists3, {}, {2: 5})
        assert choices3[0] is None and choices3[1] is not None
        ok("无余程候选的组待安置，其他组照常分配")
        db.close()


# --------------------------------------------------------------------------- #
# 6. 此前待安置组在新增班车后一起重新安置
# --------------------------------------------------------------------------- #
def test_unplaced_rescued_by_new_bus() -> None:
    section("6. 待安置组在新班车登记后被重新找车")
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "rescue")
        mk_checkpoints(api, ("CP_O", "CP_D"))
        sid = open_event(api, "q-open", transfer=5)["event_id"]
        reg_bus(api, sid, "q-b1", "1", 5, [("CP_O", 0), ("CP_D", 10)])
        book(api, sid, "q-g1", "G", 2, "CP_O", "CP_D", 0, 10)
        u = update_est(api, sid, "q-delay", [
            {"bus_no": "1", "stop": "CP_D", "minute": 30}])
        assert u["recovery"]["unplaced"][0]["group_code"] == "G"
        assert api.shl_group(sid, "G")["group"]["lifecycle"] == "unplaced"
        assert api.shl_capacity(sid)["buses"][0]["segments"][0]["occupied"] == 0
        ok("唯一班车晚点超过最迟到达 -> 断链释放座位，组待安置")

        # 登记第二辆更快的车 -> register_bus 触发恢复，旧待安置组一起考虑
        r = reg_bus(api, sid, "q-b2", "2", 5, [("CP_O", 0), ("CP_D", 8)])
        assert r["recovery"]["placed"][0]["group_code"] == "G"
        g = api.shl_group(sid, "G")["group"]
        assert g["lifecycle"] == "active" and g["next_ride"]["bus_no"] == "2"
        assert g["next_ride"]["board_minute"] == 0
        ok("新班车登记触发恢复，原待安置组改订 SB000002 上 B2")

        report(api, sid, "q-o", "2", "CP_O", 0, ["SB000002"])
        report(api, sid, "q-d", "2", "CP_D", 8, [])
        assert api.shl_group(sid, "G")["group"]["lifecycle"] == "arrived"
        db.close()


# --------------------------------------------------------------------------- #
# 7. 12 个未到终点组上限；到达后名额释放
# --------------------------------------------------------------------------- #
def test_active_group_limit() -> None:
    section("7. 最多同时 12 个尚未到终点的组")
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "groups")
        mk_checkpoints(api, ("CP_O", "CP_D"))
        sid = open_event(api, "g-open", transfer=5)["event_id"]
        reg_bus(api, sid, "g-b1", "1", 100, [("CP_O", 0), ("CP_D", 10)])
        nos = []
        for i in range(1, MAX_GROUPS_ACTIVE + 1):
            r = book(api, sid, f"g-bk-{i:02d}", f"G{i:02d}", 1,
                     "CP_O", "CP_D", 0, 100)
            nos.append(r["booking"]["booking_no"])
        assert nos == [f"SB{i:06d}" for i in range(1, 13)]
        expect_error(lambda: book(api, sid, "g-bk-13", "G13", 1,
                                  "CP_O", "CP_D", 0, 100),
                     code="active_group_limit")
        ok("第 13 个未到终点组被拒绝")

        # 全部在 O 站上车、D 站下车到终点 -> 名额释放；但 B1 已全程报站，
        # 已驶过路段不可新订，需新开一班车承接 G13
        report(api, sid, "g-o", "1", "CP_O", 0, nos)
        report(api, sid, "g-d", "1", "CP_D", 10, [])
        groups = api.shl_groups(sid)["groups"]
        assert all(g["lifecycle"] == "arrived" for g in groups)
        expect_error(lambda: book(api, sid, "g-bk-13-oldbus", "G13", 1,
                                  "CP_O", "CP_D", 0, 100),
                     code="no_feasible_itinerary")
        reg_bus(api, sid, "g-b2", "2", 100, [("CP_O", 10), ("CP_D", 20)])
        r13 = book(api, sid, "g-bk-13", "G13", 1, "CP_O", "CP_D", 0, 100)
        assert r13["booking"]["booking_no"] == "SB000013"
        assert r13["booking"]["legs"][0]["bus_no"] == "2"
        assert r13["booking"]["legs"][0]["board"]["minute"] == 10
        ok("各组到终点后释放 12 组名额；已驶过班车不可新订，新班车可承接第 13 组")
        db.close()


# --------------------------------------------------------------------------- #
# 8. 重启续办
# --------------------------------------------------------------------------- #
def test_restart_continues() -> None:
    section("8. 重启后同一库可继续办理")
    with tempfile.TemporaryDirectory() as tmp:
        path = f"{tmp}/restart.db"
        db = Database(path)
        api = Api(db)
        ctx = build_narrative(api, prefix="rs")
        sid = ctx["sid"]
        # 重启前推进到核心叙事关键态：两组已在 B1 的 S 站上车，
        # 延误更新触发恢复（B1 在乘座保留，余程改订 B3）
        report(api, sid, "rs-rep-s", "1", "CP_S", 0, [ctx["g1"], ctx["g2"]])
        update_est(api, sid, "rs-delay", [
            {"bus_no": "1", "stop": "CP_T", "minute": 25}])
        db.close()

        db2 = Database(path)
        api2 = Api(db2)
        groups = {g["code"]: g for g in api2.shl_groups(sid)["groups"]}
        assert groups["G1"]["lifecycle"] == "active"
        assert groups["G1"]["state"] == "onboard"
        assert groups["G1"]["next_ride"]["booking_no"] == "SB000003"
        assert groups["G1"]["next_ride"]["bus_no"] == "3"
        cap = api2.shl_capacity(sid)
        assert seg(cap, "1", 1)["occupied"] == 6  # B1 在乘座位跨重启保留
        assert seg(cap, "3", 1)["occupied"] == 6
        assert len(api2.shl_ops(sid)["ops"]) == 9  # open+4登记+2订位+1报S+1更新
        ok("重启后组状态/在乘占座/恢复订位/办理日志完整保留")

        # 重启后继续报 B1 T 站（原下车站），座位此刻释放
        r = report(api2, sid, "rs-rep-t", "1", "CP_T", 25, [])
        assert len(r["alighted"]) == 2
        cap = api2.shl_capacity(sid)
        assert seg(cap, "1", 1)["occupied"] == 0
        assert seg(cap, "3", 1)["occupied"] == 6  # B3 余程仍在
        ops = api2.shl_ops(sid)["ops"]
        assert ops[-1]["op_type"] == "report" and ops[-1]["seq"] == len(ops) == 10
        ok("重启后报站与座位调整继续按同一办理顺序落库")
        db2.close()


# --------------------------------------------------------------------------- #
# 9. 并发订位容量不变量
# --------------------------------------------------------------------------- #
def test_concurrent_bookings() -> None:
    section("9. 并发订位串行等价与容量不超卖")
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "conc")
        mk_checkpoints(api, ("CP_S", "CP_E"))
        sid = open_event(api, "c-open", transfer=5)["event_id"]
        reg_bus(api, sid, "c-b1", "1", 5, [("CP_S", 0), ("CP_E", 10)])

        outcomes: list[tuple[str, str]] = []
        lock = threading.Lock()

        def worker(i: int) -> None:
            try:
                r = book(api, sid, f"c-rid-{i}", f"T{i:02d}", 1,
                         "CP_S", "CP_E", 0, 100)
                with lock:
                    outcomes.append(("ok", r["booking"]["booking_no"]))
            except SettlementApiError as e:
                with lock:
                    outcomes.append(("err", e.code))

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok_n = sum(1 for s, _ in outcomes if s == "ok")
        err_n = sum(1 for s, c in outcomes if s == "err")
        assert ok_n == 5 and err_n == 5, outcomes
        assert all(c == "no_feasible_itinerary" for s, c in outcomes if s == "err")
        cap = api.shl_capacity(sid)
        assert seg(cap, "1", 1)["occupied"] == 5
        assert seg(cap, "1", 1)["remaining"] == 0
        assert len(api.shl_bookings(sid)["bookings"]) == 5
        ok("10 并发订 5 座：恰好 5 单成功、5 单容量拒绝，无超卖")
        db.close()


# --------------------------------------------------------------------------- #
# 10. 真实 HTTP 层
# --------------------------------------------------------------------------- #
def test_http_layer() -> None:
    section("10. HTTP 路由、状态码与幂等")
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(f"{tmp}/http.db")
        api = Api(db)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.api = api  # type: ignore[attr-defined]
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"

        def call(method, path, payload=None):
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Content-Type": "application/json"} if data else {}
            req = urllib.request.Request(base + path, data=data, headers=headers,
                                         method=method)
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:  # type: ignore[attr-defined]
                return e.code, json.loads(e.read().decode())

        try:
            st, h = call("GET", "/api/health")
            assert st == 200 and h["status"] == "ok"
            for code in ("CP_S", "CP_T", "CP_E"):
                st, r = call("POST", "/api/controls",
                             {"code": code, "name": code, "kind": "checkpoint"})
                assert st == 200, r
            st, err = call("POST", "/api/shuttles", {"transfer_minutes": 5})
            assert st == 400 and err["error"] == "request_id_required", err
            st, ev = call("POST", "/api/shuttles",
                          {"request_id": "h-open", "transfer_minutes": 5,
                           "name": "HTTP 接驳"})
            assert st == 200 and ev["code"] == "SH0001", ev
            sid = ev["event_id"]
            st, bus = call("POST", f"/api/shuttles/{sid}/buses", {
                "request_id": "h-bus1", "bus_no": "1", "seats": 6,
                "stops": [{"control_code": "CP_S", "minute": 0},
                          {"control_code": "CP_T", "minute": 10},
                          {"control_code": "CP_E", "minute": 20}]})
            assert st == 200 and len(bus["bus"]["segments"]) == 2, bus
            st, bk = call("POST", f"/api/shuttles/{sid}/bookings", {
                "request_id": "h-bk1", "group": "H1", "size": 4,
                "origin": "CP_S", "destination": "CP_E",
                "earliest": 0, "latest": 60})
            assert st == 200 and bk["booking"]["booking_no"] == "SB000001", bk
            # 幂等重放
            st, replay = call("POST", f"/api/shuttles/{sid}/bookings", {
                "request_id": "h-bk1", "group": "H1", "size": 4,
                "origin": "CP_S", "destination": "CP_E",
                "earliest": 0, "latest": 60})
            assert st == 200 and replay["booking"]["booking_id"] == \
                   bk["booking"]["booking_id"]
            # 同号改内容 -> 409
            st, conflict = call("POST", f"/api/shuttles/{sid}/bookings", {
                "request_id": "h-bk1", "group": "H1", "size": 5,
                "origin": "CP_S", "destination": "CP_E",
                "earliest": 0, "latest": 60})
            assert st == 409 and conflict["error"] == "request_id_conflict", conflict
            # 无可行行程 -> 409
            st, nf = call("POST", f"/api/shuttles/{sid}/bookings", {
                "request_id": "h-bk2", "group": "H2", "size": 99,
                "origin": "CP_S", "destination": "CP_E",
                "earliest": 0, "latest": 60})
            assert st == 409 and nf["error"] == "no_feasible_itinerary", nf
            # 不依序报站 -> 400
            st, seqbad = call("POST", f"/api/shuttles/{sid}/reports", {
                "request_id": "h-rep-seq", "bus_no": "1", "stop": "CP_E",
                "actual_minute": 20, "boarded": []})
            assert st == 400 and seqbad["error"] == "reports_must_be_sequential", seqbad
            # 正常 S 站报站
            st, rep = call("POST", f"/api/shuttles/{sid}/reports", {
                "request_id": "h-rep-s", "bus_no": "1", "stop": "CP_S",
                "actual_minute": 0, "boarded": ["SB000001"]})
            assert st == 200 and rep["boarded"][0]["group_code"] == "H1", rep
            # S 已报后在 T 站错挂该预订（其腿终点是 E、且已在乘）-> 400 回滚
            st, bad = call("POST", f"/api/shuttles/{sid}/reports", {
                "request_id": "h-rep-bad", "bus_no": "1", "stop": "CP_T",
                "actual_minute": 10, "boarded": ["SB000001"]})
            assert st == 400 and bad["error"] == "boarded_booking_mismatch", bad
            # 合法 T/E 报站收尾
            st, rep_t = call("POST", f"/api/shuttles/{sid}/reports", {
                "request_id": "h-rep-t", "bus_no": "1", "stop": "CP_T",
                "actual_minute": 10, "boarded": []})
            assert st == 200, rep_t
            st, rep_e = call("POST", f"/api/shuttles/{sid}/reports", {
                "request_id": "h-rep-e", "bus_no": "1", "stop": "CP_E",
                "actual_minute": 20, "boarded": []})
            assert st == 200 and rep_e["alighted"][0]["group_code"] == "H1", rep_e
            # 只读接口
            for path, key in [
                ("/api/shuttles", "events"),
                (f"/api/shuttles/{sid}", "event"),
                (f"/api/shuttles/{sid}/buses", "buses"),
                (f"/api/shuttles/{sid}/capacity", "buses"),
                (f"/api/shuttles/{sid}/groups", "groups"),
                (f"/api/shuttles/{sid}/bookings", "bookings"),
                (f"/api/shuttles/{sid}/ops", "ops"),
                (f"/api/shuttles/{sid}/groups/H1", "group"),
                (f"/api/shuttles/{sid}/bookings/SB000001", "booking"),
            ]:
                st, r = call("GET", path)
                assert st == 200 and key in r, (path, st, r)
            st, nf2 = call("GET", "/api/shuttles/999")
            assert st == 404 and nf2["error"] == "shuttle_event_not_found"
            st, nf3 = call("GET", f"/api/shuttles/{sid}/groups/NOBODY")
            assert st == 404 and nf3["error"] == "group_not_found"
            st, unk = call("GET", "/api/unknown-shuttle")
            assert st == 404
            ok("HTTP 全路由、400/404/409 映射、幂等与重放均正确")
        finally:
            httpd.shutdown()
            httpd.server_close()
            db.close()


# --------------------------------------------------------------------------- #
# 11. 最大规模性能
# --------------------------------------------------------------------------- #
def test_max_world_performance() -> None:
    section("11. 最大规模（12 班 × 6 站 × 12 组、候选数百）恢复性能")
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "perf")
        codes = [f"CP{i}" for i in range(1, 7)]
        mk_checkpoints(api, codes)
        sid = open_event(api, "p-open", transfer=1)["event_id"]
        minutes = [0, 10, 20, 30, 40, 50]
        for i in range(1, MAX_BUSES_PER_EVENT + 1):
            reg_bus(api, sid, f"p-bus-{i:02d}", f"B{i}", 1000,
                    list(zip(codes, minutes)))
        for i in range(1, MAX_GROUPS_ACTIVE + 1):
            book(api, sid, f"p-bk-{i:02d}", f"P{i:02d}", 1,
                 "CP1", "CP6", 0, 1000)
        cap = api.shl_capacity(sid)
        assert all(s["occupied"] == 12 for b in cap["buses"]
                   if b["bus_no"] == "B1" for s in b["segments"])
        ok("12 组初次订位完成（同构世界均选最优 B1 直达）")

        t0 = time.time()
        u = update_est(api, sid, "p-delay", [
            {"bus_no": "B1", "stop": "CP6", "minute": 2000}])
        dt = time.time() - t0
        rec = u["recovery"]["summary"]
        assert rec["placed_groups"] == 12 and rec["unplaced_groups"] == 0, rec
        assert dt < 30, f"恢复耗时 {dt:.2f}s 超出预期"
        print(f"    （12 组 × 数百候选恢复耗时 {dt:.3f}s）")
        ok(f"最大规模恢复在 {dt:.2f}s 内完成且 12 组全部重新安置")
        db.close()


if __name__ == "__main__":
    test_creation_and_limits()
    test_initial_selection_and_capacity()
    test_narrative_delay_recovery_retention()
    test_report_validation_and_missed()
    test_optimizer_lex_order()
    test_unplaced_rescued_by_new_bus()
    test_active_group_limit()
    test_restart_continues()
    test_concurrent_bookings()
    test_http_layer()
    test_max_world_performance()
    print(f"\nall shuttle tests passed ({PASS} assertions)")
