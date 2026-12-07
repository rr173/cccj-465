# 成绩播报与出口计时屏差量页手册

本模块在现有定向步行赛后端上增加“赛务侧配置 + 选手公开同意 + 计时屏凭据
增量同步”闭环。零第三方依赖，持久化在原有 SQLite 数据库中；服务重启后，
屏幕可用原凭据和服务端页进度继续办理。

可复跑端到端示例：

```bash
bash scripts/broadcast_http_replay.sh
# 或对接已运行服务：
BASE=http://127.0.0.1:8080 bash scripts/broadcast_http_replay.sh
```

示例会搭建三名选手、一条双版本路线和两段赛段，演示：

- 撤回同意发生在屏幕已领页、尚未确认之间；
- 慢屏（1 行/页）只收到它领过的 `A1` 删除，并通过更大页号的纠正页抵消旧页；
- 快屏（2 行/页）已确认过 `A1/A2`，撤回后收到两行删除并继续追完其余行；
- 从未领取的第三块屏首次同步只得到当前行，没有删除；
- 重启服务后原凭据、页号和确认进度仍有效；
- 签认中止后，`certification` 中保留的旧秒数不上屏，三屏收到 Bruno 行删除。

## 1. 数据边界与编号

### 播报场次

`POST /api/broadcasts` 开通一个播报场次，绑定：

- 一条**已存在**的路线 `route_name`；
- 该路线上要展示的赛段序号数组 `seg_indices`，例如 `[1,2]`。

场次编号为 `BC0001`，仅用于赛务管理和屏幕归属。

### 选手同意编号（屏端“播报编号”）

每名选手在一个播报场次下的每一段连续公开同意，对应一个稳定的
`broadcast_no`，格式如 `PB000001`：

- 从未公开 → 登记同意：生成新的 `broadcast_no`；
- 同意持续期间重复登记或修改展示名：沿用原 `broadcast_no`；
- 撤回同意后再次同意：生成新的 `broadcast_no` 和新公开键；
- 一行 = 同一次同意（同一个 `broadcast_no`）下的一个指定赛段。

屏端行对象只包含：

```json
{
  "key": "PB000001#S001",
  "broadcast_no": "PB000001",
  "display_name": "林岚",
  "seg_index": 1,
  "segment_label": "C1 → C2",
  "duration_seconds": 800
}
```

公开键规则为 `<broadcast_no>#S<三位赛段序号>`。删除操作只需要该 `key`。

以下信息只留在赛务侧管理接口和数据库中，不会进入屏端页：

- 报名姓名原值 `participant.name`；
- 内部选手 ID `pid`（赛务接口可以使用 pid 或报名姓名）；
- 原始回执、设备、证据指纹、签认依据；
- 中止原因和 `certification.duration` 中保留的旧成绩。

### 上屏判定

服务端每次求当前结果时只读取：

```sql
certification.status = 'confirmed'
AND certification.duration IS NOT NULL
```

因此：

- 已确认成绩的整数秒进入 `duration_seconds`；
- `suspended` 行即使保留旧 `duration`，也不会生成或保留公开行；
- 改签认、改同意都在服务端已提交状态上判定；旧接口
  `/api/adjudicate`、`/api/receipts` 等继续供可信赛务侧使用，屏端不接触。

## 2. HTTP 接口总览

赛务侧接口沿用现有后端的可信内网假设，不要求屏幕凭据；它们可以返回
`pid`、报名姓名、同意记录、页内容和投递台账。生产部署应只把这些接口
暴露给赛务网络。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `POST` | `/api/broadcasts` | 开通播报（路线 + 赛段） |
| `GET` | `/api/broadcasts` | 播报场次列表 |
| `GET` | `/api/broadcasts/{bid}` | 播报配置、同意、屏幕、当前公开行 |
| `POST` | `/api/broadcasts/{bid}/consents` | 登记/续期选手同意与展示名 |
| `POST` | `/api/broadcasts/{bid}/consents/withdraw` | 撤回选手当前同意 |
| `POST` | `/api/broadcasts/{bid}/screens` | 为计时屏创建独立凭据和页上限 |
| `GET` | `/api/broadcasts/{bid}/screens` | 屏幕列表（不返回凭据明文） |
| `GET` | `/api/broadcasts/{bid}/screens/{sid}` | 屏幕页、确认画面、投递键对账 |

