# 接驳联程订位操作手册（Python + SQLite HTTP 服务，零第三方依赖）

在既有定向步行赛后端（检查点 / 选手 / 赛段签认、赛后奖金结算）之上，新增
**分批搭车离场的接驳联程订位**：每场接驳登记班车与停靠时刻，以组为单位
预订直达或一次换乘行程并按相邻段占座；前车晚点 / 报站变化导致余程断开时，
调度员可查询每组“接下来在哪站坐哪辆车”，系统在同一办理顺序内为断开的组
恢复座位，已在车上的组保留到原下车站的座位，找不到余程的组显示**待安置**。

- 服务入口不变：`PYTHONPATH=. python3 -m app.main /path/to/event.db 127.0.0.1 8080`
- 时间全部为整数“整场相对分钟”（开立时刻为 0）；容量按
  **班车相邻停靠点之间的段**单独计算。
- 所有写接口必须带 `request_id`（字符串；也可用 `X-Request-Id` 头，
  体字段优先）。同 `(scope, request_id)` 同内容重放取原响应，同号改内容 409；
  写操作与幂等台账在全局锁 + 单事务内提交，业务失败整体回滚，
  重启后凭同一 SQLite 库继续办理。
- 可复跑示例：`bash scripts/shuttle_http_replay.sh`（自起服务 + 中途重启 +
  80 余条断言）；规格测试：`python3 -I scripts/shuttle_tests.py`（36 组断言，
  含进程内重启、并发、真实 HTTP 与最大规模性能）。

---

## 1. 领域模型与不变量

| 对象 | 表 | 要点 |
| --- | --- | --- |
| 接驳场 | `shuttle_event` | `transfer_minutes` 本场同点换乘预留**正整数分钟**；`clock_minute` 整场办理顺序的实际分钟水位（不倒退，即“当前分钟”） |
| 班车 | `shuttle_bus` | 每场最多 **12** 班；`bus_no` 场内唯一编号；`seats` 正整数座位数；`ord` 登记顺序 |
| 停靠点 | `shuttle_stop` | 每班 **2..6** 站，`position` 从 1 按行驶顺序；`control_id` 必须是已有 `control.kind='checkpoint'`；`UNIQUE(bus,control)` 保证同班不重复停靠同一点；`est_minute` 预计、`actual_minute` 报站实际（未报为 NULL）、`report_seq` 办理序号 |
| 组 | `shuttle_group` | 以组为单位：`code` 场内唯一、`size` 整组人数、起终点检查点、`earliest` 最早可上车、`latest` 最迟到达、`ord` 原订位顺序（恢复 tie-break）；`lifecycle ∈ active/arrived/unplaced`；同时未到终点的组最多 **12** |
| 预订 | `shuttle_booking` | `booking_no` 全局唯一 `SB000001…`；`kind=initial` 初次订位 / `recovery` 恢复安置（带 `recovery_seq` 与 `trigger/reason`） |
| 行程腿 | `shuttle_leg` | 一条腿 = 某班车 `board_position → alight_position`；覆盖其间每个相邻段，每段按 `size` 占座；状态机 `planned → onboard → alighted`，或 `planned → missed / released` |
| 办理日志 | `shuttle_op` | 每场 `seq` 从 1 连续；每次成功写操作一条，`detail_json` 保存响应与恢复决策快照，可按完整办理顺序解释 |
| 幂等台账 | `write_request` | 与结算共用；`(scope, request_id)` 唯一 |

**段占用**：腿 `(bus, i, j)`（`i<j`，站序号）对段 `(bus, seg)`，
`seg ∈ [i, j-1]`（段 `seg` 连接第 `seg` 与第 `seg+1` 站）各占 `size` 座。
容量视图的 `occupied/remaining` 只统计 `status IN ('planned','onboard')`
的腿——**成功订位即占座**；`alighted/missed/released` 立即退出占用计算。

**状态机语义**：

