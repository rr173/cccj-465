# 定向步行赛后端（Python + SQLite，零第三方依赖）

合并线下打卡证据、求解设备整数授时约束、按检查点顺序匹配到访、处理遮雨改道
的双路线版本，并对赛段成绩进行签认 / 中止管理。

## 运行

```bash
# 启动 HTTP 服务（默认 127.0.0.1:8080）
PYTHONPATH=. python3 -m app.main /path/to/event.db 0.0.0.0 8080

# 进程内可重放样例（六个场景，临时库）
python3 -I scripts/demo.py

# 规格专项测试（漂移率、替换权限、接收时刻无关性、共用检查点等）
python3 -I scripts/spec_tests.py

# HTTP 端到端重放（先启动服务）
BASE=http://127.0.0.1:8080 bash scripts/http_replay.sh

# 赛后奖金结算：规格测试 / 叙事演示 / HTTP 全链路（自起服+重启）
python3 -I scripts/settlement_tests.py
python3 -I scripts/settlement_demo.py
bash scripts/settlement_http_replay.sh

# 接驳联程订位：规格测试（36 断言，含重启/并发/HTTP/最大规模）
python3 -I scripts/shuttle_tests.py
# 接驳 HTTP 可复跑示例（自起服务 + 中途重启，演示延误换车与原车座位保留到下车）
bash scripts/shuttle_http_replay.sh

# 成绩播报 HTTP 可复跑示例（撤回卡在发页/确认之间，两屏按各自进度收敛，含重启与签认中止）
bash scripts/broadcast_http_replay.sh
# 成绩播报协议专项测试（同意编号、作废纠正、分页合并、重启凭据、中止不上屏）
python3 -I scripts/broadcast_tests.py
```

赛后奖金结算的完整规则、HTTP 接口与改榜对账流程见
[`docs/settlement.md`](docs/settlement.md)。核心闭环：开立结算固定名单/赛段/
名次奖金（池=奖金之和）→ 赛务发布带签认依据快照的榜版（并列占连续名次、
平分余分按 pid 升序 +1）→ 财务按有效榜版提交整批校验的付款批次（每行独立
`PL######` 编号）→ 模拟银行分次乱序报整行到账/拒付 → 财务凭原到账行登记
退回（受行未退额与可追收超额双限）→ `/api/settlements/<sid>/accounts`
给出每人应得/在途/实付净额/尚需补发/可追收超额与奖金池实际可用额。
所有写操作带 `request_id` 幂等编号，全局锁 + 单事务保证并发等价于某一完整
顺序、失败不留半截数据，重启后可继续办理。样例演示了旧榜在途款改榜后到账、
退回 3666 分入账后给新赢家补发 8166 分、最终 19000 分池全额结清。

接驳联程订位的完整规则与 HTTP 手册见 [`docs/shuttle.md`](docs/shuttle.md)。
核心闭环：开立接驳场（规定正整数换乘分钟）→ 登记 ≤12 班班车（唯一编号、
座位数、≤6 个已有检查点顺序停靠与严格递增预计分钟，同班不重复停点）→
以组为单位订位（人数/起终点/最早可上车/最迟到达，直达或一次换乘，
按相邻段逐段整组占座，选预计最早到达、再按班号与站序决胜）→
调度员更新未报站预计时刻、班车依序报站（实际分钟整场不倒退、名单为实到
上车依据）→ 时刻/报站变化触发恢复：在乘组保留到原下车站的座位，只给余程
断开组与此前待安置组按“最多安置数 → 原订位顺序 → 行程键”的精确字典序
重新找车，找不到显示待安置并释放未乘座位。样例 `shuttle_http_replay.sh`
演示 G1/G2 已上 B1 后前车延误，原 B2 断连、恢复改订 B3，而 B1 的 6 个座位
一直保留到 B1 换乘站实际报站下车；脚本含真实重启与 80 余条断言。