屏端只使用以下新增接口，并必须携带自己的凭据：

| 方法 | 路径 | 鉴权 | 用途 |
| --- | --- | --- | --- |
| `GET` | `/api/screens/me` | Bearer 屏幕凭据 | 查询屏号、页上限、已确认页号、待确认页号 |
| `POST` | `/api/screens/claim` | Bearer 屏幕凭据 | 领取当前差量页；无变化返回空结果 |
| `POST` | `/api/screens/confirm` | Bearer 屏幕凭据 | 整页应用后确认 `{page_no}` |

鉴权头二选一：

```http
Authorization: Bearer scr_xxxxxxxxxxxxxxxxxxxxxxxx
```

或兼容自定义头：

```http
X-Screen-Token: scr_xxxxxxxxxxxxxxxxxxxxxxxx
```

凭据明文只在创建屏幕的响应中返回一次；数据库保存 SHA-256 哈希。丢失凭据
只能由赛务重新开通屏幕（或后续增加轮换接口）。

## 3. 赛务操作示例

### 3.1 启动服务并准备已有签认

```bash
PYTHONPATH=. python3 -m app.main /tmp/event.db 127.0.0.1 8080
```

播报模块不替代赛道裁定。先按原有接口创建控制点、路线、改道、设备、回执，
并调用 `/api/adjudicate` 得到 `confirmed` 签认。可直接运行
`bash scripts/broadcast_http_replay.sh`，脚本会自动完成这一段。

### 3.2 开通播报

```bash
curl -sS -X POST http://127.0.0.1:8080/api/broadcasts \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id": "bc-open-20261207-001",
    "name": "出口计时屏",
    "route_name": "RACE",
    "seg_indices": [1, 2]
  }'
```

响应：

```json
{
  "broadcast_id": 1,
  "code": "BC0001",
  "name": "出口计时屏",
  "route_name": "RACE",
  "seg_indices": [1, 2],
  "segment_labels": {"1": "C1 → C2", "2": "C2 → C3"},
  "status": "open"
}
```

`request_id` 可选；携带时与项目其他写接口一样按 `(scope, request_id)`
做同内容幂等。不携带时，接口按当前业务状态直接办理并提交。

### 3.3 登记公开同意和展示名

`participant` 可以是内部 `pid` 整数，也可以是报名时的姓名原值；姓名原值
不会出现在屏端行中。

```bash
curl -sS -X POST http://127.0.0.1:8080/api/broadcasts/1/consents \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id": "bc-consent-alina-001",
    "participant": 1,
    "display_name": "林岚"
  }'
```

首次同意响应中的 `broadcast_no` 是新编号：

```json
{
  "broadcast_id": 1,
  "consent_id": 1,
  "participant_id": 1,
  "broadcast_no": "PB000001",
  "episode_no": 1,
  "display_name": "林岚",
  "status": "active",
  "new_broadcast_number": true,
  "stable_during_consent": true
}
```

连续同意期间再次调用（例如修改展示名）会返回同一个 `PB000001`，并把
新展示名作为同一公开键的覆盖操作发给屏幕。

### 3.4 撤回同意

```bash
curl -sS -X POST http://127.0.0.1:8080/api/broadcasts/1/consents/withdraw \
  -H 'Content-Type: application/json' \
  -d '{"request_id":"bc-withdraw-alina-001","participant":1}'
```

响应给出撤回前当前仍公开的键，仅供赛务对账：

