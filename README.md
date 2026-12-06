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
```

## 目录

```
app/db.py            SQLite schema 与连接（WAL，外键开启）
app/timing.py        整数差分约束求解器（Bellman-Ford 求上下界/可行性/见证）
app/adjudication.py  到访合并、顺序匹配 DFS、改道路由分支、成绩确认与中止裁定
app/server.py        http.server 入口、全局裁定锁、REST 接口
app/main.py          命令行启动
scripts/demo.py      六场景可重放样例
scripts/spec_tests.py 规格专项测试
scripts/http_replay.sh curl 重放样例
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

## 并发模型

所有写操作与裁定在 `Api.global_lock` 内串行；SQLite 开 WAL 允许并发读。
因此补证与确认并发时，按同一套裁定规则产生确定结果（见并发压力测试）。

## 整数性与无界变量

- 全程整数运算，无浮点；漂移边权向下取整，保证绝不超过允许漂移率。
- Bellman-Ford 以零锚点 0 为源、INF 初值；不可达变量上下界为 `null`，
  表示该方向无有限界。