成绩播报的完整规则与 HTTP 手册见 [`docs/broadcast.md`](docs/broadcast.md)。
核心闭环：赛务开通播报并绑定已有路线/赛段 → 按选手登记公开展示名与同意
（每次从未公开转为同意取得稳定的新 `PB######` 播报编号，撤回后再同意换号）
→ 为每块空白计时屏签发独立凭据和每页行数上限 → 屏端凭凭据领取按公开键
覆盖/删除的单调页，整页应用后确认；未确认页仍现行则重取同页，操作过时时
旧页作废并由更大页号的纠正页抵消影响（即使旧页从未确认）→ 已确认画面
继续求差量、同键多次变动合并、分页期间的签认/同意变化不漏键 → 撤回或
签认中止只向曾领取该行的屏幕发删除，`suspended` 保留的旧秒数绝不上屏；
服务重启后原凭据和页进度可继续。`scripts/broadcast_http_replay.sh` 演示
Alina 撤回恰好卡在慢屏发页与确认之间，慢屏（1 行/页）只纠正领到的 A1，
快屏（2 行/页）删除 A1/A2 后追完其余行，第三块未领取屏直接得到当前画面；
脚本还真实重启并把 Bruno 两赛段裁定中止，验证旧秒数留赛务侧、三屏删除收敛。

## 目录

```
app/db.py            SQLite schema 与连接（WAL，外键开启；含结算/接驳全部表）
app/timing.py        整数差分约束求解器（Bellman-Ford 求上下界/可行性/见证）
app/adjudication.py  到访合并、顺序匹配 DFS、改道路由分支、成绩确认与中止裁定
app/settlement.py    赛后奖金结算：榜版排名/平分余分、批次校验、回执、退回、账户
app/shuttle.py       接驳联程订位：班车/段容量选路、报站状态机、延误恢复字典序分配
app/broadcast.py     成绩播报：同意编号、屏幕凭据、单调差量页、作废纠正与整页确认
app/server.py        http.server 入口、全局锁、request_id 幂等、REST 接口
app/main.py          命令行启动
docs/settlement.md   赛后奖金结算操作手册（接口、规则、改榜对账流程、样例数值）
docs/shuttle.md      接驳联程订位手册（选路/报站/恢复规则、HTTP 接口、叙事样例）
docs/broadcast.md    成绩播报手册（公开键、屏端领页/确认、旧页作废纠正、复跑示例）
scripts/demo.py      六场景可重放样例
scripts/spec_tests.py 规格专项测试
scripts/http_replay.sh curl 重放样例
scripts/settlement_tests.py 结算规格测试（8 组，含并发/重启/HTTP）
scripts/settlement_demo.py 结算闭环进程内叙事演示
scripts/settlement_http_replay.sh 结算 HTTP 全链路（自起服+重启断言）
scripts/shuttle_tests.py 接驳规格测试（11 组 36 断言，含恢复优化/并发/重启/HTTP/性能）
scripts/shuttle_http_replay.sh 接驳 HTTP 全链路（自起服+重启，延误换车座位保留叙事）
scripts/broadcast_tests.py 成绩播报专项测试（同意编号/作废纠正/分页合并/重启/中止）
scripts/broadcast_http_replay.sh 成绩播报 HTTP 全链路（撤回卡页间+两屏进度+重启+中止）
```

## 领域规则与实现映射