```json
{
  "broadcast_id": 1,
  "consent_id": 1,
  "participant_id": 1,
  "broadcast_no": "PB000001",
  "status": "withdrawn",
  "changed": true,
  "withdrawn_row_keys": ["PB000001#S001", "PB000001#S002"],
  "note": "删除只会进入曾领取这些公开键的屏幕的差量页"
}
```

如果之后重新登记同一选手，会得到 `PB000004` 之类的新编号；旧键和新键
是不同的公开键。

### 3.5 开通计时屏

每块物理屏幕必须有独立凭据和独立行数上限：

```bash
curl -sS -X POST http://127.0.0.1:8080/api/broadcasts/1/screens \
  -H 'Content-Type: application/json' \
  -d '{
    "request_id": "bc-screen-slow-001",
    "name": "赛场出口慢屏",
    "page_size_limit": 1
  }'
```

响应：

```json
{
  "screen_id": 1,
  "broadcast_id": 1,
  "name": "赛场出口慢屏",
  "page_size_limit": 1,
  "credential": "scr_9f...",
  "credential_prefix": "scr_9f...",
  "auth_scheme": "Bearer",
  "auth_header": "Authorization: Bearer scr_9f...",
  "next_endpoints": {
    "claim": "POST /api/screens/claim",
    "confirm": "POST /api/screens/confirm",
    "me": "GET /api/screens/me"
  },
  "warning": "凭据明文只返回这一次；服务端仅保存哈希"
}
```

请把 `credential` 安全配置到对应屏幕。不同屏幕的领取、确认、重试和页号
完全隔离。

## 4. 屏端同步协议

### 4.1 查询自身状态

```bash
curl -sS http://127.0.0.1:8080/api/screens/me \
  -H 'Authorization: Bearer scr_9f...'
```

```json
{
  "screen_id": 1,
  "broadcast_id": 1,
  "name": "赛场出口慢屏",
  "page_size_limit": 1,
  "confirmed_page_no": 0,
  "pending_page_no": null,
  "last_claim_at": null,
  "status": "active"
}
```

服务重启后，这个接口仍返回相同的 `screen_id`、页上限和确认进度。

### 4.2 领取差量页

```bash
curl -sS -X POST http://127.0.0.1:8080/api/screens/claim \
  -H 'Authorization: Bearer scr_9f...' \
  -H 'Content-Type: application/json' \
  -d '{}'
```

有差量时：

```json
{
  "screen_id": 1,
  "page_no": 1,
  "status": "pending",
  "operations": [
    {
      "op": "upsert",
      "key": "PB000001#S001",
      "row": {
        "key": "PB000001#S001",
        "broadcast_no": "PB000001",
        "display_name": "林岚",
        "seg_index": 1,
        "segment_label": "C1 → C2",
        "duration_seconds": 800
      }
    }
  ],
  "operation_count": 1,
  "page_size_limit": 1,
  "repeated": false,
  "has_more": true,
  "reason": "initial",
  "supersedes_page_no": null,
  "confirm": {
    "method": "POST",
    "path": "/api/screens/confirm",
    "body": {"page_no": 1}
  }
}
```

无变化时不创建页号，也不需要确认：

```json
{
  "screen_id": 1,
  "page_no": null,
  "status": "up_to_date",
  "operations": [],
  "operation_count": 0,
  "page_size_limit": 2,
  "repeated": false,
  "has_more": false,
  "confirm": null
}
```

屏端应维护一个以 `key` 为键的本地画面：

```text
收到 upsert：screen[key] = operation.row
收到 delete：delete screen[key]
```

同一页重复投递或重复应用是安全的，因为操作是按公开键的绝对覆盖/删除。

### 4.3 整页应用后确认

```bash
curl -sS -X POST http://127.0.0.1:8080/api/screens/confirm \
  -H 'Authorization: Bearer scr_9f...' \
  -H 'Content-Type: application/json' \
  -d '{"page_no":1}'
```

成功：