- `planned`：已订未上车，占座；
- `onboard`：上车站报站且该预订在“整组实到上车”名单中，继续占座到原下车站；
- `alighted`：原下车站报站时视为下车，释放本腿全部段占用；
- `missed`：上车站报站但该预订不在实到名单（整组未到），释放未乘座位；
- `released`：时刻/报站变化导致余程断开，恢复时释放的未乘腿。

---

## 2. 选路与恢复规则（与任务规格逐条对应）

### 2.1 可行行程枚举

对一个组的余程起点 `O` 与时间下界 `L`（见 2.3），枚举：

1. **直达**：某班 `B` 在 `O` 有站 `i`，在终点 `D` 有站 `j>i`；
2. **一次换乘**（仅当全程已用班数为 0 时可枚举 2 腿）：
   腿 1 `B1: O(i) → M(j)`，腿 2 `B2: M(k) → D(l)`，`B1≠B2`，
   `M` 为同一检查点；换乘时间约束
   `est(B2,M,k) ≥ est(B1,M,j) + transfer_minutes`。

通用约束：

- 每个**新上车站**必须“尚未报站（`actual_minute IS NULL`）且
  预计分钟 `est_minute ≥ clock_minute`”；
- 首腿上车分钟 ≥ 时间下界 `L`；
- 末腿预计到达分钟 ≤ 组 `latest`；
- 全程腿数 ≤ `2 − 已乘/在乘班数`，且不重用已乘/在乘班车
  （“已经乘过或正在乘坐的车也计入最多两班车的限制”）；
- 每一段容量：`已有占用 + 本组 size ≤ seats`。

候选排序键（初次订位与恢复内每组选路一致）：

```
(预计到达终点分钟,
  腿1: (班号排序键, 上车站序号, 下车站序号),
  [腿2: (班号排序键, 上车站序号, 下车站序号)])
```

班号排序键：纯数字编号按数值（`"2" < "10"`），否则按字符串序。
**初次订位**在按此键排序的候选中取第一个容量可行者；
没有任何（时间 + 容量）可行行程时返回 `409 no_feasible_itinerary`，
整请求回滚（不建组、不建单）。

### 2.2 时刻与报站

- `POST .../estimates`：调度员批量更新**尚未报站**站点的预计时刻；
  可跨班车；同一班车受影响后，所有站的有效分钟
  （已报站取 `actual_minute`，未报取新 `est_minute`）必须**严格递增**，
  否则 400 且整批回滚。
- `POST .../reports`：班车**依序报站**——目标必须是本班第一个未报站，
  否则 `reports_must_be_sequential`。报文：
  ```json
  {"request_id":"...", "bus_no":"1", "stop":"CP_T",
   "actual_minute":25,
   "boarded":["SB000001","SB000002"],
   "updates":[{"stop":"CP_E","minute":42}]}
  ```
  - `stop` 可为站序号（整数/数字串）或检查点 code；
  - `actual_minute ≥ event.clock_minute`，否则
    `409 actual_minute_rewind`（整场办理顺序实际分钟不倒退），通过后推进水位；
  - `boarded` 是本站**整组实到上车的预订编号**（`SB…` 或数字 id）；
    每个编号必须匹配“该预订在本班本站的 `planned` 上车腿”，
    重复编号或不匹配一律 `400 boarded_booking_mismatch`，整报回滚；
  - 报站可附带本车**后续站**的预计更新，与实际时刻一起做严格递增校验；
  - 处理顺序：校验 → 应用内联时刻 → 落报站/推进时钟 →
    名单腿转 `onboard`（记实际上车分钟）→ 本站在乘腿转 `alighted`
    （记实际下车分钟）→ 本站 `planned` 但不在名单的腿转 `missed` →
    运行恢复扫查 → 写一条 `report` 办理日志（响应内含完整恢复摘要）。

### 2.3 恢复扫查（每次时刻更新 / 报站 / 新班车登记后在同一事务内运行）

对每个未到终点的组，按其腿链实况分类：

