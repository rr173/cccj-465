# -*- coding: utf-8 -*-
"""赛后奖金结算可重放演示（进程内 Api + 临时库，零外部服务）。

运行：python3 -I scripts/settlement_demo.py

完整走一遍任务要求的财务闭环：
  v1 榜 -> 按榜出批次 -> 部分回执 -> 成绩改判发布 v2 ->
  旧榜在途款改榜后到账 / 拒付释放 -> 查出应补发与可追收 ->
  登记退回 -> 给新赢家补发 -> 重启后乱序回执 -> 池结清。

断言级覆盖见 scripts/settlement_tests.py；HTTP/curl 端到端见
scripts/settlement_http_replay.sh（自带起服与重启）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from app.db import Database  # noqa: E402
from app.server import Api  # noqa: E402
from app.settlement import Conflict, BadRequest  # noqa: E402
import settlement_tests as st  # noqa: E402  复用赛道/叙事搭建助手


def pp(title: str, obj) -> None:
    print("\n" + "=" * 84)
    print(title)
    print("=" * 84)
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def table(rows: list[dict], cols: list[tuple[str, str]]) -> None:
    """cols: (字段, 表头)。金额字段加“分”。"""
    widths = {key: max(len(header), *(len(str(r.get(key, ""))) for r in rows))
              for key, header in cols}
    header = "  ".join(h.ljust(widths[k]) for k, h in cols)
    print(header)
    print("-" * len(header))
    for r in rows:
        print("  ".join(str(r.get(k, "")).ljust(widths[k]) for k, _ in cols))


def ranking_table(board: dict) -> None:
    rows = [{
        "rank": f"{r['rank']}" + (f"-{r['rank_end']}" if r["rank_end"] > r["rank"] else ""),
        "name": r["name"],
        "sec": r["total_seconds"],
        "prize": r["rank_prize_total"],
        "share": r["amount"],
        "bonus": "+1" if r["remainder_bonus"] else "",
    } for r in board["rankings"]]
    table(rows, [("rank", "名次"), ("name", "选手"), ("sec", "总秒"),
                 ("prize", "占用名次奖(分)"), ("share", "应得(分)"),
                 ("bonus", "余分")])
    for e in board["excluded"]:
        print(f"  未入榜：{e['name']}（{e['reason']}）")


def accounts_table(acc: dict) -> None:
    rows = [{
        "name": a["name"],
        "ent": a["entitlement"],
        "inf": a["in_flight"],
        "net": a["net_paid"],
        "pay": a["still_payable"],
        "back": a["recoverable_excess"],
    } for a in acc["accounts"]]
    table(rows, [("name", "选手"), ("ent", "当前应得"), ("inf", "在途"),
                 ("net", "实付净额"), ("pay", "尚需付款"),
                 ("back", "可追收超额")])
    p = acc["pool"]
    print(f"\n奖金池：总额 {p['total']}  在途 {p['in_flight']}  "
          f"实付净额 {p['net_paid']}  实际可用 {p['available']}（单位：分）")


def try_call(label: str, fn):
    try:
        out = fn()
        print(f"  [拒绝预期外] {label} -> 成功：{out}")
    except (BadRequest, Conflict) as e:
        print(f"  已拒绝：{label} -> HTTP {e.status_code} {e.code}：{e.message}")


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = f"{tmp}/settlement_demo.db"
        db = Database(db_path)
        api = Api(db)

        ctx = st.build_narrative(api)
        sid, pids = ctx["sid"], ctx["pids"]
        print("#" * 84)
        print("# 赛后奖金结算演示（金额单位：分；100 分 = 1 元）")
        print("#" * 84)

        print("\n【1】结算已开立：路线 R1，计奖赛段 [1,2]，名次奖 "
              "[10000, 6000, 3000]，奖金池 19000；固定名单 4 人。")
        b1 = api.stl_board(sid, 1)
        print("\n发布 v1 奖金榜（取发布时现行赛段签认）：")
        ranking_table(b1)

        print("\n【2】财务按所见 v1 提交批次 B1：甲 10000、乙 4500、丙 4500")
        batch_body = {"request_id": "demo-batch-1", "board_id": 1, "lines": [
            {"participant": pids["jia"], "amount": 10000},
            {"participant": pids["yi"], "amount": 4500},
            {"participant": pids["bing"], "amount": 4500}]}
        batch1 = api.stl_submit_batch(sid, batch_body)
        print(f"  批次 {batch1['batch_no']} 出单，行号：")
        for l in batch1["lines"]:
            print(f"    {l['line_no']}  {l['name']:<6} {l['amount']:>6} 分  "
                  f"board=v{l['board_id']}  status={l['status']}")

        print("\n【3】请求编号幂等：同号原样重送取原结果；同号改内容报冲突")
        replay = api.stl_submit_batch(sid, dict(batch_body))
        print(f"  重放返回同一批次 {replay['batch_no']} / "
              f"{[l['line_no'] for l in replay['lines']]}")
        changed = dict(batch_body, lines=[dict(batch_body["lines"][0], amount=9999)])
        try_call("同 request_id 改金额",
                 lambda: api.stl_submit_batch(sid, changed))

        print("\n【4】银行回执（本地模拟）：乙行在改榜前到账；重报同结果允许；改报相反拒绝")
        print(" ", api.stl_report_receipt(
            {"request_id": "demo-rcpt-yi", "line_no": "PL000002", "result": "paid"}))
        print(" ", api.stl_report_receipt(
            {"request_id": "demo-rcpt-yi-dup", "line_no": "PL000002",
             "result": "paid"}))
        try_call("PL000002 改报 rejected",
                 lambda: api.stl_report_receipt(
                     {"request_id": "demo-rcpt-yi-flip",
                      "line_no": "PL000002", "result": "rejected"}))

        print("\n【5】赛段签认变化：设备责任人替换甲的终点证据（900->1050）")
        print("  首次重裁：新成绩与原签认不同 -> 中止 changed 并保留旧版；")
        print("  二次裁定：确认新成绩（赛段2 时长 100->250，总秒 800->950）。")
        api.submit_receipts({"participant": pids["jia"], "receipts": [
            {"device_key": "d1", "local_time": 1050, "control_code": "C3",
             "visit_no": 4, "source_key": "demo-jia-C3-v2",
             "replaces": "n-j-C3"}]})
        a1 = api.adjudicate({"pid": pids["jia"], "route_name": "R1"})
        print("  首次裁定动作：",
              [x for x in a1.get("certification_actions", []) if x["seg_index"] == 2])
        a2 = api.adjudicate({"pid": pids["jia"], "route_name": "R1"})
        print("  二次裁定动作：",
              [x for x in a2.get("certification_actions", []) if x["seg_index"] == 2])

        print("\n【6】赛务再次明确发布 v2（不发布则奖金权益不变）：")
        b2 = api.stl_publish(sid, {"request_id": "demo-pub-2"})
        ranking_table(b2)
        print("  历史 v1 仍可原样查回：甲金额 =",
              api.stl_board(sid, 1)["rankings"][0]["amount"],
              "，所用赛段2签认时长 =",
              api.stl_board(sid, 1)["rankings"][0]["basis"][1]["duration"])

        print("\n【7】改榜前发出的行照常收回执——旧榜在途款改榜后到账：")
        print("  甲 PL000001（v1 第1名 10000）->",
              api.stl_report_receipt(
                  {"request_id": "demo-rcpt-jia-late",
                   "line_no": "PL000001", "result": "paid"})["status"])
        print("  丙 PL000003（v1 并列 4500）->",
              api.stl_report_receipt(
                  {"request_id": "demo-rcpt-bing-rej",
                   "line_no": "PL000003", "result": "rejected"})["status"],
              "（拒付释放占用）")

        print("\n【8】当前结算查询：谁补发、谁退回、池里还有多少钱")
        accounts_table(api.stl_accounts(sid))

        print("\n【9】退回登记（财务收到退回后入账，须引用原到账行）")
        try_call("甲退回 4000（超过可追收超额 3666）",
                 lambda: api.stl_register_refund(
                     {"request_id": "demo-rf-bad", "line_no": "PL000001",
                      "amount": 4000}))
        rf = api.stl_register_refund(
            {"request_id": "demo-rf-1", "line_no": "PL000001", "amount": 3666,
             "reason": "改榜后甲应得 6334，多付 3666 已退回"})
        print(f"  已登记 {rf['refund_no']}：引用 {rf['line_no']}，退回 {rf['amount']} 分")
        accounts_table(api.stl_accounts(sid))

        print("\n【10】新批次门禁：旧榜 v1 已失效；选手超额整批拒绝且不留数据")
        try_call("按 v1(已替代) 提交批次",
                 lambda: api.stl_submit_batch(
                     sid, {"request_id": "demo-batch-stale", "board_id": 1,
                           "lines": [{"participant": pids["yi"], "amount": 1}]}))
        try_call("按 v2 给甲再付 1（净额已等于应得）",
                 lambda: api.stl_submit_batch(
                     sid, {"request_id": "demo-batch-over", "board_id": 2,
                           "lines": [{"participant": pids["jia"], "amount": 1}]}))

        print("\n【11】退回腾出 8166 分池额度，按 v2 给新赢家补发 B2：")
        b2batch = api.stl_submit_batch(sid, {"request_id": "demo-batch-2",
                                             "board_id": 2, "lines": [
            {"participant": pids["yi"], "amount": 1833},
            {"participant": pids["bing"], "amount": 6333}]})
        for l in b2batch["lines"]:
            print(f"    {l['line_no']}  {l['name']:<6} 补发 {l['amount']:>5} 分")

        print("\n【12】重启服务（同一库文件重开 Api）：在途补发行原样保留，继续办理")
        db.close()
        db = Database(db_path)
        api = Api(db)
        acc = api.stl_accounts(sid)
        print("  重启后在途：",
              {a["name"]: a["in_flight"] for a in acc["accounts"]
               if a["in_flight"]})
        print("  乱序回执：先丙 PL000005 到账 ->",
              api.stl_report_receipt(
                  {"request_id": "demo-rcpt-bing2", "line_no": "PL000005",
                   "result": "paid"})["status"])
        print("  后乙 PL000004 到账 ->",
              api.stl_report_receipt(
                  {"request_id": "demo-rcpt-yi2", "line_no": "PL000004",
                   "result": "paid"})["status"])

        print("\n【13】终态")
        accounts_table(api.stl_accounts(sid))
        print("\n批次/回执/退回原记录：")
        print("  批次数：", len(api.stl_batches(sid)["batches"]),
              "；退回：", [r["refund_no"] for r in api.stl_refunds(sid)["refunds"]])
        print("  甲行 PL000001 回执：",
              [(r["result"], "dup" if r["duplicate"] else "new")
               for r in api.stl_line("PL000001")["receipts"]],
              "；已退", api.stl_line("PL000001")["refunded_amount"], "分")
        db.close()
        print("\n演示完成：旧榜在途款改榜后到账、超额退回入账、新赢家补发，"
              "奖金池 19000 分全额结清。")


if __name__ == "__main__":
    main()