```json
{
  "screen_id": 1,
  "page_no": 1,
  "status": "confirmed",
  "confirmed": true,
  "replayed": false,
  "operation_count": 1,
  "applied_keys": ["PB000001#S001"],
  "confirmed_at": "2026-12-07T01:23:45.123Z"
}
```

网络超时后可以原样重发同一个确认；已确认页返回 `replayed: true`，不会
重复推进。

### 4.4 推荐轮询循环

```python
import json
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8080"
TOKEN = "scr_..."
view = {}

def call(method, path, body=None):
    data = json.dumps(body or {}).encode()
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Authorization": f"Bearer {TOKEN}",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp)

while True:
    page = call("POST", "/api/screens/claim", {})
    if page["page_no"] is None:
        # 当前已收敛；断网恢复或定时轮询时继续调用即可。
        break
    for op in page["operations"]:
        if op["op"] == "upsert":
            view[op["key"]] = op["row"]
        else:
            view.pop(op["key"], None)
    try:
        call("POST", "/api/screens/confirm", {"page_no": page["page_no"]})
    except urllib.error.HTTPError as exc:
        if exc.code in (409, 410):
            # 旧页已作废；不要确认它，下一次 claim 会返回纠正页。
            continue
        raise
```

实际屏幕应循环执行“领取 → 应用整页 → 确认”，并在 `up_to_date` 后按
退避策略继续轮询。赛务操作停止后，有限页数即可收敛。

## 5. 旧页过时与撤回发生在领页/确认之间

服务端为每屏维护单调 `page_no`、一个 `pending` 页、已确认画面
`broadcast_screen_row` 和发页投递台账。

### 5.1 重复领取未确认页

如果 pending 页中的每个操作仍等于服务端当前可公开结果，重复
`claim` 返回同一 `page_no`、同一批操作和 `"repeated": true`。

### 5.2 领取时发现旧操作过时

例如页 `1` 含 `upsert PB000001#S001`，随后选手撤回同意。再次领取时：

1. 页 `1` 被标记 `void`，原因 `stale_operations_on_claim`；
2. 新页 `2` 有更大页号，`supersedes_page_no=1`；
3. 新页对旧页触及的每个键生成当前绝对操作：
   - 当前仍公开 → 最新 `upsert`；
   - 当前不存在 → `delete`；
4. 客户端应用页 `2` 后确认页 `2`。

即使客户端已经应用了页 `1` 但来不及确认，页 `2` 的删除也能抵消其影响。

### 5.3 直接确认过时旧页

如果客户端在撤回后直接确认旧页，服务端按办理时的已提交状态检查：

```http
HTTP/1.1 409 Conflict
```

```json
{
  "error": "broadcast_page_stale",
  "message": "页 1 中的操作已过时，旧页已作废；请重新领取纠正页",
  "details": {
    "screen_id": 1,
    "page_no": 1,
    "void_reason": "stale_at_confirm",
    "next_action": "POST /api/screens/claim"
  }
}
```

该页不会写入已确认画面，`confirmed_page_no` 不前进。随后领取会得到纠正页。
确认一个已经 `void` 的页同样返回 409 `broadcast_page_void`，并给出当前
pending 页号（若有）。

### 5.4 只删除领过该行的屏幕

删除差量不是全局广播，而是按每屏状态计算：

- 某屏已确认过某键的 upsert：当前结果消失后，其下一页包含该键 delete；
- 某屏持有过该键的 pending/void 页：纠正链会包含该键的当前 delete；
- 某屏从未领取过该键，且服务端已确认画面中没有它：不会凭空收到 delete。

示例中 SLOW 上限为 1，只领到 Alina 的 `S001`，所以撤回后只纠正/删除
`PB000001#S001`；它从未领到 `S002`，后续也不会收到 `S002` 删除。FAST
已确认 `S001/S002`，因此收到两行删除。IDLE 从未领取，首次同步直接得到
撤回后的当前行。

### 5.5 分页期间的变动与合并

