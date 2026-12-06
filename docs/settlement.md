# 赛后奖金结算操作手册（Python + SQLite HTTP 服务）

本模块在既有定向步行赛后端（赛段签认 / 裁定）之上增加赛后奖金结算：
赛务发布奖金榜 → 财务按榜出付款批次 → 模拟银行分次乱序回执 →
财务登记实收退回 → 当前账户查清“谁补发、谁退回、池里还有多少钱”。

- 零第三方依赖，仅标准库 + 现有 SQLite；入口仍是 `python -m app.main`。
- **所有金额单位为整数“分”**（`10000` = 100.00 元）。名次奖可填 `0`；
  付款行金额与退回金额必须为**正整数**；所有金额不允许浮点/负数/布尔。
- 所有结算写接口必须带 `request_id`（请求编号，字符串）。

---

## 1. 领域模型与不变量

| 对象 | 表 | 要点 |
| --- | --- | --- |
| 结算单 | `settlement` | 开立时固定 `route_name`、`seg_indices`（计奖赛段）、`rank_prizes`（名次→奖金分）、参赛名单 `settlement_participant`；`pool_total = Σ 名次奖` |
| 榜版 | `board_version` / `board_entry` / `board_exclusion` | 每次 `POST .../boards` 生成一版不可变快照；同一结算仅最新版 `active`，旧版 `superseded` |
| 付款批次 | `payment_batch` | 按某个 `board_id` 提交；出单后榜版/收款人/金额固定 |
| 付款行 | `payment_line` | 每行全局独立编号 `PL000001`…；状态 `pending → paid | rejected` |
| 银行回执 | `bank_receipt` | 每次上报留原记录；终态重报同结果记 `duplicate=1` |
| 退回 | `refund` | 单号 `RF000001`…；必须引用一条 `paid` 行，可分次 |
| 幂等台账 | `write_request` | `(scope, request_id)` 唯一，存请求哈希与原响应 |
| 发号器 | `app_sequence` | 批次/行/退回/结算单号在事务内递增 |

**榜内名次计算**（发布时一次性快照）：

1. 名单内每名选手，读取 `certification` 中指定赛段的**现行签认**；
   指定赛段全部存在且 `status='confirmed'` 且 `duration` 非空才入榜，
   否则进入 `excluded` 并记录各赛段状态快照。
2. `total_seconds = Σ 指定赛段 duration`，升序排序。
3. 同总秒数并列，占用**连续名次**（如两人最快则占第 1、2 名，下一人为第 3 名）。
4. 并列组奖金 = 所占用名次的 `rank_prizes` 之和（未配置的名次按 0）。
5. 组内平分：`base = group_prize // group_size`，余分 `remainder` 按
   **pid 升序**的前 `remainder` 名各加 1 分（每人至多 1 分）。
6. 每条 `board_entry.basis` 保存 `[{seg_index,status,duration,route_version,
   evidence_fp,cert_updated_at}]`，配合 `alloc_detail` 可原样复算该榜。

**资金不变量**（新批次提交时在同一事务内校验，任一违反整批拒绝）：

- 选手级：`本批该选手合计 + 已有在途(pending) + 实付净额(paid−refund) ≤ 当前榜应得`
- 全场级：`本批总额 + Σ在途 + Σ实付净额 ≤ pool_total`
- 退回单笔 ≤ 引用行的 `amount − 该行已退`；且 ≤ 该收款人
  `max(0, 实付净额 − 当前榜应得)`。
- 回执只报**整行**结果；`pending` 行可转 `paid/rejected`；终态不可改报相反结果。
  `paid` 计入实付净额；`rejected` 释放该行占用。
- 未决付款（pending）不算实收；未登记的“待收退回”不腾出奖金池。

> 榜版有效性：新批次只能引用**当前 active（最新发布）**榜版。
> 旧榜可永久查回，旧榜已出的批次/行不受改榜影响，继续收回执。

---

## 2. HTTP 接口

服务启动（沿用现有入口）：

```bash
PYTHONPATH=. python3 -m app.main /path/to/event.db 127.0.0.1 8080
# 健康检查
curl -s http://127.0.0.1:8080/api/health
```

写接口统一：`Content-Type: application/json`，体含 `"request_id": "..."`
（也可用 `X-Request-Id` 头，体字段优先）。成功返回 `200` 与业务 JSON；
错误返回结构化 `{"error": <code>, "message": ..., "details": ...}`：

| 状态 | 典型 code | 含义 |
| --- | --- | --- |
| 400 | `bad_request` / `invalid_amount` / `batch_rejected` / `refund_exceeds_*` / `board...` 校验 | 请求或业务规则不通过（`details.violations` 给出逐项原因） |
| 404 | `settlement_not_found` / `board_not_found` / `line_not_found` / `participant_not_found` / `route_not_found` | 资源不存在 |
| 409 | `request_id_conflict` / `board_not_active` / `receipt_result_conflict` | 幂等号改内容、引用已替代榜版、终态行改报相反结果 |

### 2.1 开立结算