| 组的当前实况 | 余程起点与时间下界 | 处理 |
| --- | --- | --- |
| 有在乘腿，且其原下车站 = 组终点 | — | **继续乘坐**，即使预计晚到（`riding_final_leg_to_destination`），座位全保留 |
| 有在乘腿，原下车站 `P≠终点` | `P`；`L = 该站当前预计分钟 + transfer` | 检查原订后续腿是否仍满足接续/递增/期限/上车资格；可行则保留；否则释放断开的未乘腿，进入重分配 |
| 已下车（有 `alighted` 腿） | 最后实际下车站；`L = 实际下车分钟 + transfer` | 同上校验后续腿；断开则释放并重分配 |
| 从未上过车 | 原起点；`L = earliest` | 校验整条原计划链（含换乘间隔与每站上車资格）；断裂则释放全部未乘腿并重分配 |
| 无任何活腿（此前待安置） | 原起点；`L = earliest` | 直接重新找车（“之前未能安置的组一起考虑”） |

已乘/在乘班车计入两班上限；被释放/漏乘的未乘车不计。
**已乘坐路段按实际记账，在乘组保有到原下车站的全部座位；
其余仍可兑现的整组预订原样保留**（其腿作为容量基线，不参与重分配）。

### 2.4 恢复分配的确定性字典序优化

候选组按 `shuttle_group.ord`（原订位顺序）排列，分配器精确实现：

1. **最大化可在期限内到达的组数 `K`**：容量约束下的分支限界 DFS
   （MRV 组序 + 上界剪枝）求最大安置数；
2. 按 `ord` 逐组做字典序贪心：只要存在与已固定前缀相容且能凑齐 `K`
   的方案，就安置本组（较早预订优先）；
3. 本组在排序候选中取**第一个仍能完成 `K` 组**的行程
   （预计更早到达 → 班号 → 上下车站序号）；
4. 仍无法安置的组置 `lifecycle='unplaced'`（查询显示**待安置**），
   其断开的未乘座位已释放；下一次任何时刻/报站/班车登记变化都会重新纳入。

恢复成功的组生成 `kind='recovery'` 的新预订（只含余程腿；
在乘组的原在乘腿仍挂在原预订上继续占座），响应与 `shuttle_op.detail`
记录 `placed/unplaced/retained` 及新预订号。

---

## 3. HTTP 接口

基址 `http://127.0.0.1:8080`；写接口均需 `request_id`。错误体统一为
`{"error": <code>, "message": ..., "details": ...}`，状态码：

| 状态 | 典型 code |
| --- | --- |
| 400 | `request_id_required`、`bad_request` 系校验、`minutes_not_strictly_increasing`、`reports_must_be_sequential`、`boarded_booking_mismatch`、`active_group_limit`、`bus_limit_reached`、`bus_stop_limit`、`stop_must_be_checkpoint`、`duplicate_stop_control` |
| 404 | `shuttle_event_not_found`、`bus_not_found`、`stop_not_found`、`control_not_found`、`group_not_found`、`booking_not_found` |
| 409 | `request_id_conflict`、`shuttle_event_code_exists`、`bus_no_exists`、`stop_already_reported`、`actual_minute_rewind`、`no_feasible_itinerary` |

### 3.1 开立场次

`POST /api/shuttles`

```json
{"request_id":"sh-open","name":"定向步行赛接驳","transfer_minutes":5}
```

→ `200 {"event_id":1,"code":"SH0001","transfer_minutes":5,"clock_minute":0,
"limits":{"max_buses":12,"max_stops_per_bus":6,"max_active_groups":12}}`

### 3.2 登记班车

`POST /api/shuttles/{sid}/buses`

```json
{
  "request_id": "sh-bus-1",
  "bus_no": "1",
  "seats": 6,
  "stops": [
    {"control_code": "CP_S", "minute": 0},
    {"control_code": "CP_T", "minute": 10}
  ]
}
```

`stops` 按行驶顺序，分钟严格递增；返回 `bus`（含 `stops` 与每段
`capacity/occupied/remaining`）与 `recovery`（登记新车会触发待安置组重估）。