| 规则 | 实现 |
| --- | --- |
| 真实时间 `t = 本地 l + 偏差 b`，均整数秒 | 差分约束 `t-b=l`（两条 `<=` 边） |
| 校准给偏差整数上下界 | 每个时点变量 `low <= b <= high` |
| 相邻时点偏差变化 `|Δb| <= 漂移率·|Δl|` | 有理漂移率 `num/den`，整数边权 `floor(num·dl/den)` 双向边 |
| 一次真实到访以（选手，到访编号）标识 | `receipt.visit_no` 归并；同编号多设备回执时间相等、地点须一致 |
| 重复上报不产生新到访 | `(participant, source_key)` 唯一，重复返回 `duplicates` |
| 只能向前走、到访不重复消费 | DFS 中到访编号严格递增、`used` 集合保证单次消费 |
| 相邻赛段共用检查点 | 同一 `visit_no` 同时作为上段出口与下段入口 |
| 替代控制点可选 | DFS 对 alternate 给“跳过/匹配”两支，checkpoint 强制匹配 |
| 改道：入口`<T` 且出口`<=T+G` 按旧线，否则新线 | old 加窗口约束；new 按赛段枚举 `入口>=T 或 出口>T+G` 的 2^m 析取 |
| 一个时间解释不能同时挂两版本 | old/new 在独立约束系统中分别试解，互斥 |
| 接收回执时间不参与判定 | `received_at` 仅审计；证据指纹不含它（专项测试验证） |
| 所有完整可行解释同版本同时长才确认 | 汇总全部模板，版本唯一且各模板时长为同一点值才 `confirmed` |
| 不可确认给两种合法解释或矛盾来源 | 返回 `legal_interpretations`（≥2）或 `contradictions` |
| 未核实赛段给成绩可行上下界 | Bellman-Ford 正反向距离求 `duration_low/high` |
| 仅同设备责任人可替换同来源记录 | `replaces` 校验 `device_id` 相同，否则 403；旧记录 `is_current=0` |
| 补证与现有事实同时约束 | 非替换回执全部进入同一差分系统 |
| 结论不变沿用确认；否则三原因中止保留旧版 | `retained/unchanged/confirmed` 与 `suspended:{changed,indeterminate,contradiction}` |

## 三种中止原因

- `changed`：新证据仍给出确定结论，但路线版本或成绩与原签认不同；
- `indeterminate`：存在多个合法解释（或枚举触顶），失去确定性；
- `contradiction`：证据整体矛盾（授时负环、地点冲突、无任何完整合法解释）。

中止时 `certification` 行的 `duration/route_version` 保留旧版结论，
每次裁定写入 `certification_history` 留痕。

## HTTP 入口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| POST | `/api/participants` | 报名 |
| POST | `/api/devices` | 设备授时参数（漂移率 num/den） |
| POST | `/api/calibrations` | 偏差整数上下界校准点 |
| POST | `/api/controls` | 检查点 / 替代控制点 |
| POST | `/api/routes` | 路线版本（old/new）与控制点序列 |
| POST | `/api/diversions` | 改道生效时刻 T 与宽限 G |
| POST | `/api/receipts` | 多设备证据、补证、同来源替换 |
| POST | `/api/adjudicate` | 裁定并写入签认 |
| GET | `/api/verdict?pid=&route_name=` | 只裁定不落库 |
| GET | `/api/certifications?pid=&route_name=` | 签认状态（含中止原因与旧版） |
| GET | `/api/visits?pid=` | 到访合并视图 |
| GET | `/api/state` | 全量只读快照 |

赛后奖金结算接口（写操作均须带 `request_id`，详见 [`docs/settlement.md`](docs/settlement.md)）：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/settlements` | 开立结算（固定名单、赛段、名次奖金；池=奖金和） |
| GET | `/api/settlements` / `/api/settlements/{sid}` | 结算列表 / 配置与当前榜 |
| POST | `/api/settlements/{sid}/boards` | 赛务发布一版奖金榜（快照留档） |
| GET | `/api/settlements/{sid}/boards` / `/boards/{bid}` | 榜版列表 / 历史榜原样查回 |
| GET | `/api/settlements/{sid}/accounts` | 每人应得/在途/净额/尚需补发/可追收 + 池可用 |
| POST | `/api/settlements/{sid}/batches` | 财务按有效榜版提交付款批次（整批校验） |
| GET | `/api/settlements/{sid}/batches` | 批次、行、回执与退回原记录 |
| POST | `/api/bank-receipts` | 模拟银行回执：`{line_no,result:paid\|rejected}` |
| GET | `/api/payment-lines/{line_no}` | 单行回执/退回明细 |
| POST | `/api/refunds` | 登记实收退回（引用原到账行，双上限校验） |
| GET | `/api/settlements/{sid}/refunds` | 退回记录 |

接驳联程订位接口（写操作均须带 `request_id`，详见 [`docs/shuttle.md`](docs/shuttle.md)）：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/shuttles` | 开立接驳场（`transfer_minutes` 正整数换乘预留） |
| GET | `/api/shuttles` / `/api/shuttles/{sid}` | 场次列表 / 全场快照（班车·组·预订·日志） |
| POST | `/api/shuttles/{sid}/buses` | 登记班车（唯一编号、座位数、≤6 个检查点顺序站与严格递增预计分钟） |
| GET | `/api/shuttles/{sid}/buses` | 班车停靠时刻（预计/实际/报站状态） |
| POST | `/api/shuttles/{sid}/estimates` | 更新未报站预计时刻（逐班严格递增校验，触发恢复） |
| POST | `/api/shuttles/{sid}/bookings` | 以组订位（人数/起终点/最早可上车/最迟到达；选最早到达可行联程，无可行 409） |
| GET | `/api/shuttles/{sid}/bookings` / `/bookings/{no}` | 全部预订 / 单预订腿明细 |
| POST | `/api/shuttles/{sid}/reports` | 依序报站：实际分钟 + 整组实到上车预订号，可内联更新后续预计；触发下车/漏乘/恢复 |
| GET | `/api/shuttles/{sid}/groups` / `/groups/{g}` | 各组已乘/在乘/后续订位/待安置与 `next_ride`（接下来在哪站坐哪辆车） |
| GET | `/api/shuttles/{sid}/capacity` | 各班各相邻段剩余座位与占用者明细（已驶过段不可新订） |
| GET | `/api/shuttles/{sid}/ops` | 场内连续 `seq` 的完整办理顺序日志（含每次恢复决策） |