`POST /api/settlements`

```json
{
  "request_id": "stl-create-001",
  "name": "2026 冬季定向赛",
  "route_name": "R1",
  "segments": [1, 2],
  "rank_prizes": [10000, 6000, 3000],
  "participants": ["甲-旧冠军", "乙-并列", 12, "丙-并列"]
}
```

- `segments`：纳入计奖的赛段序号（从 1 起），必须是该路线实际切出的赛段；
- `rank_prizes`：数组（下标 i 对应名次 i+1）或对象 `{"1":10000,"2":6000}`；
  全部非负整数分；数组长度之外/对象缺失的名次按 0；
- `participants`：pid（整数或数字字符串）或报名姓名，非空，按出现顺序固定名单、去重。

返回结算视图（含 `settlement_id`、`code=STL0001`、`pool_total`、`roster`）。

### 2.2 发布榜版（赛务）

`POST /api/settlements/{sid}/boards`

```json
{ "request_id": "board-publish-001" }
```

返回完整榜：`board_id`、`version_no`、`status`、`rankings[]`
（`pid/name/rank/rank_end/occupied_ranks/group_size/total_seconds/
rank_prize_total/base_amount/remainder/remainder_bonus/amount/allocation/basis`）、
`excluded[]`、`allocated_total`、`unallocated_total`。

> 赛段签认在裁定后可能变为 `suspended`（证据变化首次裁定按既有规则中止并
> 保留旧版）。要让新成绩入榜，需按赛务流程再次裁定使该赛段回到
> `confirmed`，然后**再次发布**；发布之前当前榜权益不变。

### 2.3 查榜

```bash
GET /api/settlements                     # 结算列表
GET /api/settlements/{sid}               # 配置 + 当前榜指针
GET /api/settlements/{sid}/boards        # 全部榜版（版本号/状态/分配额）
GET /api/settlements/{sid}/boards/{bid}  # 历史榜原样查回（名次/金额/依据快照）
```

### 2.4 提交付款批次（财务）

`POST /api/settlements/{sid}/batches`

```json
{
  "request_id": "batch-001",
  "board_id": 1,
  "lines": [
    {"participant": "甲-旧冠军", "amount": 10000},
    {"participant": 2, "amount": 4500}
  ]
}
```

- `board_id` 必须是该结算当前 active 榜；`lines` 非空，每行金额为正整数分，
  收款人必须在固定名单内（同人多行在批次内合并校验）。
- 成功返回批次视图：`batch_no=B0001`、`total_amount`、`lines[]`
  （`line_no=PL000001`、`seq`、`pid/name`、`amount`、`board_id`、
  `status=pending`，以及后续回执/退回）。
- 失败 `400 batch_rejected`，`details.violations` 为全部违规项
  （`participant_over_entitlement` / `pool_exceeded`），**库中不留批次与行**。

### 2.5 银行回执（本地模拟银行引用行号）

`POST /api/bank-receipts`

```json
{ "request_id": "rcpt-001", "line_no": "PL000001",
  "result": "paid", "bank_ref": "BANK-2026-0001" }
```

`result` 仅 `paid`（整行到账）或 `rejected`（整行拒付）。可分次、乱序上报。
返回 `{line_no,status,action: transitioned|replayed_same_result,duplicate,...}`。
同一 `request_id` 重放取原响应；新请求号重报同一终态结果留 `duplicate=1`
回执记录；改报相反结果 `409 receipt_result_conflict`。

### 2.6 登记实收退回（财务）

`POST /api/refunds`

```json
{ "request_id": "refund-001", "line_no": "PL000001",
  "amount": 3666, "reason": "改榜后多付退回" }
```

必须引用 `paid` 行；金额为正且同时满足行剩余与收款人可追收超额上限
（超限分别返回 `refund_exceeds_line_remaining` /
`refund_exceeds_recoverable_excess`）。返回 `refund_no=RF000001` 等。
退回可对同一行分次登记。

### 2.7 当前结算查询（财务对账）

`GET /api/settlements/{sid}/accounts`

```json
{
  "settlement_id": 1, "current_board_id": 2, "current_version_no": 2,
  "pool": {"total": 19000, "in_flight": 0, "paid_gross": 14500,
           "refunded": 3666, "net_paid": 10834, "available": 8166},
  "accounts": [
    {"pid": 1, "name": "甲-旧冠军", "entitlement": 6334, "in_flight": 0,
     "paid_gross": 10000, "refunded": 3666, "net_paid": 6334,
     "still_payable": 0, "recoverable_excess": 0, "on_board_current": true}
  ]
}
```

字段含义：

- `entitlement` 当前榜应得（未进当前榜为 0）；
- `in_flight` 在途（pending 行金额合计）；
- `net_paid` 实付净额 = 已到账 − 已登记退回；
- `still_payable = max(0, 应得 − 净额 − 在途)`：扣除在途后尚需付款；
- `recoverable_excess = max(0, 净额 − 应得)`：现在可追收的实付超额；
- `pool.available = 池总额 − Σ在途 − Σ实付净额`：现在还能付的钱。

