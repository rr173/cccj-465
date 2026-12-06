# -*- coding: utf-8 -*-
"""规格专项测试：漂移率、替换权限、接收时刻无关性、共用检查点、无界下界。"""
import sys, os, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.db import Database
from app.server import Api
from app.timing import DiffSystem


def setup(api: Api) -> None:
    for code, name, kind in [
        ("C1", "cp1", "checkpoint"), ("A", "alt", "alternate"),
        ("B", "alt2", "alternate"), ("C2", "cp2", "checkpoint"),
        ("C3", "cp3", "checkpoint"),
    ]:
        api.create_control({"code": code, "name": name, "kind": kind})
    api.create_route({"name": "R", "version": "old",
                      "sequence": ["C1", "A", "C2", "C3"]})
    api.create_route({"name": "R", "version": "new",
                      "sequence": ["C1", "B", "C2", "C3"]})
    api.set_diversion({"route_name": "R", "effect_time": 1000, "grace": 60})


def test_drift_rate() -> None:
    """漂移率 0.5：两时点本地差 100，偏差变化必须 <=50。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(tmp + "/t.db"); api = Api(db); setup(api)
        # 设备 d：校准 b(0)∈[0,0]，漂移率 1/2
        api.create_device({"device_key": "d", "name": "d",
                           "drift_num": 1, "drift_den": 2})
        api.add_calibration({"device_key": "d", "local_time": 0,
                             "low": 0, "high": 0})
        p = api.create_participant({"name": "p"})["pid"]
        # 本地 100 的打卡：b(100) ∈ [-50,50]，真实时间 ∈ [50,150]
        api.submit_receipts({"participant": p, "receipts": [
            {"device_key": "d", "local_time": 100, "control_code": "C1",
             "visit_no": 1, "source_key": "s1"},
            {"device_key": "d", "local_time": 500, "control_code": "A",
             "visit_no": 2, "source_key": "s2"},
            {"device_key": "d", "local_time": 900, "control_code": "C2",
             "visit_no": 3, "source_key": "s3"},
            {"device_key": "d", "local_time": 1050, "control_code": "C3",
             "visit_no": 4, "source_key": "s4"},
        ]})
        v = api.adjudicate({"pid": p, "route_name": "R"})
        t1 = v["visits"][1]
        # 漂移收紧后到访1 真实时间界
        assert t1["true_time_low"] == 50 and t1["true_time_high"] == 150, t1
        print("test_drift_rate ok:", t1["true_time_low"], t1["true_time_high"])
        db.close()


def test_drift_integer_floor() -> None:
    """奇数本地差下整数边权向下取整，不超率。"""
    s = DiffSystem(3)
    s.bound(1, 0, 0)                 # b1 = 0
    # rate=1/2, dl=101 -> w=floor(50.5)=50
    w = (1 * 101) // 2
    s.le(2, 1, w); s.le(1, 2, w)
    s.bound(2, -1000, 1000)
    r = s.solve()
    assert r["lower"][2] == -50 and r["upper"][2] == 50, r
    print("test_drift_integer_floor ok: bound =", 50)


def test_replace_permission() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(tmp + "/t.db"); api = Api(db); setup(api)
        for key in ("d1", "d2"):
            api.create_device({"device_key": key, "name": key,
                               "drift_num": 0, "drift_den": 1})
            api.add_calibration({"device_key": key, "local_time": 0,
                                 "low": 0, "high": 0})
        p = api.create_participant({"name": "p"})["pid"]
        api.submit_receipts({"participant": p, "receipts": [
            {"device_key": "d1", "local_time": 100, "control_code": "C1",
             "visit_no": 1, "source_key": "own"},
        ]})
        try:
            api.submit_receipts({"participant": p, "receipts": [
                {"device_key": "d2", "local_time": 101, "control_code": "C1",
                 "visit_no": 1, "source_key": "foreign", "replaces": "own"},
            ]})
            raise AssertionError("跨设备替换必须被拒绝")
        except PermissionError:
            pass
        # 同设备责任人替换允许
        out = api.submit_receipts({"participant": p, "receipts": [
            {"device_key": "d1", "local_time": 102, "control_code": "C1",
             "visit_no": 1, "source_key": "own-v2", "replaces": "own"},
        ]})
        assert out["replaced"][0]["source_key"] == "own"
        # 旧记录退出当前计算
        cur = api.db.conn.execute(
            "SELECT COUNT(*) c FROM receipt WHERE participant_id=? AND is_current=1",
            (p,)).fetchone()["c"]
        assert cur == 1, cur
        print("test_replace_permission ok")
        db.close()


def test_received_at_ignored() -> None:
    """手工篡改 received_at 不影响裁定（判定只看本地时间与校准）。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(tmp + "/t.db"); api = Api(db); setup(api)
        api.create_device({"device_key": "d", "name": "d",
                           "drift_num": 0, "drift_den": 1})
        api.add_calibration({"device_key": "d", "local_time": 0,
                             "low": 0, "high": 0})
        p = api.create_participant({"name": "p"})["pid"]
        api.submit_receipts({"participant": p, "receipts": [
            {"device_key": "d", "local_time": 100, "control_code": "C1",
             "visit_no": 1, "source_key": "r1"},
            {"device_key": "d", "local_time": 500, "control_code": "A",
             "visit_no": 2, "source_key": "r2"},
            {"device_key": "d", "local_time": 900, "control_code": "C2",
             "visit_no": 3, "source_key": "r3"},
            {"device_key": "d", "local_time": 1050, "control_code": "C3",
             "visit_no": 4, "source_key": "r4"},
        ]})
        v1 = api.adjudicate({"pid": p, "route_name": "R"})
        # 把接收时刻改成任意荒谬值
        api.db.conn.execute("UPDATE receipt SET received_at='1990-01-01T00:00:00Z'")
        api.db.commit()
        v2 = api.adjudicate({"pid": p, "route_name": "R"})
        assert v1["evidence_fp"] == v2["evidence_fp"]
        segs1 = [(s["status"], s.get("duration")) for s in v1["segments"]]
        segs2 = [(s["status"], s.get("duration")) for s in v2["segments"]]
        assert segs1 == segs2
        print("test_received_at_ignored ok:", segs1)
        db.close()