### 3.3 组订位

`POST /api/shuttles/{sid}/bookings`

```json
{
  "request_id": "sh-bk-g1",
  "group": "G1",
  "size": 4,
  "origin": "CP_S",
  "destination": "CP_E",
  "earliest": 0,
  "latest": 60
}
```

→ `200 {"booking": {booking_no:"SB000001", kind:"initial", group_code:"G1",
legs:[{bus_no:"1", board:{control_code:"CP_S",position:1,minute:0},
alight:{control_code:"CP_T",position:2,minute:10}, status:"planned", ...},
{bus_no:"2", ... CP_T@15 → CP_E@25}], arrival_minute:25},
"selection":{...}}`

无可行行程 → `409 no_feasible_itinerary`，`details` 给出时间可行候选数与
容量阻塞明细。同一场 `group` code 不可重复初订（余程改订由恢复流程产生）。

### 3.4 更新预计时刻

`POST /api/shuttles/{sid}/estimates`

```json
{"request_id":"sh-delay","updates":[
  {"bus_no":"1","stop":"CP_T","minute":25}]}
```

`stop` 可用站序号或检查点 code；只能改未报站。返回 `updated` 与
`recovery`（`placed/unplaced/retained/summary`）。

### 3.5 班车报站

`POST /api/shuttles/{sid}/reports`（报文见 2.2）。返回 `stop/clock_minute/
boarded/alighted/missed_boarding/recovery`，每个条目带 `booking_no/group_code`。

### 3.6 查询（调度员视图）

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/shuttles` | 场次列表 + 各班/组/预订计数与 arrived/unplaced 统计 |
| GET | `/api/shuttles/{sid}` | 全场快照：事件配置、各班段容量、各组视图、全部预订、办理日志 |
| GET | `/api/shuttles/{sid}/buses` | 班车与停靠点（预计/实际/报站状态）+ 各段剩余座位 |
| GET | `/api/shuttles/{sid}/capacity` | **各班各段剩余座位**与每段占用者明细（预订号/组/人数/腿状态） |
| GET | `/api/shuttles/{sid}/groups` | 每组 `state` 与已乘/在乘/后续订位/待安置 |
| GET | `/api/shuttles/{sid}/groups/{gid或code}` | 单组完整视图（`next_ride` = 接下来在哪站坐哪辆车） |
| GET | `/api/shuttles/{sid}/bookings` | 全部预订及腿明细 |
| GET | `/api/shuttles/{sid}/bookings/{SB…}` | 单个预订 |
| GET | `/api/shuttles/{sid}/ops` | 按 `seq` 的完整办理顺序日志（含每次恢复决策） |

组视图关键字段：

- `state`: `arrived / onboard / booked / unplaced / active`；
- `current`: 在乘（车、前往下车站、预计下车分钟）或已下车位置；
- `next_ride`: `{booking_no, bus_no, board_stop{code,position,minute},
  alight_stop, board_minute}`——调度员据此回答“每组接下来在哪站坐哪辆车”；
- `ridden_legs / on_board_legs / upcoming_legs / released_or_missed_legs`：
  已乘、在乘、后续订位、释放/漏乘腿（含预订号与班车号）；
- `bookings`：该组全部初单与恢复单的完整行程。

全局只读快照 `GET /api/state` 也已包含全部 `shuttle_*` 表。

---

## 4. 可复跑示例（任务指定叙事）

`scripts/shuttle_http_replay.sh` 用 curl + jq 走完整 HTTP 链路（默认自启
`127.0.0.1:8092`，库 `/tmp/shuttle_http_replay.db`，中途 kill 并重启同库）：

```bash
# 自起服务 + 重启断言（约 10 秒）
bash scripts/shuttle_http_replay.sh

