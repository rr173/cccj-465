# -*- coding: utf-8 -*-
"""成绩播报专项测试（进程内 Api + 临时 SQLite，零第三方依赖）。

运行：python3 -I scripts/broadcast_tests.py
覆盖：
- 同意编号在连续同意期间稳定、撤回再同意换号；
- 公开行字段边界（无 pid/原始姓名/回执）；
- 同页重复领取、已确认页重报、void 页拒绝确认；
- 撤回发生在领页/确认之间时的 stale claim 纠正链；
- 分页期间改名/改签认造成的旧键变动合并不遗漏；
- 签认 suspended 保留旧秒数但不上屏，且未领取屏幕不收删除；
- 同库重启后原凭据与页进度继续。
HTTP 端到端（含 curl/重启/两屏叙事）见 scripts/broadcast_http_replay.sh。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.db import Database  # noqa: E402
from app.server import Api  # noqa: E402
from app.broadcast import PageVoidError, ScreenCredentialError  # noqa: E402

PASS = 0


def check(condition: bool, message: str) -> None:
    global PASS
    if not condition:
        raise AssertionError(message)
    PASS += 1
    print(f"  ok: {message}")


def make_simple_route(api: Api, route_name: str, codes: list[str],
                      times: list[int]) -> int:
    """创建只有检查点的路线、精确设备和一名已确认选手；返回 pid。"""
    for code in codes:
        api.create_control({"code": code, "name": f"控制点-{code}",
                             "kind": "checkpoint"})
    api.create_route({"name": route_name, "version": "old",
                      "sequence": codes})
    api.set_diversion({"route_name": route_name,
                       "effect_time": 1000, "grace": 60})
    api.create_device({"device_key": "timer", "name": "精确设备",
                       "drift_num": 0, "drift_den": 1})
    api.add_calibration({"device_key": "timer", "local_time": 0,
                         "low": 0, "high": 0})
    api.add_calibration({"device_key": "timer", "local_time": 100000,
                         "low": 0, "high": 0})
    pid = api.create_participant({"name": "选手-原值"})["pid"]
    receipts = []
    for i, (code, local_time) in enumerate(zip(codes, times), start=1):
        receipts.append({
            "device_key": "timer", "local_time": local_time,
            "control_code": code, "visit_no": i,
            "source_key": f"{route_name}-{pid}-{code}",
        })
    api.submit_receipts({"participant": pid, "receipts": receipts})
    verdict = api.adjudicate({"pid": pid, "route_name": route_name})
    confirmed = [(s["seg_index"], s["duration"])
                 for s in verdict["segments"]
                 if s.get("status") == "confirmed"]
    check(len(confirmed) == len(codes) - 1,
          f"基础路线 {route_name} 产生 {len(confirmed)} 个已确认赛段")
    return pid


def test_consent_epoch_stale_correction_and_restart() -> None:
    print("\n[1] 同意编号、撤回卡页间、纠正链与重启")
    work = tempfile.mkdtemp(prefix="broadcast-test-1-")
    db_path = os.path.join(work, "event.db")
    db = Database(db_path)
    api = Api(db)
    pid = make_simple_route(api, "RACE", ["C1", "C2", "C3"],
                           [100, 500, 900])

    bc = api.bc_create({"route_name": "RACE", "seg_indices": [1, 2],
                        "name": "测试播报"})
    bid = bc["broadcast_id"]
    consent = api.bc_register_consent(
        bid, {"participant": pid, "display_name": "初展示名"})
    no1 = consent["broadcast_no"]
    check(no1.startswith("PB"), f"首次同意取得播报编号 {no1}")

    api.bc_register_consent(
        bid, {"participant": pid, "display_name": "新展示名"})
    detail = api.bc_get(bid)
    row1 = detail["current_public_rows"][0]
    check(row1["broadcast_no"] == no1 and row1["display_name"] == "新展示名",
          "连续同意改名沿用同一播报编号并覆盖公开行")
    public_blob = json.dumps(detail["current_public_rows"], ensure_ascii=False)
    check("选手-原值" not in public_blob and '"pid"' not in public_blob,
          "屏端当前行不包含姓名原值或内部 pid")

    screen = api.bc_create_screen(
        bid, {"name": "慢屏", "page_size_limit": 1})
    sid = screen["screen_id"]
    token = screen["credential"]
    headers = {"Authorization": f"Bearer {token}"}

    page1 = api.screen_claim(headers, {})
    key1 = f"{no1}#S001"
    key2 = f"{no1}#S002"
    check(page1["page_no"] == 1 and page1["operation_count"] == 1,
          "慢屏第一页只有一个操作")
    check(page1["operations"][0]["key"] == key1
          and page1["operations"][0]["op"] == "upsert"
          and page1["operations"][0]["row"]["duration_seconds"] == 400,
          "第一页是 A 段1 的 400 秒 upsert")
    repeat = api.screen_claim(headers, {})
    check(repeat["page_no"] == 1 and repeat["repeated"] is True,
          "未确认页仍现行时重复领取同一页")

    api.bc_withdraw_consent(bid, {"participant": pid})
    correction = api.screen_claim(headers, {})
    check(correction["page_no"] == 2
          and correction["replaces_page_no"] == 1
          and correction["operations"] == [
              {"op": "delete", "key": key1}],
          "撤回后 pending 旧页作废，新页 2 只纠正该屏领过的 key1")
    confirmed = api.screen_confirm(headers, {"page_no": 2})
    check(confirmed["confirmed"] is True and confirmed["replayed"] is False,
          "纠正页整页确认成功")
    try:
        api.screen_confirm(headers, {"page_no": 1})
        raise AssertionError("确认 void 旧页应当失败")
    except PageVoidError as exc:
        check(exc.status_code == 409 and exc.code == "broadcast_page_void",
              "已作废旧页确认返回 409 且不推进进度")

    empty = api.screen_claim(headers, {})
    check(empty["status"] == "up_to_date" and empty["operations"] == [],
          "从未领取的 key2 不产生删除，屏幕收敛为空差量")

    reconsent = api.bc_register_consent(
        bid, {"participant": pid, "display_name": "二次同意名"})
    no2 = reconsent["broadcast_no"]
    check(no2 != no1 and reconsent["new_broadcast_number"] is True,
          "撤回后再次同意取得新播报编号")
    new_key1 = f"{no2}#S001"
    new_key2 = f"{no2}#S002"

    p3 = api.screen_claim(headers, {})
    check(p3["page_no"] == 3 and p3["operations"][0]["key"] == new_key1,
          "新同意编号的新公开键从页 3 开始下发")
    api.screen_confirm(headers, {"page_no": 3})
    p4 = api.screen_claim(headers, {})
    check(p4["page_no"] == 4 and p4["operations"][0]["key"] == new_key2,
          "第二新键在页 4 下发")
    api.screen_confirm(headers, {"page_no": 4})

    api.bc_withdraw_consent(bid, {"participant": pid})
    p5 = api.screen_claim(headers, {})
    check(p5["page_no"] == 5 and p5["operations"][0] ==
          {"op": "delete", "key": new_key1}, "第二次撤回先删除页 5 的新 S1")
    api.screen_confirm(headers, {"page_no": 5})
    p6 = api.screen_claim(headers, {})
    check(p6["page_no"] == 6 and p6["operations"][0] ==
          {"op": "delete", "key": new_key2}, "页 6 删除新 S2")
    api.screen_confirm(headers, {"page_no": 6})
    check(api.screen_claim(headers, {})["status"] == "up_to_date",
          "第二次撤回后全部收敛")

    ops_view = api.bc_screen_ops(bid, sid)
    delivery_keys = {d["row_key"] for d in ops_view["delivery_keys"]}
    check(key1 in delivery_keys and new_key1 in delivery_keys
          and new_key2 in delivery_keys and key2 not in delivery_keys,
          "投递台账精确记录该屏领过的键；旧同意 key2 从未投递")

    api.db.close()
    db2 = Database(db_path)
    api2 = Api(db2)
    me = api2.screen_me(headers)
    check(me["confirmed_page_no"] == 6 and me["pending_page_no"] is None,
          "同库重启后原凭据恢复，确认页号仍为 6")
    check(api2.screen_claim(headers, {})["status"] == "up_to_date",
          "重启后原凭据继续领取且无重复内容")
    try:
        api2.screen_me({"Authorization": "Bearer scr_wrong"})
        raise AssertionError("错误凭据应当 401")
    except ScreenCredentialError as exc:
        check(exc.status_code == 401, "重启后错误凭据仍被拒绝")
    db2.close()
    shutil.rmtree(work, ignore_errors=True)


def test_pagination_merges_changes() -> None:
    print("\n[2] 多页分页期间改名/变动合并且不漏键")
    work = tempfile.mkdtemp(prefix="broadcast-test-2-")
    db_path = os.path.join(work, "event.db")
    db = Database(db_path)
    api = Api(db)
    codes = ["C1", "C2", "C3", "C4", "C5", "C6"]
    pid = make_simple_route(api, "LONG", codes,
                            [100, 300, 500, 700, 900, 1050])
    bid = api.bc_create(
        {"route_name": "LONG", "seg_indices": [1, 2, 3, 4, 5]})["broadcast_id"]
    consent = api.bc_register_consent(
        bid, {"participant": pid, "display_name": "名A"})
    no = consent["broadcast_no"]
    screen = api.bc_create_screen(
        bid, {"name": "两行书屏", "page_size_limit": 2})
    headers = {"Authorization": f"Bearer {screen['credential']}"}

    p1 = api.screen_claim(headers, {})
    check([o["key"] for o in p1["operations"]] ==
          [f"{no}#S001", f"{no}#S002"] and p1["has_more"] is True,
          "首页按键序取 S1/S2，has_more=true")

    api.bc_register_consent(bid, {"participant": pid, "display_name": "名B"})
    stale = api.screen_claim(headers, {})
    check(stale["page_no"] == 2 and stale["reason"] == "correction"
          and all(o["op"] == "upsert" and o["row"]["display_name"] == "名B"
                  for o in stale["operations"]),
          "pending 首页遇改名，纠正页合并旧两键的最新展示名")
    api.screen_confirm(headers, {"page_no": 2})

    api.bc_register_consent(bid, {"participant": pid, "display_name": "名C"})
    p3 = api.screen_claim(headers, {})
    check(p3["page_no"] == 3 and
          [o["key"] for o in p3["operations"]] ==
          [f"{no}#S001", f"{no}#S002"],
          "已确认旧键再次变化后，下一批先合并 S1/S2 的最新值")
    check(all(o["row"]["display_name"] == "名C" for o in p3["operations"]),
          "同一公开键的多次改名合并为最新行")
    api.screen_confirm(headers, {"page_no": 3})

    p4 = api.screen_claim(headers, {})
    check([o["key"] for o in p4["operations"]] ==
          [f"{no}#S003", f"{no}#S004"], "第二分页取 S3/S4")
    api.screen_confirm(headers, {"page_no": 4})
    p5 = api.screen_claim(headers, {})
    check([o["key"] for o in p5["operations"]] == [f"{no}#S005"],
          "末页取 S5")
    api.screen_confirm(headers, {"page_no": 5})
    check(api.screen_claim(headers, {})["status"] == "up_to_date",
          "五个赛段全部收敛，无遗漏")

    ops_view = api.bc_screen_ops(bid, screen["screen_id"])
    active = {r["row_key"]: json.loads(r["row_json"])
              for r in ops_view["confirmed_image"] if r["state"] == "active"}
    check(len(active) == 5
          and all(row["display_name"] == "名C" for row in active.values()),
          "服务端记录的已确认画面为 5 行且全部是最新名")
    db.close()
    shutil.rmtree(work, ignore_errors=True)


def test_suspended_cert_does_not_publish_retained_seconds() -> None:
    print("\n[3] 签认中止：旧秒数留赛务侧，屏幕收到删除；未领屏不受影响")
    work = tempfile.mkdtemp(prefix="broadcast-test-3-")
    db_path = os.path.join(work, "event.db")
    db = Database(db_path)
    api = Api(db)
    for code, name, kind in [
        ("C1", "起点", "checkpoint"), ("A", "旧线点", "alternate"),
        ("B", "新线点", "alternate"), ("C2", "中转", "checkpoint"),
        ("C3", "终点", "checkpoint"),
    ]:
        api.create_control({"code": code, "name": name, "kind": kind})
    api.create_route({"name": "RACE", "version": "old",
                      "sequence": ["C1", "A", "C2", "C3"]})
    api.create_route({"name": "RACE", "version": "new",
                      "sequence": ["C1", "B", "C2", "C3"]})
    api.set_diversion({"route_name": "RACE", "effect_time": 1000,
                       "grace": 60})
    api.create_device({"device_key": "timer", "name": "精确设备",
                       "drift_num": 0, "drift_den": 1})
    api.add_calibration({"device_key": "timer", "local_time": 0,
                         "low": 0, "high": 0})
    api.add_calibration({"device_key": "timer", "local_time": 100000,
                         "low": 0, "high": 0})
    pid = api.create_participant({"name": "中止选手"})["pid"]
    api.submit_receipts({"participant": pid, "receipts": [
        {"device_key": "timer", "local_time": 100, "control_code": "C1",
         "visit_no": 1, "source_key": "x-C1"},
        {"device_key": "timer", "local_time": 500, "control_code": "A",
         "visit_no": 2, "source_key": "x-A"},
        {"device_key": "timer", "local_time": 900, "control_code": "C2",
         "visit_no": 3, "source_key": "x-C2"},
        {"device_key": "timer", "local_time": 1050, "control_code": "C3",
         "visit_no": 4, "source_key": "x-C3"},
    ]})
    api.adjudicate({"pid": pid, "route_name": "RACE"})

    bid = api.bc_create({"route_name": "RACE", "seg_indices": [1, 2]})["broadcast_id"]
    no = api.bc_register_consent(
        bid, {"participant": pid, "display_name": "将中止"})["broadcast_no"]
    key1, key2 = f"{no}#S001", f"{no}#S002"
    screen = api.bc_create_screen(bid, {"name": "已领屏", "page_size_limit": 2})
    headers = {"Authorization": f"Bearer {screen['credential']}"}
    idle = api.bc_create_screen(bid, {"name": "未领屏", "page_size_limit": 2})
    idle_headers = {"Authorization": f"Bearer {idle['credential']}"}

    p1 = api.screen_claim(headers, {})
    check([o["key"] for o in p1["operations"]] == [key1, key2]
          and [o["row"]["duration_seconds"] for o in p1["operations"]]
          == [800, 150],
          "中止前屏幕收到 800/150 两个已确认行")
    api.screen_confirm(headers, {"page_no": 1})

    api.submit_receipts({"participant": pid, "receipts": [
        {"device_key": "timer", "local_time": 500, "control_code": "B",
         "visit_no": 2, "source_key": "x-B-v2", "replaces": "x-A"},
        {"device_key": "timer", "local_time": 1070, "control_code": "C2",
         "visit_no": 3, "source_key": "x-C2-v2", "replaces": "x-C2"},
        {"device_key": "timer", "local_time": 1200, "control_code": "C3",
         "visit_no": 4, "source_key": "x-C3-v2", "replaces": "x-C3"},
    ]})
    verdict = api.adjudicate({"pid": pid, "route_name": "RACE"})
    check(sum(1 for a in verdict["certification_actions"]
              if a["action"] == "suspended_changed") == 2,
          "重新裁定后两段均 suspended/changed")
    certs = api.certifications(pid, "RACE")["certifications"]
    retained = {c["seg_index"]: c["duration"] for c in certs
                 if c["status"] == "suspended"}
    check(retained == {1: 800, 2: 150},
          "中止记录保留旧秒数 800/150（仅赛务侧）")
    check(api.bc_get(bid)["current_public_rows"] == [],
          "播报当前公开结果为空，旧秒数不生成屏端行")

    p2 = api.screen_claim(headers, {})
    check(p2["page_no"] == 2 and p2["operations"] ==
          [{"op": "delete", "key": key1}, {"op": "delete", "key": key2}],
          "已领过两行的屏幕收到两个按公开键的删除")
    api.screen_confirm(headers, {"page_no": 2})
    check(api.screen_claim(headers, {})["status"] == "up_to_date",
          "删除确认后屏幕收敛")

    idle_page = api.screen_claim(idle_headers, {})
    check(idle_page["status"] == "up_to_date" and idle_page["operations"] == [],
          "从未领取该行的屏幕在中止后首次领取也得不到删除或旧秒数")

    db.close()
    shutil.rmtree(work, ignore_errors=True)


def main() -> int:
    test_consent_epoch_stale_correction_and_restart()
    test_pagination_merges_changes()
    test_suspended_cert_does_not_publish_retained_seconds()
    print(f"\nall broadcast tests passed ({PASS} assertions)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