- 无 pending 页时，claim 从该屏最后确认的画面与当前结果求差量；
- 同一 `key` 在一个差量批次中只出现一次，多次改成绩/改名/中止/撤回合并为
  最新的一个 `upsert` 或 `delete`；
- 每页最多包含该屏 `page_size_limit` 个操作；未取完时响应
  `"has_more": true`，确认本页后再领下一页；
- 分页过程中任何键发生变化，下一次求差量都会按最新已提交状态纳入，不会
  因为它曾出现在更早页而遗漏；
- 各屏有独立页号和状态，一块屏重试或卡住不影响其他屏。

客户端还应遵守页号单调原则：若已经应用过较大 `page_no` 的页，迟到的较旧
页响应可以直接忽略；但正常的同页重试仍应安全重复应用。

## 6. 赛务对账接口

```bash
# 播报列表
curl -sS http://127.0.0.1:8080/api/broadcasts

# 场次详情：配置、全部同意 episode、屏幕、当前公开行
curl -sS http://127.0.0.1:8080/api/broadcasts/1

# 屏幕列表（不含凭据哈希/明文）
curl -sS http://127.0.0.1:8080/api/broadcasts/1/screens

# 单屏完整办理对账：所有页、已确认画面、每个公开键的投递页
curl -sS http://127.0.0.1:8080/api/broadcasts/1/screens/1
```

`GET /api/broadcasts/{bid}/screens/{sid}` 返回的 `pages[].operations`
包含服务端保存的页内容，`delivery_keys` 可核对每个公开键曾投递给该屏的
首页/末页。

## 7. 错误码

| HTTP | `error` | 触发条件 |
| --- | --- | --- |
| `400` | `bad_request` / `invalid_*` | 缺少字段、赛段不存在、页号非法等 |
| `401` | `screen_credential_required` | 未提供屏幕凭据 |
| `401` | `screen_credential_invalid` | 凭据错误或屏幕停用 |
| `404` | `broadcast_not_found` / `screen_not_found` / `page_not_found` | 资源不存在 |
| `409` | `request_id_conflict` | 同 request_id 不同请求体 |
| `409` | `broadcast_page_stale` | 确认时页内操作已过时；旧页已作废 |
| `409` | `broadcast_page_void` | 确认一个已作废页 |

所有写办理都在现有 `Api.global_lock` 内串行，并使用同一个 SQLite 事务；
SQLite WAL 下读请求可并发。领取和确认看到的都是调用办理时已经提交的状态。

## 8. 复跑示例断言要点

`scripts/broadcast_http_replay.sh` 自带断言并在结束时打印
`REPLAY_OK`。关键验证包括：

1. 三名选手的两段签认均为 `confirmed`，秒数分别为
   `800/150`、`700/120`、`680/60`；
2. Alina 重复登记时 `PB000001` 稳定；
3. 无凭据/错误凭据访问 `/api/screens/me` 返回 401；
4. SLOW 第一页为 `PB000001#S001` upsert，重复领取返回同一页；
5. FAST 第一页为 `A1,A2`，确认后重复确认返回 `replayed:true`；
6. 撤回 Alina 后，SLOW 确认旧页得到 409 `broadcast_page_stale`；
7. SLOW 新页 `page_no=2`、`supersedes_page_no=1`，只删除 `A1`；
8. SLOW 最终键集合为 B/C 四行，操作日志中没有 `A2`；
9. FAST 撤回后第二页为 `A1,A2` 两个 delete，随后追到 B/C；
10. IDLE 从未领取，最终只有 B/C，且操作日志中 delete 数为 0；
11. 重启后三屏 `confirmed_page_no` 分别为 `6/4/4`，原凭据 claim 返回
    `up_to_date`；
12. Bruno 被旧裁定接口中止为 `suspended/changed`，赛务侧仍保留
    `700/120`，但播报当前行无 Bruno；
13. 三屏继续同步后最终只剩 Chen 的 `PB000003#S001/S002`（680/60 秒），
    且各自收到恰好两个 Bruno 删除操作。