# 或对接已运行的服务（跳过脚本内重启段）
BASE=http://127.0.0.1:8080 bash scripts/shuttle_http_replay.sh
```

叙事数值（与 `scripts/shuttle_tests.py::test_narrative_delay_recovery_retention`
一致）：

| 班车 | 座位 | 停靠（分钟） |
| --- | --- | --- |
| `1` | 6 | `CP_S@0 → CP_T@10` |
| `2` | 8 | `CP_T@15 → CP_E@25` |
| `3` | 8 | `CP_T@30 → CP_E@40` |
| `4` | 4 | `CP_T@35 → CP_E@45` |

1. G1 4 人、G2 2 人，`S→E`，最早 0 / 最迟 60；初单选
   `B1 S→T + B2 T→E`（到达 25；换乘 `10+5=15` 恰接 B2@15），
   单号 `SB000001/SB000002`；B1 段占 6/6、B2 段占 6/8。
2. B1 `CP_S` 实际 0 报站，名单 `[SB000001,SB000002]` → 两组在乘。
3. 延误更新 `B1 CP_T: 10 → 25`：接续要求 `25+5=30 > B2@15`，
   原 B2 腿释放；恢复按序为两组选 B3 `CP_T@30 → CP_E@40`
   （`SB000003/SB000004`），B3 段占 6/8。
4. **座位保留对账**（脚本第 6 段断言）：此刻 `GET /capacity` 中
   B1 `S→T` 段仍 `occupied=6 remaining=0`，occupants 为
   `SB000001/SB000002` 且 `leg_status=onboard`；B2 段 `occupied=0`；
   B3 段 `occupied=6`。组查询显示 G1 在乘 B1（预计 T 下车 25）、
   下一程 `SB000003/B3`、旧 `SB000001` 的 B2 腿 `released`。
5. 负例与幂等：错配报站 400 回滚（时钟仍 0、T 站仍未报）；
   B3 E 改成 5 破坏递增 400 回滚（E 仍 40）；99 人单 409 且组不入库；
   同 `request_id` 改内容 409；延误更新同号重放返回同一批新单号。
6. **重启服务**（同 DB）：G1 仍在乘 B1、后续仍是 SB000003/B3、
   B1 段占用 6——持久化与办理顺序完整。
7. 重启后 B1 `CP_T` 实际 25 报站（名单空）→ 两组在原下车站下车，
   B1 段此刻才释放为 `0/6`；B3 余程 6 座保留（接续 `25+5=30` 恰合）。
8. B3 `CP_T` 实际 30 报站，名单 `[SB000003,SB000004]`，
   内联更新 `CP_E 40→42`；B3 `CP_E` 实际 42 报站 → 两组 `arrived`，
   全场段占用清零；`/ops` 恰 12 条且 `seq=1..12` 连续。

进程内规格测试（不依赖 shell/curl）：

```bash
python3 -I scripts/shuttle_tests.py
```

覆盖：校验与上限、选路 tie-break、段容量、核心叙事与座位保留、
报站原子回滚/漏乘、恢复字典序优化白盒、待安置组被新班车救回、
12 组上限、重启续办、10 并发订位不超卖、真实 HTTP 路由、
12 班×6 站×12 组数百候选的恢复性能（实测约 0.02s）。

---

## 5. 并发、一致性与重启

- 所有写操作在 `Api.global_lock`（可重入）内串行；SQLite WAL + 外键开启。
- 写接口经 `Api.settlement_write`（与结算共用）：先查 `write_request`
  幂等台账 → 执行业务（本模块方法不自行 commit）→ 同事务写台账并提交；
  任何异常回滚，因此“时刻更新、订位、报站与受影响座位调整”要么整体生效、
  要么保留原结果。
- 容量不是独立计数表，而是由 `planned/onboard` 腿按段展开派生，
  不存在计数漂移；恢复分配在同一连接内先释放断链腿、再以派生占用为基线
  做容量检查与分配，最后插入恢复单，事务提交后查询即可见一个完整办理顺序。
- 服务重启只是重新打开同一个 SQLite 文件并重建 `Api/ShuttleService`；
  幂等台账、全部班车/腿/日志均在库中，带原 `request_id` 的重放仍取原响应，
  新请求从最后一条 `shuttle_op.seq` 继续编号。
