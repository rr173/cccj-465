# -*- coding: utf-8 -*-
"""赛后奖金结算规格测试（进程内 Api + 真实 SQLite 临时库）。

运行：python3 -I scripts/settlement_tests.py

覆盖：
  1. 并列名次、平分、余分按 pid 升序 +1、未设奖金名次按 0
  2. 历史榜原样留档（名次/金额/签认依据），改签认后只有再次发布才变权益
  3. 开立固定名单/路线/赛段/奖金；各类输入校验
  4. 批次选手级与奖金池级上限；任一行不合格整批拒绝、不留数据
  5. request_id 幂等：同号原样重放取原结果，改内容 409
  6. 银行回执：分次乱序、到账/拒付、重报同结果、改报相反冲突
  7. 退回：引用到账行、不超行未退额、不超可追收超额、可分次
  8. 当前账户与奖金池可用额的完整闭环（旧榜在途改榜后到账 -> 退回 -> 补发）
  9. 重启后状态可继续办理
 10. 并发提交/回执的串行等价性与不变量
 11. 真实 HTTP 路由与状态码（400/404/409）
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import urllib.request
import urllib.error
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import Database
from app.server import Api, Handler
from app.settlement import Conflict, BadRequest, NotFound, SettlementApiError


# --------------------------------------------------------------------------- #
# 世界搭建（与 demo/spec 相同的 R1 双版本赛道，d1 精确授时，本地秒=真实秒）
# --------------------------------------------------------------------------- #
def build_world(api: Api) -> None:
    for code, name, kind in [
        ("C1", "起点检查点", "checkpoint"),
        ("A", "旧线林间控制点", "alternate"),
        ("B", "新线绕路控制点", "alternate"),
        ("C2", "中转检查点", "checkpoint"),
        ("C3", "终点检查点", "checkpoint"),
    ]:
        api.create_control({"code": code, "name": name, "kind": kind})
    api.create_route({"name": "R1", "version": "old",
                      "sequence": ["C1", "A", "C2", "C3"]})
    api.create_route({"name": "R1", "version": "new",
                      "sequence": ["C1", "B", "C2", "C3"]})
    api.set_diversion({"route_name": "R1", "effect_time": 1000, "grace": 60})
    api.create_device({"device_key": "d1", "name": "精确记录器",
                       "drift_num": 0, "drift_den": 1})
    api.add_calibration({"device_key": "d1", "local_time": 0,
                        "low": 0, "high": 0})
    api.add_calibration({"device_key": "d1", "local_time": 100000,
                         "low": 0, "high": 0})


def add_runner(api: Api, name: str, receipts: list[dict]) -> int:
    pid = api.create_participant({"name": name})["pid"]
    api.submit_receipts({"participant": pid, "receipts": receipts})
    api.adjudicate({"pid": pid, "route_name": "R1"})
    return pid


def cp_receipt(pid_prefix: str, code: str, lt: int, visit: int) -> dict:
    return {"device_key": "d1", "local_time": lt, "control_code": code,
            "visit_no": visit, "source_key": f"{pid_prefix}-{code}"}


def fresh_api(tmp: str, tag: str) -> tuple[Api, Database]:
    db = Database(f"{tmp}/{tag}.db")
    return Api(db), db


def board_by_name(board: dict) -> dict:
    return {r["name"]: r for r in board["rankings"]}


def accounts_by_name(acc: dict) -> dict:
    return {a["name"]: a for a in acc["accounts"]}


# --------------------------------------------------------------------------- #
# 1. 并列 / 平分 / 余分
# --------------------------------------------------------------------------- #
def test_tie_split_and_remainder() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "tie")
        build_world(api)
        # 两人完全同成绩（C1=100,C3=900 -> 总秒 800），并列第 1 占名次 1、2；
        # 名次奖金 [100,101]（分），组内共 201 分：各 100，余 1 按 pid 升序 +1。
        p_lo = add_runner(api, "并列-甲", [
            cp_receipt("t-lo", "C1", 100, 1), cp_receipt("t-lo", "A", 400, 2),
            cp_receipt("t-lo", "C2", 800, 3), cp_receipt("t-lo", "C3", 900, 4)])
        p_hi = add_runner(api, "并列-乙", [
            cp_receipt("t-hi", "C1", 100, 1), cp_receipt("t-hi", "A", 400, 2),
            cp_receipt("t-hi", "C2", 800, 3), cp_receipt("t-hi", "C3", 900, 4)])
        assert p_lo < p_hi  # 开立顺序即 pid 升序
        stl = api.stl_create({"request_id": "c1", "route_name": "R1",
                              "segments": [1, 2],
                              "rank_prizes": [100, 101],
                              "participants": ["并列-甲", "并列-乙"]})
        sid = stl["settlement_id"]
        board = api.stl_publish(sid, {"request_id": "p1"})
        by = board_by_name(board)
        assert board["pool_total"] == 201
        assert by["并列-甲"]["rank"] == 1
        assert by["并列-甲"]["rank_end"] == 2
        assert by["并列-甲"]["occupied_ranks"] == [1, 2]
        assert by["并列-甲"]["group_size"] == 2
        assert by["并列-甲"]["rank_prize_total"] == 201
        assert by["并列-甲"]["base_amount"] == 100
        assert by["并列-甲"]["remainder"] == 1
        assert by["并列-甲"]["remainder_bonus"] == 1
        assert by["并列-甲"]["amount"] == 101  # pid 较小者拿余分
        assert by["并列-乙"]["amount"] == 100
        assert by["并列-乙"]["remainder_bonus"] == 0
        # 签认依据快照完整
        assert {b["seg_index"] for b in by["并列-甲"]["basis"]} == {1, 2}
        assert all(b["status"] == "confirmed" for b in by["并列-甲"]["basis"])
        assert by["并列-甲"]["basis"][0]["duration"] == 700  # C2-C1
        assert by["并列-甲"]["basis"][1]["duration"] == 100  # C3-C2
        assert board["allocated_total"] == 201
        db.close()
        print("test_tie_split_and_remainder ok")


def test_unprize_ranks_zero_and_exclusion() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "zero")
        build_world(api)
        # 三人：快慢不同；奖金只设第 1 名 500，第 2/3 名未设按 0
        # （R1 旧线含替代点 A，需打卡 A 该赛段才会被确认为 old）
        add_runner(api, "快", [cp_receipt("z-f", "C1", 100, 1),
                               cp_receipt("z-f", "A", 300, 2),
                               cp_receipt("z-f", "C2", 500, 3),
                               cp_receipt("z-f", "C3", 600, 4)])  # 总 500
        add_runner(api, "中", [cp_receipt("z-m", "C1", 100, 1),
                               cp_receipt("z-m", "A", 500, 2),
                               cp_receipt("z-m", "C2", 800, 3),
                               cp_receipt("z-m", "C3", 900, 4)])  # 总 800
        # 未裁定/无签认的选手 -> 不入榜
        api.create_participant({"name": "无签认"})
        stl = api.stl_create({"request_id": "c", "route_name": "R1",
                              "segments": [1, 2], "rank_prizes": [500],
                              "participants": ["快", "中", "无签认"]})
        sid = stl["settlement_id"]
        board = api.stl_publish(sid, {"request_id": "p"})
        by = board_by_name(board)
        assert by["快"]["rank"] == 1 and by["快"]["amount"] == 500
        assert by["中"]["rank"] == 2 and by["中"]["amount"] == 0
        assert board["excluded_count"] == 1
        assert board["excluded"][0]["name"] == "无签认"
        assert board["excluded"][0]["reason"] == \
            "designated_segments_not_all_confirmed"
        acc = accounts_by_name(api.stl_accounts(sid))
        assert acc["无签认"]["entitlement"] == 0
        assert acc["无签认"]["on_board_current"] is False
        db.close()
        print("test_unprize_ranks_zero_and_exclusion ok")


# --------------------------------------------------------------------------- #
# 2. 历史榜不可变 + 改签认后需再次发布
# --------------------------------------------------------------------------- #
def test_history_immutable_and_republish() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "hist")
        build_world(api)
        pid = add_runner(api, "选手X", [
            cp_receipt("h-x", "C1", 100, 1), cp_receipt("h-x", "A", 500, 2),
            cp_receipt("h-x", "C2", 800, 3), cp_receipt("h-x", "C3", 900, 4)])
        stl = api.stl_create({"request_id": "c", "route_name": "R1",
                              "segments": [1, 2], "rank_prizes": [1000],
                              "participants": ["选手X"]})
        sid = stl["settlement_id"]
        b1 = api.stl_publish(sid, {"request_id": "p1"})
        bid1 = b1["board_id"]
        assert b1["rankings"][0]["amount"] == 1000
        assert b1["rankings"][0]["basis"][1]["duration"] == 100

        # 设备责任人替换 C3 证据为 1050（新成绩 seg2=250）；首次重裁按
        # 现有规则中止 changed 并保留旧签认，第二次重裁才确认新结论。
        api.submit_receipts({"participant": pid, "receipts": [
            {"device_key": "d1", "local_time": 1050, "control_code": "C3",
             "visit_no": 4, "source_key": "h-x-c3-v2",
             "replaces": "h-x-C3"}]})
        api.adjudicate({"pid": pid, "route_name": "R1"})
        certs_suspended = api.certifications(pid, "R1")["certifications"]
        seg2_first = [c for c in certs_suspended if c["seg_index"] == 2][0]
        assert seg2_first["status"] == "suspended"
        assert seg2_first["duration"] == 100  # 保留旧版
        # 签认已变但未再次发布：当前榜仍是 v1 权益
        assert api.stl_get(sid)["current_board"]["id"] == bid1
        # 第二次裁定确认新成绩
        api.adjudicate({"pid": pid, "route_name": "R1"})
        certs = api.certifications(pid, "R1")["certifications"]
        seg2 = [c for c in certs if c["seg_index"] == 2][0]
        assert seg2["status"] == "confirmed" and seg2["duration"] == 250

        b2 = api.stl_publish(sid, {"request_id": "p2"})
        assert b2["version_no"] == 2 and b2["status"] == "active"
        assert b2["rankings"][0]["total_seconds"] == 950
        assert b2["rankings"][0]["basis"][1]["duration"] == 250
        # 旧版原样查回：金额与签认依据仍是发布时的 100 / 100
        old = api.stl_board(sid, bid1)
        assert old["status"] == "superseded"
        assert old["rankings"][0]["amount"] == 1000
        assert old["rankings"][0]["total_seconds"] == 800
        assert old["rankings"][0]["basis"][1]["duration"] == 100
        versions = api.stl_boards(sid)["boards"]
        assert [v["version_no"] for v in versions] == [1, 2]
        assert [v["status"] for v in versions] == ["superseded", "active"]
        db.close()
        print("test_history_immutable_and_republish ok")


# --------------------------------------------------------------------------- #
# 3. 开立校验
# --------------------------------------------------------------------------- #
def test_creation_validation() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "val")
        build_world(api)
        api.create_participant({"name": "p"})
        base = {"route_name": "R1", "segments": [1, 2],
                "rank_prizes": [10], "participants": ["p"]}

        def expect_bad(body, code=None):
            try:
                api.stl_create(dict(body, request_id="r-" + json.dumps(body)[:8]))
            except SettlementApiError as e:
                if code:
                    assert e.code == code, (e.code, code)
                return
            raise AssertionError(f"应当拒绝: {body}")

        expect_bad({**base, "route_name": "NOPE"}, "route_not_found")
        expect_bad({**base, "segments": [3]}, "segment_out_of_range")
        expect_bad({**base, "segments": []}, "missing_segments")
        expect_bad({**base, "rank_prizes": [-1]}, "invalid_amount")
        expect_bad({**base, "rank_prizes": [1.5]}, "invalid_amount")
        expect_bad({**base, "rank_prizes": {"0": 5}}, "invalid_rank_prizes")
        expect_bad({**base, "participants": []}, "missing_participants")
        expect_bad({**base, "participants": ["幽灵"]}, "participant_not_found")
        # 缺 request_id
        try:
            api.settlement_write("scope", {}, lambda b: None)
            raise AssertionError
        except BadRequest as e:
            assert e.code == "request_id_required"
        db.close()
        print("test_creation_validation ok")


# --------------------------------------------------------------------------- #
# 4-8. 完整闭环：旧榜在途改榜后到账 + 退回 + 新赢家补发
# --------------------------------------------------------------------------- #
def build_narrative(api: Api) -> dict:
    """构造任务要求的演示数据并发布 v1，返回 pid/board/batch 等句柄。"""
    build_world(api)
    pids = {}
    # v1 成绩（d1 精确；总秒 = C3-C1）：
    #  jia 800（第1）；yi/bing 同为 950（并列 2-3）；ding 960（第4，无奖金）
    pids["jia"] = add_runner(api, "甲-旧冠军", [
        cp_receipt("n-j", "C1", 100, 1), cp_receipt("n-j", "A", 500, 2),
        cp_receipt("n-j", "C2", 800, 3), cp_receipt("n-j", "C3", 900, 4)])
    pids["yi"] = add_runner(api, "乙-并列", [
        cp_receipt("n-y", "C1", 100, 1), cp_receipt("n-y", "A", 500, 2),
        cp_receipt("n-y", "C2", 900, 3), cp_receipt("n-y", "C3", 1050, 4)])
    pids["bing"] = add_runner(api, "丙-并列", [
        cp_receipt("n-b", "C1", 100, 1), cp_receipt("n-b", "A", 500, 2),
        cp_receipt("n-b", "C2", 900, 3), cp_receipt("n-b", "C3", 1050, 4)])
    pids["ding"] = add_runner(api, "丁-末位", [
        cp_receipt("n-d", "C1", 100, 1), cp_receipt("n-d", "A", 500, 2),
        cp_receipt("n-d", "C2", 990, 3), cp_receipt("n-d", "C3", 1060, 4)])

    stl = api.stl_create({
        "request_id": "n-create", "name": "闭环演示结算",
        "route_name": "R1", "segments": [1, 2],
        "rank_prizes": [10000, 6000, 3000],   # 池 19000 分
        "participants": ["甲-旧冠军", "乙-并列", "丙-并列", "丁-末位"]})
    sid = stl["settlement_id"]
    b1 = api.stl_publish(sid, {"request_id": "n-pub1"})
    assert b1["board_id"] == 1
    return {"sid": sid, "pids": pids, "b1": b1}


def test_full_narrative_with_restart() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = f"{tmp}/narr.db"
        db = Database(db_path)
        api = Api(db)
        ctx = build_narrative(api)
        sid, pids = ctx["sid"], ctx["pids"]

        # v1 金额核对
        b1 = api.stl_board(sid, 1)
        by1 = board_by_name(b1)
        assert by1["甲-旧冠军"]["amount"] == 10000
        assert by1["乙-并列"]["amount"] == 4500
        assert by1["丙-并列"]["amount"] == 4500
        assert by1["丁-末位"]["amount"] == 0

        # 财务按 v1 提交全额批次（三行，合计=池 19000）
        batch_body = {"request_id": "n-batch1", "board_id": 1, "lines": [
            {"participant": pids["jia"], "amount": 10000},
            {"participant": pids["yi"], "amount": 4500},
            {"participant": pids["bing"], "amount": 4500}]}
        batch1 = api.stl_submit_batch(sid, batch_body)
        assert batch1["batch_no"] == "B0001"
        lines = batch1["lines"]
        assert [l["line_no"] for l in lines] == ["PL000001", "PL000002", "PL000003"]
        l_jia, l_yi, l_bing = lines

        # 同号原样重放 -> 同一批次与行号
        replay = api.stl_submit_batch(sid, dict(batch_body))
        assert replay["batch_id"] == batch1["batch_id"]
        assert [l["line_no"] for l in replay["lines"]] == \
               [l["line_no"] for l in lines]
        # 同号改内容 -> 冲突
        changed = dict(batch_body, lines=[dict(batch_body["lines"][0], amount=9999)])
        try:
            api.stl_submit_batch(sid, changed)
            raise AssertionError("同 request_id 改内容必须冲突")
        except Conflict as e:
            assert e.code == "request_id_conflict"

        # 乙的行在改榜前到账；重报同结果允许；改报相反冲突
        r = api.stl_report_receipt({"request_id": "n-rcpt-yi",
                                    "line_no": "PL000002", "result": "paid"})
        assert r["status"] == "paid" and r["action"] == "transitioned"
        r2 = api.stl_report_receipt({"request_id": "n-rcpt-yi-dup",
                                     "line_no": "PL000002", "result": "paid"})
        assert r2["action"] == "replayed_same_result" and r2["duplicate"] == 1
        try:
            api.stl_report_receipt({"request_id": "n-rcpt-yi-flip",
                                    "line_no": "PL000002", "result": "rejected"})
            raise AssertionError("终态行不能改报相反结果")
        except Conflict as e:
            assert e.code == "receipt_result_conflict"
        try:
            api.stl_report_receipt({"request_id": "n-rcpt-missing",
                                    "line_no": "PL999999", "result": "paid"})
            raise AssertionError("未知行应 404")
        except NotFound:
            pass

        # 改榜：替换甲的 C3 为 1050，两次裁定使新成绩 950 确认
        api.submit_receipts({"participant": pids["jia"], "receipts": [
            {"device_key": "d1", "local_time": 1050, "control_code": "C3",
             "visit_no": 4, "source_key": "n-j-C3-v2",
             "replaces": "n-j-C3"}]})
        api.adjudicate({"pid": pids["jia"], "route_name": "R1"})
        api.adjudicate({"pid": pids["jia"], "route_name": "R1"})
        b2 = api.stl_publish(sid, {"request_id": "n-pub2"})
        assert b2["board_id"] == 2 and b2["version_no"] == 2
        by2 = board_by_name(b2)
        # 三人同 950 并列占 1-3，组奖金 19000，除 3 余 1，pid 最小的甲 +1
        assert by2["甲-旧冠军"]["total_seconds"] == 950
        assert by2["甲-旧冠军"]["rank"] == 1
        assert by2["甲-旧冠军"]["amount"] == 6334
        assert by2["甲-旧冠军"]["remainder_bonus"] == 1
        assert by2["乙-并列"]["amount"] == 6333
        assert by2["丙-并列"]["amount"] == 6333
        assert by2["丁-末位"]["rank"] == 4 and by2["丁-末位"]["amount"] == 0
        # 旧榜原样
        old = api.stl_board(sid, 1)
        assert board_by_name(old)["甲-旧冠军"]["amount"] == 10000

        # 旧榜在途行在改榜后才收回执：甲 PL1 到账；丙 PL3 拒付释放
        rj = api.stl_report_receipt({"request_id": "n-rcpt-jia-after",
                                     "line_no": "PL000001", "result": "paid"})
        assert rj["action"] == "transitioned" and rj["status"] == "paid"
        rb = api.stl_report_receipt({"request_id": "n-rcpt-bing-rej",
                                     "line_no": "PL000003", "result": "rejected"})
        assert rb["status"] == "rejected"

        acc = accounts_by_name(api.stl_accounts(sid))
        jia_a, yi_a, bing_a = acc["甲-旧冠军"], acc["乙-并列"], acc["丙-并列"]
        assert (jia_a["entitlement"], jia_a["net_paid"],
                jia_a["recoverable_excess"], jia_a["still_payable"]) == \
               (6334, 10000, 3666, 0)
        assert (yi_a["entitlement"], yi_a["net_paid"], yi_a["still_payable"]) == \
               (6333, 4500, 1833)
        assert (bing_a["entitlement"], bing_a["net_paid"],
                bing_a["in_flight"], bing_a["still_payable"]) == (6333, 0, 0, 6333)
        pool = api.stl_accounts(sid)["pool"]
        assert pool["total"] == 19000 and pool["net_paid"] == 14500
        assert pool["in_flight"] == 0 and pool["available"] == 4500

        # 退回校验：超额 / 非到账行 均拒绝
        for body, code in [
            ({"request_id": "n-rf-bad1", "line_no": "PL000001", "amount": 4000},
             "refund_exceeds_recoverable_excess"),
            ({"request_id": "n-rf-bad2", "line_no": "PL000002", "amount": 1},
             "refund_exceeds_recoverable_excess"),
            ({"request_id": "n-rf-bad3", "line_no": "PL000003", "amount": 1},
             "refund_requires_paid_line"),
            ({"request_id": "n-rf-bad4", "line_no": "PL000001", "amount": 0},
             "invalid_amount"),
        ]:
            try:
                api.stl_register_refund(body)
                raise AssertionError(f"退回应被拒绝: {body}")
            except BadRequest as e:
                assert e.code == code, (e.code, code)

        # 登记甲的超额退回 3666（引用原到账行 PL1）
        rf = api.stl_register_refund({"request_id": "n-rf1",
                                     "line_no": "PL000001", "amount": 3666,
                                     "reason": "改榜后甲多付，退回差额"})
        assert rf["refund_no"] == "RF000001"
        # 退满后该收款无可追收超额，再退 1 分也被拒（同时受行剩余约束之外的
        # 超额约束）
        try:
            api.stl_register_refund({"request_id": "n-rf-extra",
                                     "line_no": "PL000001", "amount": 1})
            raise AssertionError("退满超额后不应再退")
        except BadRequest as e:
            assert e.code == "refund_exceeds_recoverable_excess"

        acc = accounts_by_name(api.stl_accounts(sid))
        assert acc["甲-旧冠军"]["net_paid"] == 6334
        assert acc["甲-旧冠军"]["recoverable_excess"] == 0
        pool = api.stl_accounts(sid)["pool"]
        assert pool["net_paid"] == 10834 and pool["available"] == 8166

        # 旧榜已失效：不能再按 v1 出新批次
        try:
            api.stl_submit_batch(sid, {"request_id": "n-batch-stale",
                                       "board_id": 1,
                                       "lines": [{"participant": pids["yi"],
                                                  "amount": 1}]})
            raise AssertionError("旧榜版提交必须被拒")
        except Conflict as e:
            assert e.code == "board_not_active"

        # 选手级超额：甲当前净额已等于应得，1 分也不行；整批拒绝且不留行
        before_batches = len(api.stl_batches(sid)["batches"])
        try:
            api.stl_submit_batch(sid, {"request_id": "n-batch-over",
                                       "board_id": 2,
                                       "lines": [{"participant": pids["jia"],
                                                  "amount": 1}]})
            raise AssertionError("超额批次必须整批拒绝")
        except BadRequest as e:
            assert e.code == "batch_rejected"
            assert e.details["violations"][0]["type"] == \
                   "participant_over_entitlement"
        assert len(api.stl_batches(sid)["batches"]) == before_batches == 1

        # 退回入账后，按 v2 给乙、丙补发（合计恰为池可用 8166）
        b2batch = api.stl_submit_batch(sid, {"request_id": "n-batch2",
                                             "board_id": 2, "lines": [
                {"participant": pids["yi"], "amount": 1833},
                {"participant": pids["bing"], "amount": 6333}]})
        assert b2batch["batch_no"] == "B0002"
        assert [l["line_no"] for l in b2batch["lines"]] == \
               ["PL000004", "PL000005"]

        # ---- 重启：关闭后用同一库文件重开，在途批次仍可办理 ----
        db.close()
        db2 = Database(db_path)
        api2 = Api(db2)
        acc2 = accounts_by_name(api2.stl_accounts(sid))
        assert acc2["乙-并列"]["in_flight"] == 1833
        assert acc2["丙-并列"]["in_flight"] == 6333
        # 乱序回执：先丙(PL5) 后乙(PL4)
        assert api2.stl_report_receipt({"request_id": "n-rcpt-bing2",
                                        "line_no": "PL000005",
                                        "result": "paid"})["status"] == "paid"
        assert api2.stl_report_receipt({"request_id": "n-rcpt-yi2",
                                        "line_no": "PL000004",
                                        "result": "paid"})["status"] == "paid"

        final = api2.stl_accounts(sid)
        fa = accounts_by_name(final)
        assert fa["甲-旧冠军"]["net_paid"] == 6334 == fa["甲-旧冠军"]["entitlement"]
        assert fa["乙-并列"]["net_paid"] == 6333 == fa["乙-并列"]["entitlement"]
        assert fa["丙-并列"]["net_paid"] == 6333 == fa["丙-并列"]["entitlement"]
        assert fa["丁-末位"]["net_paid"] == 0
        assert all(a["still_payable"] == 0 and a["recoverable_excess"] == 0
                   for a in final["accounts"])
        assert final["pool"]["net_paid"] == 19000
        assert final["pool"]["available"] == 0
        # 原记录可查：行回执历史、退回记录、批次列表
        pl1 = api2.stl_line("PL000001")
        results = [(r["result"], r["duplicate"]) for r in pl1["receipts"]]
        assert ("paid", 0) in results
        assert pl1["refunded_amount"] == 3666
        refunds = api2.stl_refunds(sid)["refunds"]
        assert [r["refund_no"] for r in refunds] == ["RF000001"]
        assert len(api2.stl_batches(sid)["batches"]) == 2
        db2.close()
        print("test_full_narrative_with_restart ok")


# --------------------------------------------------------------------------- #
# 8b. 旧收款人跌出当前榜：应得归零，已付款可全额追收，历史记录仍可查
# --------------------------------------------------------------------------- #
def test_old_payee_dropped_from_current_board() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "drop")
        build_world(api)
        pid_a = add_runner(api, "旧冠军A", [
            cp_receipt("d-a", "C1", 100, 1), cp_receipt("d-a", "A", 500, 2),
            cp_receipt("d-a", "C2", 800, 3), cp_receipt("d-a", "C3", 900, 4)])
        api.create_participant({"name": "从未签认B"})
        stl = api.stl_create({"request_id": "d-c", "route_name": "R1",
                              "segments": [1, 2], "rank_prizes": [1000],
                              "participants": ["旧冠军A", "从未签认B"]})
        sid = stl["settlement_id"]
        b1 = api.stl_publish(sid, {"request_id": "d-p1"})
        assert board_by_name(b1)["旧冠军A"]["amount"] == 1000
        batch = api.stl_submit_batch(sid, {"request_id": "d-b1",
                                           "board_id": b1["board_id"],
                                           "lines": [{"participant": pid_a,
                                                      "amount": 1000}]})
        line_no = batch["lines"][0]["line_no"]
        api.stl_report_receipt({"request_id": "d-rcpt", "line_no": line_no,
                                "result": "paid"})

        # 证据变化且只裁定一次 -> 赛段 suspended 保留旧版；发布 v2 时 A 不入榜
        api.submit_receipts({"participant": pid_a, "receipts": [
            {"device_key": "d1", "local_time": 1050, "control_code": "C3",
             "visit_no": 4, "source_key": "d-a-C3-v2",
             "replaces": "d-a-C3"}]})
        api.adjudicate({"pid": pid_a, "route_name": "R1"})
        b2 = api.stl_publish(sid, {"request_id": "d-p2"})
        assert b2["ranked_count"] == 0
        assert {e["name"] for e in b2["excluded"]} == {"旧冠军A", "从未签认B"}

        acc = accounts_by_name(api.stl_accounts(sid))
        a = acc["旧冠军A"]
        assert a["entitlement"] == 0          # 未进当前榜，应得为零
        assert a["net_paid"] == 1000
        assert a["recoverable_excess"] == 1000  # 实付超额可全额追收
        assert acc["从未签认B"]["entitlement"] == 0
        pool = api.stl_accounts(sid)["pool"]
        assert pool["net_paid"] == 1000 and pool["available"] == 0

        # 全额退回（引用原到账行）合法
        rf = api.stl_register_refund({"request_id": "d-rf",
                                     "line_no": line_no, "amount": 1000,
                                     "reason": "成绩改判，冠军资格取消"})
        assert rf["amount"] == 1000
        acc = accounts_by_name(api.stl_accounts(sid))
        assert acc["旧冠军A"]["net_paid"] == 0
        assert acc["旧冠军A"]["recoverable_excess"] == 0
        assert api.stl_accounts(sid)["pool"]["available"] == 1000

        # 应得为 0 不能再出任何新批次
        try:
            api.stl_submit_batch(sid, {"request_id": "d-b2", "board_id": b2["board_id"],
                                       "lines": [{"participant": pid_a, "amount": 1}]})
            raise AssertionError("应得为 0 的旧收款人不应获得新付款")
        except BadRequest as e:
            assert e.code == "batch_rejected"
        # 批次/行/退回/旧榜全部仍可查
        assert len(api.stl_batches(sid)["batches"]) == 1
        assert api.stl_line(line_no)["refunded_amount"] == 1000
        assert len(api.stl_refunds(sid)["refunds"]) == 1
        assert api.stl_board(sid, b1["board_id"])["rankings"][0]["amount"] == 1000
        db.close()
        print("test_old_payee_dropped_from_current_board ok")


# --------------------------------------------------------------------------- #
# 9. 并发串行化
# --------------------------------------------------------------------------- #
def test_concurrency_serialization() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        api, db = fresh_api(tmp, "conc")
        build_world(api)
        pids = []
        prizes = [100] * 20
        for i in range(20):
            c2 = 200 + 35 * i          # 200..865 (< T)
            c3 = c2 + 50 + 5 * i        # 250..1010 (<= T+G)
            pid = add_runner(api, f"并发选手{i:02d}", [
                cp_receipt(f"c{i}-1", "C1", 100, 1),
                cp_receipt(f"c{i}-a", "A", 150 + 10 * i, 2),
                cp_receipt(f"c{i}-2", "C2", c2, 3),
                cp_receipt(f"c{i}-3", "C3", c3, 4)])
            pids.append(pid)
        stl = api.stl_create({"request_id": "cc", "route_name": "R1",
                              "segments": [1, 2], "rank_prizes": prizes,
                              "participants": [f"并发选手{i:02d}" for i in range(20)]})
        sid = stl["settlement_id"]
        b = api.stl_publish(sid, {"request_id": "cp"})
        assert b["allocated_total"] == 2000

        # 阶段 A：10 个线程同时为 pid0 提交 100 分批次（其应得恰 100），
        # 串行校验下恰好 1 个成功。
        outcomes = []
        barrier = threading.Barrier(10)

        def race_submit(t: int) -> None:
            barrier.wait()
            try:
                api.stl_submit_batch(sid, {"request_id": f"race-{t}",
                                           "board_id": b["board_id"],
                                           "lines": [{"participant": pids[0],
                                                      "amount": 100}]})
                outcomes.append("ok")
            except BadRequest as e:
                outcomes.append(e.code)

        threads = [threading.Thread(target=race_submit, args=(t,)) for t in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert outcomes.count("ok") == 1, outcomes
        assert outcomes.count("batch_rejected") == 9

        # 阶段 B：再为 pid1..pid19 各出 100 分行（池与个人上限恰好），
        # 连同 pid0 的行共 20 行在途；20 线程并发报到账，另加并发重报。
        body = {"request_id": "conc-big", "board_id": b["board_id"],
                "lines": [{"participant": pids[i], "amount": 100}
                          for i in range(1, 20)]}
        batch = api.stl_submit_batch(sid, body)
        line_nos = [l["line_no"] for l in
                    api.stl_batches(sid)["batches"][-1]["lines"]]
        # pid0 的竞争行属于更早批次；收集全部 20 条 pending 行
        all_lines = []
        for bt in api.stl_batches(sid)["batches"]:
            all_lines.extend(bt["lines"])
        pending = [l["line_no"] for l in all_lines if l["status"] == "pending"]
        assert len(pending) == 20, len(pending)

        errors: list[str] = []
        barrier2 = threading.Barrier(20)

        def report(no: str, t: int) -> None:
            barrier2.wait()
            try:
                api.stl_report_receipt({"request_id": f"conc-rcpt-{t}",
                                        "line_no": no, "result": "paid"})
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{no}:{type(exc).__name__}:{exc}")

        ts = [threading.Thread(target=report, args=(no, i))
              for i, no in enumerate(pending)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        assert not errors, errors
        final = api.stl_accounts(sid)
        assert final["pool"]["in_flight"] == 0
        assert final["pool"]["net_paid"] == 2000
        assert final["pool"]["available"] == 0
        db.close()
        print("test_concurrency_serialization ok")


# --------------------------------------------------------------------------- #
# 10. 真实 HTTP 路由 / 状态码
# --------------------------------------------------------------------------- #
def test_http_layer() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(f"{tmp}/http.db")
        api = Api(db)
        build_world(api)
        pid = add_runner(api, "HTTP选手", [
            cp_receipt("h-http", "C1", 100, 1), cp_receipt("h-http", "A", 400, 2),
            cp_receipt("h-http", "C2", 800, 3), cp_receipt("h-http", "C3", 900, 4)])
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.api = api  # type: ignore[attr-defined]
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"

        def call(method: str, path: str, payload: dict | None = None):
            data = None
            headers = {}
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, headers=headers,
                                         method=method)
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:  # type: ignore[attr-defined]
                return e.code, json.loads(e.read().decode())

        try:
            st, health = call("GET", "/api/health")
            assert st == 200 and health["status"] == "ok"
            st, lst = call("GET", "/api/settlements")
            assert st == 200 and lst["settlements"] == []

            st, stl = call("POST", "/api/settlements", {
                "request_id": "http-c1", "route_name": "R1", "segments": [1, 2],
                "rank_prizes": [700], "participants": ["HTTP选手"]})
            assert st == 200 and stl["pool_total"] == 700
            sid = stl["settlement_id"]

            # 缺 request_id -> 400
            st, err = call("POST", f"/api/settlements/{sid}/boards", {})
            assert st == 400 and err["error"] == "request_id_required", err

            st, board = call("POST", f"/api/settlements/{sid}/boards",
                             {"request_id": "http-p1"})
            assert st == 200 and board["rankings"][0]["amount"] == 700
            bid = board["board_id"]

            st, batch = call("POST", f"/api/settlements/{sid}/batches", {
                "request_id": "http-b1", "board_id": bid,
                "lines": [{"participant": pid, "amount": 700}]})
            assert st == 200 and batch["lines"][0]["line_no"] == "PL000001"
            line_no = batch["lines"][0]["line_no"]

            # 幂等重放（HTTP 层）
            st, replay = call("POST", f"/api/settlements/{sid}/batches", {
                "request_id": "http-b1", "board_id": bid,
                "lines": [{"participant": pid, "amount": 700}]})
            assert st == 200 and replay["batch_id"] == batch["batch_id"]
            # 同号改内容 -> 409
            st, conflict = call("POST", f"/api/settlements/{sid}/batches", {
                "request_id": "http-b1", "board_id": bid,
                "lines": [{"participant": pid, "amount": 699}]})
            assert st == 409 and conflict["error"] == "request_id_conflict", conflict
            # 超额批次 -> 400 batch_rejected
            st, bad = call("POST", f"/api/settlements/{sid}/batches", {
                "request_id": "http-b2", "board_id": bid,
                "lines": [{"participant": pid, "amount": 1}]})
            assert st == 400 and bad["error"] == "batch_rejected", bad
            # 回执到账
            st, rcpt = call("POST", "/api/bank-receipts",
                            {"request_id": "http-r1", "line_no": line_no,
                             "result": "paid", "bank_ref": "BANK-1"})
            assert st == 200 and rcpt["status"] == "paid"
            # 改报相反 -> 409
            st, flip = call("POST", "/api/bank-receipts",
                            {"request_id": "http-r2", "line_no": line_no,
                             "result": "rejected"})
            assert st == 409 and flip["error"] == "receipt_result_conflict", flip
            # 退回 700（恰为超额：净额 700 - 应得 700 = 0 -> 应拒）
            st, rfbad = call("POST", "/api/refunds",
                             {"request_id": "http-rf-bad", "line_no": line_no,
                              "amount": 1})
            assert st == 400 and rfbad["error"] == \
                "refund_exceeds_recoverable_excess", rfbad
            # 查询接口
            st, acc = call("GET", f"/api/settlements/{sid}/accounts")
            assert st == 200 and acc["pool"]["net_paid"] == 700
            st, hist = call("GET", f"/api/settlements/{sid}/boards/{bid}")
            assert st == 200 and hist["rankings"][0]["basis"]
            st, line = call("GET", f"/api/payment-lines/{line_no}")
            assert st == 200 and line["status"] == "paid"
            st, nf = call("GET", "/api/payment-lines/NOPE")
            assert st == 404 and nf["error"] == "line_not_found", nf
            st, unknown = call("POST", "/api/unknown", {})
            assert st == 404
        finally:
            httpd.shutdown()
            httpd.server_close()
            db.close()
        print("test_http_layer ok")


if __name__ == "__main__":
    test_tie_split_and_remainder()
    test_unprize_ranks_zero_and_exclusion()
    test_history_immutable_and_republish()
    test_creation_validation()
    test_full_narrative_with_restart()
    test_old_payee_dropped_from_current_board()
    test_concurrency_serialization()
    test_http_layer()
    print("\nall settlement tests passed")