def test_shared_checkpoint_single_visit() -> None:
    """相邻赛段共用 C2：C2 的同一次到访同时是段1出口、段2入口，不重复消费。"""
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(tmp + "/t.db"); api = Api(db); setup(api)
        api.create_device({"device_key": "d", "name": "d",
                           "drift_num": 0, "drift_den": 1})
        api.add_calibration({"device_key": "d", "local_time": 0,
                             "low": 0, "high": 0})
        p = api.create_participant({"name": "p"})["pid"]
        api.submit_receipts({"participant": p, "receipts": [
            {"device_key": "d", "local_time": 100, "control_code": "C1",
             "visit_no": 1, "source_key": "r1"},
            {"device_key": "d", "local_time": 500, "control_code": "A",
             "visit_no": 2, "source_key": "r2"},
            {"device_key": "d", "local_time": 900, "control_code": "C2",
             "visit_no": 3, "source_key": "r3"},
            {"device_key": "d", "local_time": 1050, "control_code": "C3",
             "visit_no": 4, "source_key": "r4"},
        ]})
        v = api.adjudicate({"pid": p, "route_name": "R"})
        s1, s2 = v["segments"]
        li1 = s1["legal_interpretations"][0]
        li2 = s2["legal_interpretations"][0]
        assert li1["exit_visit"] == 3 and li2["entry_visit"] == 3
        # 四个到访各只被消费一次
        all_used = [li1["entry_visit"], li1["exit_visit"],
                    li2["entry_visit"], li2["exit_visit"]]
        assert sorted(all_used) == [1, 3, 3, 4]  # 3 共用，2 是替代点
        print("test_shared_checkpoint_single_visit ok")
        db.close()


def test_diversion_boundaries() -> None:
    """改道严格边界：入口 <T（等于 T 不算）；出口 <= T+G（等于算，超过不算）。"""
    with tempfile.TemporaryDirectory() as tmp:
        # 入口恰为 T：old 不可用，new 析取由 入口>=T 满足
        db = Database(tmp + "/b1.db"); api = Api(db); setup(api)
        api.create_device({"device_key": "d", "name": "d",
                           "drift_num": 0, "drift_den": 1})
        api.add_calibration({"device_key": "d", "local_time": 0,
                             "low": 0, "high": 0})
        p = api.create_participant({"name": "p"})["pid"]
        api.submit_receipts({"participant": p, "receipts": [
            {"device_key": "d", "local_time": 1000, "control_code": "C1",
             "visit_no": 1, "source_key": "r1"},
            {"device_key": "d", "local_time": 1010, "control_code": "A",
             "visit_no": 2, "source_key": "r2"},
            {"device_key": "d", "local_time": 1020, "control_code": "B",
             "visit_no": 3, "source_key": "r3"},
            {"device_key": "d", "local_time": 1050, "control_code": "C2",
             "visit_no": 4, "source_key": "r4"},
            {"device_key": "d", "local_time": 1080, "control_code": "C3",
             "visit_no": 5, "source_key": "r5"},
        ]})
        seg1 = api.adjudicate({"pid": p, "route_name": "R"})["segments"][0]
        assert "old" not in seg1["route_versions_possible"]
        assert "new" in seg1["route_versions_possible"]
        db.close()

        # 出口恰为 T+G=1060：old 仍成立；改成 1061 则 old 破裂
        def with_exit(c3: int):
            d = Database(f"{tmp}/e{c3}.db"); a = Api(d); setup(a)
            a.create_device({"device_key": "d", "name": "d",
                             "drift_num": 0, "drift_den": 1})
            a.add_calibration({"device_key": "d", "local_time": 0,
                               "low": 0, "high": 0})
            pid = a.create_participant({"name": "q"})["pid"]
            a.submit_receipts({"participant": pid, "receipts": [
                {"device_key": "d", "local_time": 100, "control_code": "C1",
                 "visit_no": 1, "source_key": "r1"},
                {"device_key": "d", "local_time": 500, "control_code": "A",
                 "visit_no": 2, "source_key": "r2"},
                {"device_key": "d", "local_time": 560, "control_code": "B",
                 "visit_no": 3, "source_key": "r3"},
                {"device_key": "d", "local_time": 900, "control_code": "C2",
                 "visit_no": 4, "source_key": "r4"},
                {"device_key": "d", "local_time": c3, "control_code": "C3",
                 "visit_no": 5, "source_key": "r5"},
            ]})
            return a.adjudicate({"pid": pid, "route_name": "R"}), d

        v1060, d1 = with_exit(1060)
        assert "old" in v1060["segments"][1]["route_versions_possible"]
        d1.close()
        v1061, d2 = with_exit(1061)
        assert "old" not in v1061["segments"][1]["route_versions_possible"]
        d2.close()
        print("test_diversion_boundaries ok")


if __name__ == "__main__":
    test_drift_integer_floor()
    test_drift_rate()
    test_replace_permission()
    test_received_at_ignored()
    test_shared_checkpoint_single_visit()
    test_diversion_boundaries()
    print("\nall spec tests passed")
