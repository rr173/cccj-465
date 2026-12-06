# -*- coding: utf-8 -*-
"""赛道裁定核心。

规则落地一览：
1. 真实时间 t = 本地时间 l + 设备偏差 b（均整数）；
2. 可信校准给偏差整数上下界；同设备相邻时点偏差变化受漂移率约束
   |b_i - b_j| <= (num/den) · |l_i - l_j|，整数边权精确表达；
3. 一次真实到访以 (选手, 到访编号) 标识，多设备对同一到访形成“共同约束”
   （时间必须相同、地点必须一致），重复上报不会产生新到访；
4. 按检查点顺序匹配到访：检查点在相邻赛段共用时，同一次到访同时作为
   上一段出口与下一段入口；任何到访不得被重复消费；
5. 改道：旧路线仅在 入口真实时刻 < T 且 出口真实时刻 <= T+G 时可用，
   其余解释一律走新路线；同一解释不允许同时挂两个版本；接收回执的时间
   不参与判定；
6. 赛段成绩仅在“所有完整可行解释”给出同一路线版本且同一秒差时确认；
7. 无法确认时返回两种实际合法解释或一组矛盾来源；未核实赛段给出成绩的
   可行上下界；
8. 证据替换只认设备责任人对同一 source_key 的明确替换，其余补交记录与
   现有事实同时生效；
9. 重裁时沿用确认的条件是“同路线版本 + 原成绩”，否则按结果改变 /
   失去确定性 / 整体矛盾三种原因中止并保留旧版。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from .timing import DiffSystem

# 枚举上限：超过即按“规模过大、无法在限内穷尽”处理为失去确定性
MAX_ASSIGNMENTS = 200
MAX_TEMPLATES = 60


# --------------------------------------------------------------------------- #
# 数据结构
# --------------------------------------------------------------------------- #
@dataclass
class Receipt:
    id: int
    device_id: int
    local_time: int
    control_id: int
    visit_no: int
    source_key: str
    device_key: str
    control_code: str
    received_at: str


@dataclass
class Visit:
    no: int
    receipt_ids: list[int] = field(default_factory=list)
    control_ids: set[int] = field(default_factory=set)
    control_codes: set[str] = field(default_factory=set)


@dataclass
class SegmentSpec:
    index: int                       # 从 1 开始
    entry_control_id: int
    exit_control_id: int
    inner_control_ids: list[int]    # 段内替代控制点
    versions: dict[str, list[int]]  # version -> 该版本包含的控制点 id 序列（含出入口）


# --------------------------------------------------------------------------- #
# 工具
# --------------------------------------------------------------------------- #
def evidence_fingerprint(receipts: list[Receipt]) -> str:
    """现行证据指纹：只取决于当前生效（未被替换）的可靠回执。"""
    payload = sorted(
        (r.device_id, r.local_time, r.control_id, r.visit_no, r.source_key)
        for r in receipts
    )
    blob = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def _load_routes(conn) -> dict[str, dict]:
    routes: dict[str, dict] = {}
    for r in conn.execute("SELECT id, name, version, position, control_id FROM route"):
        rt = routes.setdefault(r["name"], {"name": r["name"], "versions": {}})
        rt["versions"].setdefault(r["version"], []).append(
            (r["position"], r["control_id"])
        )
    for name, rt in routes.items():
        for ver, seq in rt["versions"].items():
            seq.sort()
            rt["versions"][ver] = [cid for _, cid in seq]
        drow = conn.execute(
            "SELECT effect_time, grace FROM diversion WHERE route_name=?", (name,)
        ).fetchone()
        rt["diversion"] = (
            {"effect_time": drow["effect_time"], "grace": drow["grace"]}
            if drow else None
        )
    return routes


def _build_segments(route: dict, control_kind: dict[int, str]) -> list[SegmentSpec]:
    """把一条路线的各版本控制点序列切成赛段（检查点之间为一段）。"""
    versions = route["versions"]
    base = next(iter(versions.values()))
    # 以检查点为界定位赛段
    cp_positions = [i for i, cid in enumerate(base)
                    if control_kind[cid] == "checkpoint"]
    segments: list[SegmentSpec] = []
    for k in range(len(cp_positions) - 1):
        a, b = cp_positions[k], cp_positions[k + 1]
        entry, exit_ = base[a], base[b]
        inner = [cid for cid in base[a + 1:b]
                 if control_kind[cid] == "alternate"]
        seg_versions: dict[str, list[int]] = {}
        for ver, seq in versions.items():
            sub = seq[seq.index(entry): seq.index(exit_) + 1]
            seg_versions[ver] = sub
        segments.append(SegmentSpec(k + 1, entry, exit_, inner, seg_versions))
    return segments


# --------------------------------------------------------------------------- #
# 单人裁定
# --------------------------------------------------------------------------- #
def adjudicate_participant(conn, pid: int, route_name: str) -> dict:
    routes = _load_routes(conn)
    if route_name not in routes:
        return {"ok": False, "error": f"route_not_found: {route_name}"}
    route = routes[route_name]
    if route["diversion"] is None:
        return {"ok": False, "error": f"diversion_not_configured: {route_name}"}
    effect_t = route["diversion"]["effect_time"]
    grace = route["diversion"]["grace"]

    control_kind = {r["id"]: r["kind"]
                    for r in conn.execute("SELECT id, kind FROM control")}
    code_of = {r["id"]: r["code"]
               for r in conn.execute("SELECT id, code FROM control")}
    segments = _build_segments(route, control_kind)

    rows = conn.execute(
        """SELECT r.id, r.device_id, r.local_time, r.control_id, r.visit_no,
                  r.source_key, r.received_at, d.device_key
           FROM receipt r JOIN device d ON d.id = r.device_id
           WHERE r.participant_id=? AND r.is_current=1
           ORDER BY r.visit_no, r.id""",
        (pid,),
    ).fetchall()
    receipts = [Receipt(r["id"], r["device_id"], r["local_time"], r["control_id"],
                        r["visit_no"], r["source_key"], r["device_key"],
                        code_of[r["control_id"]], r["received_at"]) for r in rows]
    fp = evidence_fingerprint(receipts)

    result: dict = {
        "ok": True, "pid": pid, "route": route_name, "evidence_fp": fp,
        "visits": {}, "segments": [], "contradictions": [], "notes": [],
    }
    if not receipts:
        result["notes"].append("no_current_receipts")
        return result

    # 到访归并：同 visit_no 是同一次真实到访 ------------------------------- #
    visits: dict[int, Visit] = {}
    for rc in receipts:
        v = visits.setdefault(rc.visit_no, Visit(rc.visit_no))
        v.receipt_ids.append(rc.id)
        v.control_ids.add(rc.control_id)
        v.control_codes.add(rc.control_code)
    for no, v in visits.items():
        result["visits"][no] = {
            "visit_no": no,
            "controls": sorted(v.control_codes),
            "receipt_ids": v.receipt_ids,
        }

    # 同一到访地点必须一致（身份与地点由回执登记） -------------------------- #
    location_conflicts = [no for no, v in visits.items() if len(v.control_ids) > 1]
    for no in location_conflicts:
        result["contradictions"].append({
            "type": "visit_location_conflict",
            "visit_no": no,
            "controls": sorted(visits[no].control_codes),
            "receipt_ids": visits[no].receipt_ids,
        })

    # 设备与校准 ------------------------------------------------------------- #
    device_ids = sorted({rc.device_id for rc in receipts})
    dev_rows = {d["id"]: d for d in conn.execute(
        f"SELECT * FROM device WHERE id IN ({','.join('?' * len(device_ids))})",
        device_ids,
    ).fetchall()}
    calibrations: dict[int, list] = {did: [] for did in device_ids}
    if device_ids:
        for c in conn.execute(
            f"""SELECT * FROM calibration
                WHERE device_id IN ({','.join('?' * len(device_ids))})
                ORDER BY local_time""",
            device_ids,
        ).fetchall():
            calibrations[c["device_id"]].append(c)
    uncalibrated = [dev_rows[did]["device_key"] for did in device_ids
                    if not calibrations[did]]
    for key in uncalibrated:
        result["contradictions"].append({
            "type": "device_without_calibration", "device_key": key,
        })

    # 变量编号 --------------------------------------------------------------- #
    # 0 = 零锚点。
    # 偏差是“每个时点一个变量”：设备的每个本地时点（校准点或回执点）
    # 都有自己的偏差 b；漂移约束连接同一设备相邻时点的两个偏差变量。
    # 另有每张回执的真实时间变量、每次到访的到访时刻变量。
    idx = 1
    # 设备的有序时点：{"local_time","kind","ref", 校准点另有 low/high}
    points: dict[int, list[dict]] = {did: [] for did in device_ids}
    for did in device_ids:
        for c in calibrations[did]:
            points[did].append({"local_time": c["local_time"], "kind": "cal",
                                "ref": c["id"], "low": c["low"], "high": c["high"]})
    for rc in receipts:
        points[rc.device_id].append({"local_time": rc.local_time, "kind": "rcpt",
                                     "ref": rc.id})
    bvar_point: dict[tuple[int, int], int] = {}   # (device_id, 时点序号) -> 变量
    for did in device_ids:
        points[did].sort(key=lambda p: p["local_time"])
        for k in range(len(points[did])):
            bvar_point[(did, k)] = idx
            idx += 1
    rcpt_bvar: dict[int, int] = {}                # receipt_id -> 偏差变量
    for did in device_ids:
        for k, p in enumerate(points[did]):
            if p["kind"] == "rcpt":
                rcpt_bvar[p["ref"]] = bvar_point[(did, k)]
    tvar: dict[int, int] = {}
    for rc in receipts:
        tvar[rc.id] = idx
        idx += 1
    vvar: dict[int, int] = {}
    for no in visits:
        vvar[no] = idx
        idx += 1
    nvars = idx

    def build_basystem() -> DiffSystem:
        s = DiffSystem(nvars)
        # 校准：在该时点 low <= b <= high
        for did in device_ids:
            for k, p in enumerate(points[did]):
                if p["kind"] == "cal":
                    s.bound(bvar_point[(did, k)], p["low"], p["high"])
        # 漂移：同设备相邻本地时点，|Δb| <= num/den · |Δl|
        for did in device_ids:
            dev = dev_rows[did]
            num, den = dev["drift_num"], dev["drift_den"]
            for k in range(len(points[did]) - 1):
                a, z = points[did][k], points[did][k + 1]
                dl = z["local_time"] - a["local_time"]
                if dl < 0:
                    dl = -dl
                w = (num * dl) // den          # 整数向下取整，保证不超漂移率
                ba = bvar_point[(did, k)]
                bz = bvar_point[(did, k + 1)]
                s.le(bz, ba, w)
                s.le(ba, bz, w)
        # 回执：t = l + b（b 为该回执时点的偏差）
        for rc in receipts:
            b = rcpt_bvar[rc.id]
            s.le(tvar[rc.id], b, rc.local_time)
            s.le(b, tvar[rc.id], -rc.local_time)
        # 同到访：所有回执真实时间相等，且等于到访时刻
        for no, v in visits.items():
            for rid in v.receipt_ids:
                s.le(tvar[rid], vvar[no], 0)
                s.le(vvar[no], tvar[rid], 0)
        return s

    base = build_basystem()
    base_sol = base.solve()
    if base_sol is None:
        result["contradictions"].append({
            "type": "timing_system_infeasible",
            "detail": "校准/漂移/共同到访时间约束出现负环，证据整体矛盾",
        })
        result["segments"] = _empty_segments(segments, code_of)
        return result

    vlower = {no: base_sol["lower"][vvar[no]] for no in visits}
    vupper = {no: base_sol["upper"][vvar[no]] for no in visits}
    for no in visits:
        result["visits"][no]["true_time_low"] = vlower[no]
        result["visits"][no]["true_time_high"] = vupper[no]

    if location_conflicts or uncalibrated:
        # 地点冲突或缺校准使匹配无法合法完成：给出矛盾来源后停止
        result["segments"] = _empty_segments(segments, code_of)
        return result

    # 顺序匹配 DFS ----------------------------------------------------------- #
    # 所需控制点 = 各版本控制点的有序并集（以 base 版本顺序为骨架，
    # 新路线独有的替代点按其在新序列中的位置插入）。
    base_seq = next(iter(route["versions"].values()))
    union_seq = list(base_seq)
    for ver, seq in route["versions"].items():
        for cid in seq:
            if cid not in union_seq:
                # 按该版本中的相对位置插入到最接近的位置
                anchor = next((c for c in seq[:seq.index(cid)][::-1]
                               if c in union_seq), None)
                if anchor is None:
                    union_seq.insert(0, cid)
                else:
                    union_seq.insert(union_seq.index(anchor) + 1, cid)
    needed = union_seq
    visit_nos = sorted(visits)
    mandatory = {cid for cid in needed if control_kind[cid] == "checkpoint"}

    def interval_possible(earlier: int, later: int) -> bool:
        # 存在解释使 t(earlier) <= t(later)：下界 earlier <= 上界 later
        return vlower[earlier] <= vupper[later]

    templates: list[dict] = []
    tkeys: set[tuple] = set()
    truncated = False
    explored = 0

    def evaluate(assignment_map: dict[int, int]) -> None:
        """assignment_map: control_id -> visit_no 的完整匹配（仅已匹配点）。"""
        nonlocal truncated
        matched_order = [assignment_map[cid] for cid in needed
                         if cid in assignment_map]
        order_pairs = list(zip(matched_order, matched_order[1:]))

        def base_with_order() -> DiffSystem:
            s = build_basystem()
            for a, z in order_pairs:
                # 时间严格向前：t(z) >= t(a) + 1
                s.ge(vvar[z], vvar[a], 1)
            return s

        for ver in _iter_versions(route, segments, assignment_map):
            seg_visits: list[tuple[int, int, int]] = []  # (seg_index, ent, ext)
            ok = True
            for seg in segments:
                ent_v = assignment_map.get(seg.entry_control_id)
                ext_v = assignment_map.get(seg.exit_control_id)
                if ent_v is None or ext_v is None \
                        or ver not in seg.versions \
                        or any(assignment_map.get(cid) is None
                               for cid in seg.versions[ver]):
                    ok = False
                    break
                seg_visits.append((seg.index, ent_v, ext_v))
            if not ok:
                continue

            if ver == "old":
                # 旧路线：每段都必须 入口<T 且 出口<=T+G
                s = base_with_order()
                for _i, ent_v, ext_v in seg_visits:
                    s.le(vvar[ent_v], 0, effect_t - 1)       # t_entry < T
                    s.le(vvar[ext_v], 0, effect_t + grace)   # t_exit <= T+G
                sol = s.solve()
                solutions = [sol] if sol is not None else []
            else:
                # 新路线：每段独立满足 (入口>=T) 或 (出口>T+G)，
                # 对 m 段枚举 2^m 个析取组合，分别试解。
                import itertools
                solutions = []
                for branch in itertools.product(("entry", "exit"),
                                                repeat=len(seg_visits)):
                    s = base_with_order()
                    for (_i, ent_v, ext_v), choice in zip(seg_visits, branch):
                        if choice == "entry":
                            s.ge(vvar[ent_v], 0, effect_t)             # t_entry >= T
                        else:
                            s.ge(vvar[ext_v], 0, effect_t + grace + 1)  # t_exit > T+G
                    sol = s.solve()
                    if sol is not None:
                        solutions.append(sol)

            for sol in solutions:
                tpl = _make_template(segments, assignment_map, ver, sol,
                                     vvar, code_of)
                key = tuple((d["seg_index"], d["route_version"],
                             d["duration_low"], d["duration_high"])
                            for d in tpl["segments"])
                if key not in tkeys:
                    tkeys.add(key)
                    templates.append(tpl)
                    if len(templates) >= MAX_TEMPLATES:
                        truncated = True
                        return

    def dfs(pos: int, used: set[int], assign: dict[int, int],
            last_visit: int | None) -> None:
        nonlocal explored, truncated
        if truncated:
            return
        if pos == len(needed):
            # 所有强制检查点必须已匹配
            if mandatory.issubset(assign.keys()):
                explored += 1
                evaluate(assign)
                if explored >= MAX_ASSIGNMENTS:
                    truncated = True
            return
        cid = needed[pos]
        is_mandatory = cid in mandatory
        # 分支一：替代控制点可以跳过（检查点不允许跳过）
        if not is_mandatory:
            dfs(pos + 1, used, assign, last_visit)
            if truncated:
                return
        # 分支二：把一个尚未消费、地点相符的到访匹配给该控制点
        for no in visit_nos:
            if no in used:
                continue  # 同一到访不得重复消费
            if cid not in visits[no].control_ids:
                continue
            if last_visit is not None and no <= last_visit:
                continue  # 到访编号严格递增（只能向前走）
            if last_visit is not None and not interval_possible(last_visit, no):
                continue
            assign[cid] = no
            used.add(no)
            dfs(pos + 1, used, assign, no)
            used.discard(no)
            del assign[cid]
            if truncated:
                return

    dfs(0, set(), {}, None)

    # 汇总赛段结论 ----------------------------------------------------------- #
    out_segments = _summarize(segments, templates, code_of, truncated)
    result["segments"] = out_segments
    result["template_count"] = len(templates)
    result["explored_assignments"] = explored
    result["truncated"] = truncated
    if not templates:
        result["contradictions"].append({
            "type": "no_feasible_interpretation",
            "detail": "没有任何完整、合规且满足改道规则的到访匹配",
        })
    result["_templates"] = templates  # 内部使用，输出前裁剪
    return result


def _iter_versions(route: dict, segments: list[SegmentSpec],
                   assignment_map: dict[int, int]):
    """枚举与当前匹配相容的路线版本。"""
    for ver in sorted(route["versions"]):
        ok = True
        for seg in segments:
            sub = seg.versions.get(ver)
            if sub is None:
                ok = False
                break
            for cid in sub:
                if assignment_map.get(cid) is None:
                    ok = False
                    break
            if not ok:
                break
        if ok:
            yield ver


def _make_template(segments: list[SegmentSpec], assign: dict[int, int],
                   version: str, sol: dict, vvar: dict[int, int],
                   code_of: dict[int, str]) -> dict:
    seg_out = []

    def b(no: int, kind: str):
        return sol[kind][vvar[no]]

    for seg in segments:
        ent_v, ext_v = assign[seg.entry_control_id], assign[seg.exit_control_id]
        ent_lo, ent_hi = b(ent_v, "lower"), b(ent_v, "upper")
        ext_lo, ext_hi = b(ext_v, "lower"), b(ext_v, "upper")
        # 时长 = t_exit - t_entry 的整数可行上下界；无界方向记 None
        lo = None if (ext_lo is None or ent_hi is None) else ext_lo - ent_hi
        hi = None if (ext_hi is None or ent_lo is None) else ext_hi - ent_lo
        seg_out.append({
            "seg_index": seg.index,
            "route_version": version,
            "entry_visit": ent_v,
            "exit_visit": ext_v,
            "entry_control": code_of[seg.entry_control_id],
            "exit_control": code_of[seg.exit_control_id],
            "duration_low": lo,
            "duration_high": hi,
            "entry_true_low": ent_lo,
            "entry_true_high": ent_hi,
            "exit_true_low": ext_lo,
            "exit_true_high": ext_hi,
        })
    witness = {
        "assignment": {str(cid): no for cid, no in assign.items()},
        "times": {str(no): sol["upper_witness"][vvar[no]] for no in
                  set(assign.values())},
        "version": version,
    }
    return {"segments": seg_out, "witnesses": [witness]}


def _empty_segments(segments: list[SegmentSpec], code_of: dict[int, str]):
    return [{
        "seg_index": s.index,
        "entry_control": code_of[s.entry_control_id],
        "exit_control": code_of[s.exit_control_id],
        "status": "indeterminate",
        "route_versions_possible": sorted(s.versions),
        "duration_low": None,
        "duration_high": None,
    } for s in segments]


def _summarize(segments, templates, code_of, truncated):
    out = []
    for seg in segments:
        rows = [t["segments"][seg.index - 1] for t in templates]
        versions = sorted({r["route_version"] for r in rows})
        lows = [r["duration_low"] for r in rows if r["duration_low"] is not None]
        highs = [r["duration_high"] for r in rows if r["duration_high"] is not None]
        dlo = min(lows) if lows else None
        dhi = max(highs) if highs else None
        entry = code_of[seg.entry_control_id]
        exit_ = code_of[seg.exit_control_id]
        item = {
            "seg_index": seg.index,
            "entry_control": entry,
            "exit_control": exit_,
            "route_versions_possible": versions,
            "duration_low": dlo,
            "duration_high": dhi,
        }
        # 确认条件：所有可行解释同版本且时长唯一（下界=上界且跨模板一致）
        if rows and len(versions) == 1 and not truncated:
            same_dur = all(r["duration_low"] == r["duration_high"] ==
                           rows[0]["duration_low"] for r in rows)
            if same_dur:
                item["status"] = "confirmed"
                item["route_version"] = versions[0]
                item["duration"] = rows[0]["duration_low"]
            else:
                item["status"] = "indeterminate"
        else:
            item["status"] = "indeterminate"
        if truncated:
            item["note"] = "enumeration_truncated"
        # 附两种实际合法解释（若有）
        witnesses = []
        for t in templates:
            r = t["segments"][seg.index - 1]
            witnesses.append({
                "route_version": r["route_version"],
                "entry_visit": r["entry_visit"],
                "exit_visit": r["exit_visit"],
                "entry_time_range": [r["entry_true_low"], r["entry_true_high"]],
                "exit_time_range": [r["exit_true_low"], r["exit_true_high"]],
                "duration_range": [r["duration_low"], r["duration_high"]],
            })
            if len(witnesses) >= 2:
                break
        item["legal_interpretations"] = witnesses
        out.append(item)
    return out


# --------------------------------------------------------------------------- #
# 签认 / 中止裁定
# --------------------------------------------------------------------------- #
def reconcile_certifications(conn, pid: int, route_name: str, verdict: dict) -> list[dict]:
    """按规则把本轮裁定结果写入 certification，并记录历史。

    三种中止原因：
      changed       —— 新结论确定但路线版本或成绩与原签认不同；
      indeterminate —— 失去确定性（多个合法解释或枚举截断）；
      contradiction —— 证据整体矛盾，不存在完整合法解释。
    已确认且新结论仍为同版本同成绩的，沿用确认；任何中止都保留旧版字段。
    """
    fp = verdict["evidence_fp"]
    actions: list[dict] = []

    old_rows = {row["seg_index"]: row for row in conn.execute(
        "SELECT * FROM certification WHERE participant_id=? AND route_name=?",
        (pid, route_name),
    ).fetchall()}

    for seg in verdict["segments"]:
        idx = seg["seg_index"]
        old = old_rows.get(idx)
        new_confirmed = seg.get("status") == "confirmed"
        new_version = seg.get("route_version")
        new_duration = seg.get("duration")
        has_legal = bool(seg.get("legal_interpretations"))

        if new_confirmed:
            if old is not None and old["status"] == "confirmed" \
                    and old["route_version"] == new_version \
                    and old["duration"] == new_duration \
                    and old["evidence_fp"] != fp:
                action = "retained"  # 证据变了但结论不变：沿用确认
            elif old is not None and old["status"] == "confirmed" \
                    and old["route_version"] == new_version \
                    and old["duration"] == new_duration:
                action = "unchanged"
            elif old is not None and old["status"] == "confirmed":
                action = "suspended_changed"
            else:
                action = "confirmed"
        else:
            # 有至少一种合法解释但不足以确认 -> 失去确定性；
            # 一种合法解释都没有 -> 证据整体矛盾。
            if has_legal:
                reason = "indeterminate"
            else:
                reason = "contradiction"
            action = "suspended_" + reason

        if action.startswith("suspended"):
            reason = action[len("suspended_"):]
            # 中止：保留旧版结论
            _upsert_cert(conn, pid, route_name, idx,
                         status="suspended",
                         duration=old["duration"] if old else None,
                         route_version=old["route_version"] if old else None,
                         reason=reason, evidence_fp=fp)
            actions.append({"seg_index": idx, "action": action, "reason": reason,
                            "retained": None if old is None else
                            {"duration": old["duration"],
                             "route_version": old["route_version"]}})
        else:
            _upsert_cert(conn, pid, route_name, idx,
                         status="confirmed", duration=new_duration,
                         route_version=new_version, reason=None, evidence_fp=fp)
            actions.append({"seg_index": idx, "action": action,
                            "route_version": new_version,
                            "duration": new_duration})

    conn.execute(
        """INSERT INTO certification_history
           (participant_id, route_name, seg_index, status, duration,
            route_version, reason, evidence_fp)
           SELECT participant_id, route_name, seg_index, status, duration,
                  route_version, reason, evidence_fp FROM certification
           WHERE participant_id=? AND route_name=?""",
        (pid, route_name),
    )
    return actions


def _upsert_cert(conn, pid, route_name, seg_index, status, duration,
                 route_version, reason, evidence_fp) -> None:
    conn.execute(
        """INSERT INTO certification
             (participant_id, route_name, seg_index, status, duration,
              route_version, reason, evidence_fp)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(participant_id, route_name, seg_index) DO UPDATE SET
             status=excluded.status, duration=excluded.duration,
             route_version=excluded.route_version, reason=excluded.reason,
             evidence_fp=excluded.evidence_fp""",
        (pid, route_name, seg_index, status, duration, route_version,
         reason, evidence_fp),
    )