### 2.8 历史与明细查询

```bash
GET /api/settlements/{sid}/batches      # 全部批次 + 每行回执/退回
GET /api/settlements/{sid}/refunds      # 全部退回原记录
GET /api/payment-lines/PL000001         # 单行：状态、回执历史、退回历史与剩余可退
GET /api/state                           # 全量快照（含所有结算表）
```

---

## 3. 推荐操作流程（改榜应对）

1. **开赛与签认**：沿用 `/api/controls|routes|diversions|devices|calibrations|
   receipts|adjudicate` 完成成绩签认（见根目录 `README.md`）。
2. **开立结算**：固定名单、计奖赛段、名次奖金；记录 `sid`。
3. **发布 v1**：赛务发布，财务 `GET .../boards/{bid}` 留存榜版。
4. **按 v1 出批次**：批次金额可小于应得（分期），提交时校验上限；
   记录每个 `PL######` 行号交模拟/真实银行。
5. **收回执**：银行按行号报 paid/rejected，可乱序、可重复同结果。
6. **改榜**：赛段证据变化并重新裁定/确认后，赛务发布 v2。
   旧批次行不受影响，未到账的继续等回执；到账后可能形成超额。
7. **对账**：`GET .../accounts` 看三类人：
   - `still_payable>0`：新榜应得未付清 → 按 **v2（active）** 出新批次补发；
   - `recoverable_excess>0`：旧榜多付且已到账 → 收到退回后 `POST /api/refunds`；
   - 有 `in_flight`：等待银行结果；拒付会释放额度，到账计入净额。
8. **补发与退回的先后**：退回登记会降低 `net_paid`、释放池额度；
   不能用“待收退回”预估额度。补发批次仍受选手级与池级双上限约束。
9. **收尾核对**：终态 `accounts` 中人人 `still_payable=0` 且
   `recoverable_excess=0`、`pool.available=0`（若有未设奖金的未分配名次，
   池可能留有无人应得的余额，属正常）。

---

## 4. 并发、幂等与重启

- 所有结算写操作与既有裁定/签认写操作共用 `Api.global_lock`（可重入 RLock），
  数据库为 WAL + 单连接；每次结算写在**一个事务**内完成业务写入与
  `write_request` 台账，成功统一提交，异常回滚。因此发布、送付、记回执、
  收退回的并发执行等价于某个完整串行顺序；失败不会留下半批或余额变化。
- `request_id` 幂等：同 `(接口作用域, request_id)` + 同请求体哈希 →
  直接返回首次响应（含原批次号/行号）；同号不同体 → `409 request_id_conflict`。
  建议调用方为每个“业务动作”生成稳定请求号（如 `batch-2026-12-06-01`），
  网络超时重试用同一号与同一报文。
- 所有状态在 SQLite 文件中；进程重启后 `pending` 行、未完结回执与全部
  历史记录原样保留，可继续上报回执/退回/提交新批次。

---

## 5. 可复跑样例与测试

```bash
# 规格测试（8 组：并列余分、未设奖金、历史不可变、校验、完整闭环+重启、
#           旧收款人跌榜追回、并发串行、真实 HTTP 状态码）
python3 -I scripts/settlement_tests.py

# 进程内叙事演示（打印完整改榜-到账-退回-补发闭环）
python3 -I scripts/settlement_demo.py

# HTTP/curl 端到端：脚本自启服务(默认 127.0.0.1:8091，库 /tmp/settlement_http_replay.db)，
# 自动跑完全部断言并在中途重启服务验证持久化
bash scripts/settlement_http_replay.sh

# 对接已运行的服务（跳过脚本内重启段）
PYTHONPATH=. python3 -m app.main /tmp/event.db 127.0.0.1 8080 &
BASE=http://127.0.0.1:8080 bash scripts/settlement_http_replay.sh
```

样例数值闭环（`scripts/settlement_http_replay.sh` 与
`scripts/settlement_demo.py` 同一剧本）：

| 选手 | v1 总秒/名次/应得 | v2 总秒/名次/应得 | 资金轨迹（分） |
| --- | --- | --- | --- |
| 甲-旧冠军 | 800 / 1 / 10000 | 950 / 并列 1-3 / 6334（余分+1） | B1 行 PL1 10000，**改榜后到账**；退回 3666（RF1 引用 PL1）→ 净额 6334 结清 |
| 乙-并列 | 950 / 并列 2-3 / 4500 | 950 / 并列 1-3 / 6333 | PL2 4500 改榜前到账；B2 补发 PL4 1833 → 6333 结清 |
| 丙-并列 | 950 / 并列 2-3 / 4500 | 950 / 并列 1-3 / 6333 | PL3 4500 拒付释放；B2 补发 PL5 6333 到账 → 6333 结清 |
| 丁-末位 | 960 / 4 / 0（名次4未设奖） | 960 / 4 / 0 | 无付款 |

奖金池 19000；终态实付净额合计 19000、池可用 0。
