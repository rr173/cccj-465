# -*- coding: utf-8 -*-
"""可重放样例：搭建赛道、提交多设备证据、触发裁定与签认。

运行：python -I scripts/demo.py
使用独立临时数据库，不依赖任何外部服务；每个场景结束后打印裁定结果。

场景：
  A 老路线全程合规，两段赛段均确认（精确授时设备）
  B 多设备为同一到访补证（晚交/重复上报），结论沿用
  C 改道边界不确定：同一赛段同时存在老/新两种合法解释 -> 不可确认，
    返回两种实际合法解释与成绩可行上下界
  D 设备替换同一来源记录：路线版本改变 -> 中止签认（reason=changed），保留旧版
  E 同一次到访的两台设备偏差域不相交 -> 证据整体矛盾（contradiction）
  F 并发：补证线程与裁定线程同时进行，全局锁保证同一裁定规则
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import Database
from app.server import Api

T_EFFECT = 1000      # 遮雨改道生效真实时刻
GRACE = 60           # 宽限秒数


def pp(title: str, obj) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def build_world(api: Api) -> None:
    # 控制点：C1/C2/C3 检查点；A（旧线替代点）、B（新线替代点）
    for code, name, kind in [
        ("C1", "起点检查点", "checkpoint"),
        ("A", "旧线林间控制点", "alternate"),
        ("B", "新线绕路控制点", "alternate"),
        ("C2", "中转检查点", "checkpoint"),
        ("C3", "终点检查点", "checkpoint"),
    ]:
        api.create_control({"code": code, "name": name, "kind": kind})

    # 两个路线版本（共用检查点 C1-C2-C3）
    api.create_route({"name": "R1", "version": "old",
                      "sequence": ["C1", "A", "C2", "C3"]})
    api.create_route({"name": "R1", "version": "new",
                      "sequence": ["C1", "B", "C2", "C3"]})
    api.set_diversion({"route_name": "R1", "effect_time": T_EFFECT,
                       "grace": GRACE})

    # 设备：d1 精确授时（漂移 0，偏差恒 0）；d2 宽域；d3/d4 不相交域
    api.create_device({"device_key": "d1", "name": "记录器一号",
                       "drift_num": 0, "drift_den": 1})
    api.add_calibration({"device_key": "d1", "local_time": 0,
                         "low": 0, "high": 0})
    api.add_calibration({"device_key": "d1", "local_time": 100000,
                         "low": 0, "high": 0})

    api.create_device({"device_key": "d2", "name": "签到员宽域设备",
                       "drift_num": 0, "drift_den": 1})
    api.add_calibration({"device_key": "d2", "local_time": 0,
                         "low": -100, "high": 100})
    api.add_calibration({"device_key": "d2", "local_time": 100000,
                         "low": -100, "high": 100})

    api.create_device({"device_key": "d3", "name": "三号机",
                       "drift_num": 0, "drift_den": 1})
    api.add_calibration({"device_key": "d3", "local_time": 0,
                         "low": 0, "high": 0})
    api.add_calibration({"device_key": "d3", "local_time": 100000,
                         "low": 0, "high": 0})

    api.create_device({"device_key": "d4", "name": "四号机",
                       "drift_num": 0, "drift_den": 1})
    api.add_calibration({"device_key": "d4", "local_time": 0,
                         "low": 100, "high": 100})
    api.add_calibration({"device_key": "d4", "local_time": 100000,
                         "low": 100, "high": 100})


def scenario_a(api: Api) -> None:
    p = api.create_participant({"name": "A-老线选手"})
    pid = p["pid"]
    # d1 偏差恒 0：本地时间即真实时间。
    # 旧路线要求每段 入口<T=1000 且 出口<=T+G=1060，故全程落在窗口内：
    # 真实时刻 100,500,900,1050；段1 时长 800，段2 时长 150。
    receipts = [
        {"device_key": "d1", "local_time": 100, "control_code": "C1",
         "visit_no": 1, "source_key": "a-c1"},
        {"device_key": "d1", "local_time": 500, "control_code": "A",
         "visit_no": 2, "source_key": "a-a"},
        {"device_key": "d1", "local_time": 900, "control_code": "C2",
         "visit_no": 3, "source_key": "a-c2"},
        {"device_key": "d1", "local_time": 1050, "control_code": "C3",
         "visit_no": 4, "source_key": "a-c3"},
    ]
    api.submit_receipts({"participant": pid, "receipts": receipts})
    pp("场景A 裁定（期望：两段均 confirmed / old，时长 800 与 150）",
       api.adjudicate({"pid": pid, "route_name": "R1"}))
    return pid


def scenario_b(api: Api, pid_a: int) -> None:
    # 晚交的 d2 证据：同到访编号、同地点；本地时钟与 d1 对齐，偏差仅小常数。
    # 重复上报同 source_key 不产生新到访。
    late = [
        {"device_key": "d2", "local_time": 100, "control_code": "C1",
         "visit_no": 1, "source_key": "b-c1-d2"},
        {"device_key": "d2", "local_time": 900, "control_code": "C2",
         "visit_no": 3, "source_key": "b-c2-d2"},
    ]
    api.submit_receipts({"participant": pid_a, "receipts": late})
    dup = api.submit_receipts({
        "participant": pid_a,
        "receipts": [dict(late[0])],  # 完全重复
    })
    pp("场景B 重复上报回执（期望 duplicates 计数，不新增到访）", dup)
    pp("场景B 补证后重裁（期望：结论 retained/unchanged，仍为 old）",
       api.adjudicate({"pid": pid_a, "route_name": "R1"}))


def scenario_c(api: Api) -> None:
    p = api.create_participant({"name": "C-边界不确定"})
    pid = p["pid"]
    # d2 漂移率为 0：偏差 b 在 [-100,100] 内全程恒定。
    # 关键设计：中转检查点 C2 本地 1000，真实时刻 ∈ [900,1100]，横跨改道点
    # T=1000 与宽限界 T+G=1060；终点 C3 本地 1100，真实 ∈ [1000,1200] 同样横跨；
    # A、B 两个替代点都被打卡。
    #   段1（C1->C2）：偏差使 C2<=1060 且 C1<T 时按 old；C2>1060 时按 new；
    #   段2（C2->C3）：C2<T 且 C3<=1060 时按 old，否则按 new。
    # 两个赛段都各自同时存在 old/new 的合法解释 -> 均不可确认，返回两种解释。
    receipts = [
        {"device_key": "d2", "local_time": 100, "control_code": "C1",
         "visit_no": 1, "source_key": "c-c1"},       # 真 [0,200]
        {"device_key": "d2", "local_time": 500, "control_code": "A",
         "visit_no": 2, "source_key": "c-a"},        # 真 [400,600]
        {"device_key": "d2", "local_time": 560, "control_code": "B",
         "visit_no": 3, "source_key": "c-b"},        # 真 [460,660]
        {"device_key": "d2", "local_time": 1000, "control_code": "C2",
         "visit_no": 4, "source_key": "c-c2"},       # 真 [900,1100]
        {"device_key": "d2", "local_time": 1100, "control_code": "C3",
         "visit_no": 5, "source_key": "c-c3"},       # 真 [1000,1200]
    ]
    api.submit_receipts({"participant": pid, "receipts": receipts})
    verdict = api.adjudicate({"pid": pid, "route_name": "R1"})
    pp("场景C 裁定（期望：两段都同时存在 old/new 合法解释 -> indeterminate，"
       "各给两种 legal_interpretations 与成绩可行上下界）", verdict)


def scenario_d(api: Api) -> None:
    p = api.create_participant({"name": "D-证据替换"})
    pid = p["pid"]
    # 先用 d1 固定出老线结论（两段都在改道窗口内）
    api.submit_receipts({"participant": pid, "receipts": [
        {"device_key": "d1", "local_time": 100, "control_code": "C1",
         "visit_no": 1, "source_key": "d-c1"},
        {"device_key": "d1", "local_time": 500, "control_code": "A",
         "visit_no": 2, "source_key": "d-a"},
        {"device_key": "d1", "local_time": 900, "control_code": "C2",
         "visit_no": 3, "source_key": "d-c2"},
        {"device_key": "d1", "local_time": 1050, "control_code": "C3",
         "visit_no": 4, "source_key": "d-c3"},
    ]})
    first = api.adjudicate({"pid": pid, "route_name": "R1"})
    pp("场景D 初次签认（期望 confirmed old）", first)

    # 设备责任人明确替换三份同一来源记录，把整条证据迁到改道点之后：
    #  - d-a（旧线替代点 A）替换为新线替代点 B，旧线结构失去 A；
    #  - d-c2（中转检查点）替换为真实 1070（>T+G），d-c3 替换为真实 1200，
    #    使新路线两段析取都由“出口>T+G”满足，old 窗口全面不成立。
    # 唯一可行版本由 old 变 new -> 中止签认 changed，并保留旧版结论。
    api.submit_receipts({"participant": pid, "receipts": [
        {"device_key": "d1", "local_time": 500, "control_code": "B",
         "visit_no": 2, "source_key": "d-b-v2", "replaces": "d-a"},
        {"device_key": "d1", "local_time": 1070, "control_code": "C2",
         "visit_no": 3, "source_key": "d-c2-v2", "replaces": "d-c2"},
        {"device_key": "d1", "local_time": 1200, "control_code": "C3",
         "visit_no": 4, "source_key": "d-c3-v2", "replaces": "d-c3"},
    ]})
    second = api.adjudicate({"pid": pid, "route_name": "R1"})
    pp("场景D 替换后重裁（期望：两段版本 old->new、可确定新成绩，"
       "因与原签认不同而 suspended/changed，certification 保留旧版字段）",
       second)
    pp("场景D 持久化签认状态（旧版保留可见）",
       api.certifications(pid, "R1"))

    # 非责任人替换应被拒绝
    try:
        api.submit_receipts({"participant": pid, "receipts": [
            {"device_key": "d2", "local_time": 1, "control_code": "A",
             "visit_no": 2, "source_key": "x", "replaces": "d-c1"},
        ]})
        raise AssertionError("应当拒绝跨设备替换")
    except PermissionError as exc:
        pp("场景D 跨设备替换被拒绝（403 规则）", {"blocked": str(exc)})


def scenario_e(api: Api) -> None:
    p = api.create_participant({"name": "E-矛盾证据"})
    pid = p["pid"]
    # d3 偏差 0 -> 真实 500；d4 偏差 100 -> 真实 600。同一次到访时间必须相等 -> 矛盾
    api.submit_receipts({"participant": pid, "receipts": [
        {"device_key": "d3", "local_time": 500, "control_code": "C1",
         "visit_no": 1, "source_key": "e-c1-d3"},
        {"device_key": "d4", "local_time": 500, "control_code": "C1",
         "visit_no": 1, "source_key": "e-c1-d4"},
    ]})
    verdict = api.adjudicate({"pid": pid, "route_name": "R1"})
    pp("场景E 裁定（期望 timing_system_infeasible，赛段 contradiction 中止）",
       {"contradictions": verdict["contradictions"],
        "segments": verdict["segments"]})


def scenario_f(api: Api) -> None:
    p = api.create_participant({"name": "F-并发补证"})
    pid = p["pid"]
    base = [
        {"device_key": "d1", "local_time": 100, "control_code": "C1",
         "visit_no": 1, "source_key": "f-c1"},
        {"device_key": "d1", "local_time": 500, "control_code": "A",
         "visit_no": 2, "source_key": "f-a"},
        {"device_key": "d1", "local_time": 900, "control_code": "C2",
         "visit_no": 3, "source_key": "f-c2"},
        {"device_key": "d1", "local_time": 1050, "control_code": "C3",
         "visit_no": 4, "source_key": "f-c3"},
    ]
    api.submit_receipts({"participant": pid, "receipts": base})

    errors: list[str] = []
    barrier = threading.Barrier(2)

    def supplier() -> None:
        barrier.wait()
        for k in range(5):
            try:
                # 与 d1 同一到访（C1，编号1）同时刻的多设备佐证，
                # 偏差域 [-100,100] 容纳 d1 的精确时间，不产生矛盾
                api.submit_receipts({"participant": pid, "receipts": [
                    {"device_key": "d2", "local_time": 100,
                     "control_code": "C1", "visit_no": 1,
                     "source_key": f"f-late-{k}"},
                ]})
            except Exception as exc:  # pragma: no cover
                errors.append(str(exc))

    def adjudicator() -> None:
        barrier.wait()
        for _ in range(5):
            try:
                api.adjudicate({"pid": pid, "route_name": "R1"})
            except Exception as exc:  # pragma: no cover
                errors.append(str(exc))

    t1 = threading.Thread(target=supplier)
    t2 = threading.Thread(target=adjudicator)
    t1.start(); t2.start(); t1.join(); t2.join()
    final = api.adjudicate({"pid": pid, "route_name": "R1"})
    pp("场景F 并发结束（期望无异常；最终两段仍 confirmed old）",
      {"errors": errors,
       "segments": [{"seg_index": s["seg_index"], "status": s["status"],
                     "route_version": s.get("route_version"),
                     "duration": s.get("duration")} for s in final["segments"]],
       "visit_1_receipts": final["visits"][1]["receipt_ids"]})


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(f"{tmp}/demo.db")
        api = Api(db)
        build_world(api)
        pid_a = scenario_a(api)
        scenario_b(api, pid_a)
        scenario_c(api)
        scenario_d(api)
        scenario_e(api)
        scenario_f(api)
        pp("最终签认总表", api.state()["certification"])
        db.close()


if __name__ == "__main__":
    main()