成绩播报接口（完整手册见 [`docs/broadcast.md`](docs/broadcast.md)）：

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/api/broadcasts` | 赛务开通播报（已有路线 + 要展示的赛段） |
| GET | `/api/broadcasts` / `/api/broadcasts/{bid}` | 播报列表 / 配置、同意、屏幕与当前公开行 |
| POST | `/api/broadcasts/{bid}/consents` | 按选手登记公开同意与展示名；连续同意沿用 `PB######` 编号 |
| POST | `/api/broadcasts/{bid}/consents/withdraw` | 撤回选手当前同意 |
| POST | `/api/broadcasts/{bid}/screens` | 为屏幕签发独立凭据与每页行数上限（明文仅返回一次） |
| GET | `/api/broadcasts/{bid}/screens` / `/screens/{sid}` | 屏幕列表 / 页、确认画面与投递键对账 |
| GET | `/api/screens/me` | 屏端凭 Bearer 凭据查页上限、已确认/待确认页号 |
| POST | `/api/screens/claim` | 屏端领取差量页；同 pending 现行则重取同页，过时则发更大页号纠正页 |
| POST | `/api/screens/confirm` | 整页应用后确认 `{page_no}`；重复确认已成功页幂等，void 页 409 |

屏端页操作只有 `{"op":"upsert","key":...,"row":...}` 与
`{"op":"delete","key":...}`；公开键不含 pid、姓名原值、回执或签认依据。

## 并发模型

所有写操作与裁定在 `Api.global_lock` 内串行；SQLite 开 WAL 允许并发读。
因此补证与确认并发时，按同一套裁定规则产生确定结果（见并发压力测试）。
结算写操作还在同一事务内落 `write_request` 幂等台账：同号同内容重放取原结果、
同号改内容 409；业务失败整体回滚，重启后 pending 行可继续办理。
接驳订位的写接口（开立/登记班车/时刻更新/订位/报站）走同一套全局锁、
幂等台账与单事务包装；容量由 `planned/onboard` 腿按相邻段派生，
时刻更新、报站与恢复座位调整在同一事务内一起守住容量，失败保留原结果。
成绩播报的赛务办理、屏端领页和确认也在同一全局锁内按已提交状态串行：
页号、pending 唯一页、作废纠正和已确认画面在同一事务落库，因此撤回与
领页/确认并发时不会重发被撤内容，重启后凭据、页号和确认进度均可接续。

## 整数性与无界变量

- 全程整数运算，无浮点；漂移边权向下取整，保证绝不超过允许漂移率。
- Bellman-Ford 以零锚点 0 为源、INF 初值；不可达变量上下界为 `null`，
  表示该方向无有限界。
