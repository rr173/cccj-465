#!/usr/bin/env bash
# ===========================================================================
# 接驳联程订位 HTTP 端到端可重放样例（curl + jq，零第三方依赖）。
#
# 演示任务要求的闭环（与 scripts/shuttle_tests.py 的核心叙事一致）：
#   1. 用已有检查点搭出 S/ T/ E 三点；开立接驳场（换乘预留 5 分钟）；
#   2. 登记 4 班：B1(1号,6座) 只跑 S@0→T@10；B2(2号,8座) T@15→E@25；
#      B3(3号,8座) T@30→E@40；B4(4号,4座) T@35→E@45；
#   3. G1(4人)/G2(2人) 分别订 S→E（最早 0、最迟 60），初单选最早到达的
#      B1 S→T + B2 T→E（SB000001/SB000002），成功即占座；
#   4. B1 在 S 站报站实际 0，两组凭预订整组上车；
#   5. 调度员把 B1 的 T 站预计 10→25（前车晚到），B2 接续断开
#      （25+换乘5 > 15），恢复把两组改订 B3（SB000003/SB000004）；
#      幂等重放同一更新返回同一批新预订号；
#   6. ★ 关键对账：恢复后 B1 给两组预留的 S→T 座位（6/6，在乘）一直保留，
#      直到 B1 的 T 站实际报站（25）两组下车，B1 段座位才释放；
#      原 B2 未乘座位释放，B3 新占 6/8；
#   7. 负例：不匹配报站 400 且回滚、破坏严格递增的时刻更新 400、
#      无可行行程 409、缺 request_id 400；
#   8. 重启服务（同一 DB 文件）验证状态与办理顺序持久，随后继续报站：
#      B1 T@25 下车 → B3 T@30 上车（内联更新 E@42）→ B3 E@42 到终点；
#   9. 最终两组 arrived、各段剩余座位=容量；/api/shuttles/<sid>/ops
#      给出连续 seq 的完整办理顺序。
#
# 用法：
#   bash scripts/shuttle_http_replay.sh                 # 自启临时服务（端口 8092）
#   BASE=http://127.0.0.1:8080 bash scripts/shuttle_http_replay.sh
#       （对接已运行服务；此时跳过脚本内重启段）
# 环境变量：PORT（默认 8092） DB（默认 /tmp/shuttle_http_replay.db）
# ===========================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT"

BASE="${BASE:-}"
PORT="${PORT:-8092}"
DB="${DB:-/tmp/shuttle_http_replay.db}"
WORK="$(mktemp -d /tmp/shuttle_replay_XXXX)"
SERVER_PID=""
SELF_STARTED=0

cleanup() {
  if [ "$SELF_STARTED" = "1" ] && [ -n "$SERVER_PID" ]; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

say() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
fail() { echo "ASSERT FAIL: $*" >&2; exit 1; }

assert_eq() {
  local desc="$1" expected="$2" actual="$3"
  if [ "$expected" != "$actual" ]; then
    fail "$desc：期望 [$expected] 实际 [$actual]"
  fi
  echo "  ok: $desc = $actual"
}

assert_true() {
  local desc="$1" expr="$2" file="$3" v
  v="$(jq -r "$expr" "$file" 2>/dev/null || echo PARSE_ERROR)"
  [ "$v" = "true" ] || { echo "---- $file ----"; cat "$file"; fail "$desc（$expr -> $v）"; }
  echo "  ok: $desc"
}

# 构造 JSON 体：make_body <输出文件> <jq 表达式> [参数...]
make_body() {
  local out="$1" expr="$2"; shift 2
  jq -n "$expr" "$@" > "$out"
}

# POST 文件体；响应存 $WORK/resp.json，输出 HTTP 状态码
post_file() {
  local path="$1" body="$2" out="${3:-$WORK/resp.json}"
  curl -s -o "$out" -w '%{http_code}' -X POST "$BASE$path" \
    -H 'Content-Type: application/json' --data-binary "@$body"
}

get_path() {
  local path="$1" out="${2:-$WORK/resp.json}"
  curl -s -o "$out" -w '%{http_code}' "$BASE$path"
}

expect_status() {
  local desc="$1" want="$2" method="$3" path="$4" body="$5" code
  code="$(curl -s -o "$WORK/err.json" -w '%{http_code}' -X "$method" "$BASE$path" \
    -H 'Content-Type: application/json' ${body:+--data-binary "@$body"})"
  assert_eq "$desc" "$want" "$code"
  if [ "$want" != "200" ]; then
    echo "    响应：$(jq -c '{error,message,code:.error}' "$WORK/err.json" 2>/dev/null || cat "$WORK/err.json")"
  fi
}

start_server() {
  rm -f "$DB" "$DB-wal" "$DB-shm"
  PYTHONPATH="$ROOT" python3 -m app.main "$DB" 127.0.0.1 "$PORT" \
    >/tmp/shuttle_replay_server.log 2>&1 &
  SERVER_PID=$!
  SELF_STARTED=1
  BASE="http://127.0.0.1:$PORT"
  for _ in $(seq 1 60); do
    curl -sf "$BASE/api/health" >/dev/null 2>&1 && break
    sleep 0.1
  done
  kill -0 "$SERVER_PID" 2>/dev/null || { tail -50 /tmp/shuttle_replay_server.log; fail "服务进程已退出（端口可能被占用）"; }
  curl -sf "$BASE/api/health" >/dev/null || { tail -50 /tmp/shuttle_replay_server.log; fail "服务未启动"; }
}

if [ -z "$BASE" ]; then
  say "启动自有服务（db=$DB port=$PORT）"
  start_server
  echo "  server pid=$SERVER_PID base=$BASE"
else
  say "对接外部服务 $BASE（跳过自启与重启段）"
  curl -sf "$BASE/api/health" >/dev/null || fail "外部服务不可达：$BASE"
fi

# --------------------------------------------------------------------------- #
say "1. 登记已有检查点（checkpoint）"
# --------------------------------------------------------------------------- #
for row in '["CP_S","上车起点"]' '["CP_T","同点换乘站"]' '["CP_E","离场终点"]'; do
  make_body "$WORK/ctl.json" '{code:$c[0],name:$c[1],kind:"checkpoint"}' --argjson c "$row"
  code="$(post_file /api/controls "$WORK/ctl.json")"
  [ "$code" = "200" ] || fail "建检查点失败 $code：$(cat "$WORK/resp.json")"
done
echo "  ok: CP_S / CP_T / CP_E 三个检查点就绪"

# --------------------------------------------------------------------------- #
say "2. 开立接驳场（换乘预留 5 分钟）并登记 4 班班车"
# --------------------------------------------------------------------------- #
make_body "$WORK/open.json" '{request_id:"sh-open",name:"定向步行赛接驳演示",transfer_minutes:5}'
assert_eq "开立接驳场" "200" "$(post_file /api/shuttles "$WORK/open.json")"
SID="$(jq -r .event_id "$WORK/resp.json")"
assert_eq "场次编号" "SH0001" "$(jq -r .code "$WORK/resp.json")"
echo "  sid=$SID"

register_bus() { # rid bno seats stops-json-array
  local rid="$1" bno="$2" seats="$3" stops="$4"
  make_body "$WORK/bus.json" \
    '{request_id:$rid,bus_no:$bno,seats:$seats,stops:$stops}' \
    --arg rid "$rid" --arg bno "$bno" --argjson seats "$seats" --argjson stops "$stops"
  local code; code="$(post_file "/api/shuttles/$SID/buses" "$WORK/bus.json")"
  assert_eq "登记班车 $bno" "200" "$code"
}
register_bus "sh-bus-1" "1" 6 '[{"control_code":"CP_S","minute":0},{"control_code":"CP_T","minute":10}]'
register_bus "sh-bus-2" "2" 8 '[{"control_code":"CP_T","minute":15},{"control_code":"CP_E","minute":25}]'
register_bus "sh-bus-3" "3" 8 '[{"control_code":"CP_T","minute":30},{"control_code":"CP_E","minute":40}]'
register_bus "sh-bus-4" "4" 4 '[{"control_code":"CP_T","minute":35},{"control_code":"CP_E","minute":45}]'

get_path "/api/shuttles/$SID/capacity" "$WORK/cap.json" >/dev/null
assert_eq "B1 S→T 容量" "6" "$(jq -r '.buses[]|select(.bus_no=="1")|.segments[0].capacity' "$WORK/cap.json")"
assert_eq "B2 T→E 容量" "8" "$(jq -r '.buses[]|select(.bus_no=="2")|.segments[0].capacity' "$WORK/cap.json")"
assert_eq "班车总数" "4" "$(jq -r '.buses|length' "$WORK/cap.json")"

# --------------------------------------------------------------------------- #
say "3. G1(4人)/G2(2人) 初次订位：最早到达 = B1 S→T + B2 T→E（25 分钟）"
# --------------------------------------------------------------------------- #
make_body "$WORK/bk-g1.json" '{request_id:"sh-bk-g1",group:"G1",size:4,origin:"CP_S",destination:"CP_E",earliest:0,latest:60}'
assert_eq "G1 订位" "200" "$(post_file "/api/shuttles/$SID/bookings" "$WORK/bk-g1.json")"
assert_eq "G1 预订号" "SB000001" "$(jq -r .booking.booking_no "$WORK/resp.json")"
assert_eq "G1 行程腿数" "2" "$(jq -r '.booking.legs|length' "$WORK/resp.json")"
assert_eq "G1 乘班车序" "1,2" "$(jq -r '[.booking.legs[].bus_no]|join(",")' "$WORK/resp.json")"
assert_eq "G1 预计到达" "25" "$(jq -r .booking.arrival_minute "$WORK/resp.json")"

make_body "$WORK/bk-g2.json" '{request_id:"sh-bk-g2",group:"G2",size:2,origin:"CP_S",destination:"CP_E",earliest:0,latest:60}'
assert_eq "G2 订位" "200" "$(post_file "/api/shuttles/$SID/bookings" "$WORK/bk-g2.json")"
assert_eq "G2 预订号" "SB000002" "$(jq -r .booking.booking_no "$WORK/resp.json")"

get_path "/api/shuttles/$SID/capacity" "$WORK/cap.json" >/dev/null
assert_eq "初单后 B1 S→T 占用" "6" "$(jq -r '.buses[]|select(.bus_no=="1")|.segments[0].occupied' "$WORK/cap.json")"
assert_eq "初单后 B1 S→T 剩余" "0" "$(jq -r '.buses[]|select(.bus_no=="1")|.segments[0].remaining' "$WORK/cap.json")"
assert_eq "初单后 B2 T→E 占用" "6" "$(jq -r '.buses[]|select(.bus_no=="2")|.segments[0].occupied' "$WORK/cap.json")"
assert_eq "初单后 B2 T→E 剩余" "2" "$(jq -r '.buses[]|select(.bus_no=="2")|.segments[0].remaining' "$WORK/cap.json")"

# 缺 request_id -> 400
make_body "$WORK/no-rid.json" '{group:"X",size:1,origin:"CP_S",destination:"CP_E",earliest:0,latest:60}'
expect_status "写操作缺 request_id 拒绝" "400" POST "/api/shuttles/$SID/bookings" "$WORK/no-rid.json"

# --------------------------------------------------------------------------- #
say "4. B1 在 S 站报站（实际 0）：G1/G2 整组实到上车"
# --------------------------------------------------------------------------- #
make_body "$WORK/rep-s.json" '{request_id:"sh-rep-s",bus_no:"1",stop:"CP_S",actual_minute:0,boarded:["SB000001","SB000002"]}'
assert_eq "B1 S 报站" "200" "$(post_file "/api/shuttles/$SID/reports" "$WORK/rep-s.json")"
assert_eq "S 站实到上车预订数" "2" "$(jq -r '.boarded|length' "$WORK/resp.json")"
assert_eq "当前分钟水位" "0" "$(jq -r .clock_minute "$WORK/resp.json")"
get_path "/api/shuttles/$SID/groups/G1" "$WORK/g1.json" >/dev/null
assert_eq "G1 状态" "onboard" "$(jq -r .group.state "$WORK/g1.json")"
assert_eq "G1 下一程" "SB000001" "$(jq -r .group.next_ride.booking_no "$WORK/g1.json")"
assert_eq "G1 下一程班车" "2" "$(jq -r .group.next_ride.bus_no "$WORK/g1.json")"

# --------------------------------------------------------------------------- #
say "5. 延误更新：B1 的 T 站 10→25，B2 赶不上，恢复改订 B3"
# --------------------------------------------------------------------------- #
make_body "$WORK/delay.json" '{request_id:"sh-delay",updates:[{bus_no:"1",stop:"CP_T",minute:25}]}'
assert_eq "延误时刻更新" "200" "$(post_file "/api/shuttles/$SID/estimates" "$WORK/delay.json")"
assert_eq "恢复候选组数" "2" "$(jq -r '.recovery.summary.candidate_groups' "$WORK/resp.json")"
assert_eq "恢复安置组数" "2" "$(jq -r '.recovery.summary.placed_groups' "$WORK/resp.json")"
assert_eq "G1 新预订号" "SB000003" "$(jq -r '.recovery.placed[]|select(.group_code=="G1")|.booking_no' "$WORK/resp.json")"
assert_eq "G2 新预订号" "SB000004" "$(jq -r '.recovery.placed[]|select(.group_code=="G2")|.booking_no' "$WORK/resp.json")"
assert_eq "G1 改乘 B3" "3" "$(jq -r '.recovery.placed[]|select(.group_code=="G1")|.itinerary[0].bus_no' "$WORK/resp.json")"
assert_eq "G1 B3 上车分钟" "30" "$(jq -r '.recovery.placed[]|select(.group_code=="G1")|.itinerary[0].board_minute' "$WORK/resp.json")"

# 同 request_id 重放：取原结果，不产生新预订
assert_eq "延误更新幂等重放" "200" "$(post_file "/api/shuttles/$SID/estimates" "$WORK/delay.json" "$WORK/replay.json")"
assert_eq "重放 G1 预订号不变" "SB000003" "$(jq -r '.recovery.placed[]|select(.group_code=="G1")|.booking_no' "$WORK/replay.json")"
assert_eq "重放 G2 预订号不变" "SB000004" "$(jq -r '.recovery.placed[]|select(.group_code=="G2")|.booking_no' "$WORK/replay.json")"

# --------------------------------------------------------------------------- #
say "6. ★ 座位对账：B1 给在乘两组的座位一直保留到实际下车"
# --------------------------------------------------------------------------- #
get_path "/api/shuttles/$SID/capacity" "$WORK/cap.json" >/dev/null
assert_eq "恢复后 B1 S→T 占用（在乘保留）" "6" "$(jq -r '.buses[]|select(.bus_no=="1")|.segments[0].occupied' "$WORK/cap.json")"
assert_eq "恢复后 B1 S→T 剩余" "0" "$(jq -r '.buses[]|select(.bus_no=="1")|.segments[0].remaining' "$WORK/cap.json")"
assert_true "B1 段 occupants 含 SB000001 且 onboard" \
  '([.buses[]|select(.bus_no=="1")|.segments[0].occupants[]|select(.booking_no=="SB000001" and .leg_status=="onboard")]|length)==1' \
  "$WORK/cap.json"
assert_true "B1 段 occupants 含 SB000002 且 onboard" \
  '([.buses[]|select(.bus_no=="1")|.segments[0].occupants[]|select(.booking_no=="SB000002" and .leg_status=="onboard")]|length)==1' \
  "$WORK/cap.json"
assert_eq "原 B2 T→E 未乘座位已释放" "0" "$(jq -r '.buses[]|select(.bus_no=="2")|.segments[0].occupied' "$WORK/cap.json")"
assert_eq "B3 T→E 新占" "6" "$(jq -r '.buses[]|select(.bus_no=="3")|.segments[0].occupied' "$WORK/cap.json")"
assert_eq "B3 T→E 剩余" "2" "$(jq -r '.buses[]|select(.bus_no=="3")|.segments[0].remaining' "$WORK/cap.json")"
assert_true "B3 段 occupants 为 SB000003/SB000004 planned" \
  '[.buses[]|select(.bus_no=="3")|.segments[0].occupants[]|.booking_no]|sort==["SB000003","SB000004"]' \
  "$WORK/cap.json"

get_path "/api/shuttles/$SID/groups/G1" "$WORK/g1.json" >/dev/null
assert_eq "G1 仍在 B1 在乘" "1" "$(jq -r '.group.on_board_legs[0].bus_no' "$WORK/g1.json")"
assert_eq "G1 B1 原下车站" "CP_T" "$(jq -r '.group.on_board_legs[0].alight_code' "$WORK/g1.json")"
assert_eq "G1 B1 预计下车分钟(更新后)" "25" "$(jq -r '.group.on_board_legs[0].alight_eta_minute' "$WORK/g1.json")"
assert_eq "G1 后续订位" "SB000003" "$(jq -r '.group.next_ride.booking_no' "$WORK/g1.json")"
assert_eq "G1 后续车" "3" "$(jq -r '.group.next_ride.bus_no' "$WORK/g1.json")"
assert_true "G1 旧 B2 腿标记 released" \
  '[.group.released_or_missed_legs[]|select(.booking_no=="SB000001" and .bus_no=="2" and .status=="released")]|length==1' \
  "$WORK/g1.json"

# --------------------------------------------------------------------------- #
say "7. 负例：错配报站 / 破坏递增更新 / 无可行行程"
# --------------------------------------------------------------------------- #
make_body "$WORK/bad-rep.json" '{request_id:"sh-rep-bad",bus_no:"1",stop:"CP_T",actual_minute:25,boarded:["SB000003"]}'
expect_status "错配报站（SB000003 不在 B1/T）拒绝" "400" POST "/api/shuttles/$SID/reports" "$WORK/bad-rep.json"
assert_eq "错配错误码" "boarded_booking_mismatch" "$(jq -r .error "$WORK/err.json")"
get_path "/api/shuttles/$SID" "$WORK/snap.json" >/dev/null
assert_eq "失败后时钟未推进" "0" "$(jq -r .event.clock_minute "$WORK/snap.json")"
assert_eq "失败后 B1 T 仍未报站" "null" "$(jq -r '.buses[]|select(.bus_no=="1")|.stops[]|select(.control_code=="CP_T")|.actual_minute' "$WORK/snap.json")"

make_body "$WORK/bad-upd.json" '{request_id:"sh-upd-bad",updates:[{bus_no:"3",stop:"CP_E",minute:5}]}'
expect_status "破坏严格递增的更新拒绝" "400" POST "/api/shuttles/$SID/estimates" "$WORK/bad-upd.json"
assert_eq "递增错误码" "minutes_not_strictly_increasing" "$(jq -r .error "$WORK/err.json")"
get_path "/api/shuttles/$SID/buses" "$WORK/buses.json" >/dev/null
assert_eq "回滚后 B3 E 预计仍为 40" "40" "$(jq -r '.buses[]|select(.bus_no=="3")|.stops[]|select(.control_code=="CP_E")|.estimated_minute' "$WORK/buses.json")"

make_body "$WORK/big.json" '{request_id:"sh-bk-big",group:"G-BIG",size:99,origin:"CP_S",destination:"CP_E",earliest:0,latest:60}'
expect_status "99 人无可行行程拒绝" "409" POST "/api/shuttles/$SID/bookings" "$WORK/big.json"
assert_eq "无行程错误码" "no_feasible_itinerary" "$(jq -r .error "$WORK/err.json")"
gbig_n="$(curl -s "$BASE/api/shuttles/$SID/groups" \
  | jq -r '[.groups[]|select(.code=="G-BIG")]|length')"
assert_eq "被拒组未入库" "0" "$gbig_n"

# 同 request_id 改内容 -> 409（幂等冲突）
make_body "$WORK/delay-changed.json" '{request_id:"sh-delay",updates:[{bus_no:"1",stop:"CP_T",minute:26}]}'
expect_status "同请求号改内容冲突" "409" POST "/api/shuttles/$SID/estimates" "$WORK/delay-changed.json"
assert_eq "幂等冲突错误码" "request_id_conflict" "$(jq -r .error "$WORK/err.json")"

# --------------------------------------------------------------------------- #
say "8. 重启服务（同一 DB），验证持久化后继续办理"
# --------------------------------------------------------------------------- #
if [ "$SELF_STARTED" = "1" ]; then
  echo "  kill server pid=$SERVER_PID 并以同一 DB 重启"
  kill "$SERVER_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
  SERVER_PID=""
  for _ in $(seq 1 50); do curl -sf "$BASE/api/health" >/dev/null 2>&1 || break; sleep 0.1; done
  PYTHONPATH="$ROOT" python3 -m app.main "$DB" 127.0.0.1 "$PORT" \
    >/tmp/shuttle_replay_server.log 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 60); do
    curl -sf "$BASE/api/health" >/dev/null 2>&1 && break
    sleep 0.1
  done
  kill -0 "$SERVER_PID" 2>/dev/null || { tail -50 /tmp/shuttle_replay_server.log; fail "重启服务进程已退出"; }
  curl -sf "$BASE/api/health" >/dev/null || { tail -50 /tmp/shuttle_replay_server.log; fail "重启后服务未启动"; }
  echo "  restarted pid=$SERVER_PID"
  get_path "/api/shuttles/$SID/groups/G1" "$WORK/g1-after-restart.json" >/dev/null
  assert_eq "重启后 G1 仍在乘 B1" "1" "$(jq -r .group.on_board_legs[0].bus_no "$WORK/g1-after-restart.json")"
  assert_eq "重启后 G1 后续仍为 SB000003/B3" "3" "$(jq -r .group.next_ride.bus_no "$WORK/g1-after-restart.json")"
  get_path "/api/shuttles/$SID/capacity" "$WORK/cap-after-restart.json" >/dev/null
  assert_eq "重启后 B1 在乘座位仍占用 6" "6" "$(jq -r '.buses[]|select(.bus_no=="1")|.segments[0].occupied' "$WORK/cap-after-restart.json")"
else
  echo "  外部 BASE 模式：跳过重启段（重启持久性由 scripts/shuttle_tests.py::test_restart_continues 覆盖）"
fi

# --------------------------------------------------------------------------- #
say "9. B1 在 T 站实际报站 25：两组下车，B1 预留座位此刻释放"
# --------------------------------------------------------------------------- #
make_body "$WORK/rep-t.json" '{request_id:"sh-rep-t",bus_no:"1",stop:2,actual_minute:25,boarded:[]}'
assert_eq "B1 T 报站" "200" "$(post_file "/api/shuttles/$SID/reports" "$WORK/rep-t.json")"
assert_eq "T 站下车预订" "SB000001,SB000002" "$(jq -r '[.alighted[].booking_no]|sort|join(",")' "$WORK/resp.json")"
assert_eq "恢复保留组数" "2" "$(jq -r '.recovery.summary.retained_groups' "$WORK/resp.json")"
get_path "/api/shuttles/$SID/capacity" "$WORK/cap.json" >/dev/null
assert_eq "实际下车后 B1 段释放" "0" "$(jq -r '.buses[]|select(.bus_no=="1")|.segments[0].occupied' "$WORK/cap.json")"
assert_eq "实际下车后 B1 段剩余=容量" "6" "$(jq -r '.buses[]|select(.bus_no=="1")|.segments[0].remaining' "$WORK/cap.json")"
assert_eq "B3 余程座位仍保留" "6" "$(jq -r '.buses[]|select(.bus_no=="3")|.segments[0].occupied' "$WORK/cap.json")"

# --------------------------------------------------------------------------- #
say "10. B3 T 站报站（30，凭 SB000003/4 上车）并内联更新 E→42"
# --------------------------------------------------------------------------- #
make_body "$WORK/rep-b3t.json" '{request_id:"sh-rep-b3t",bus_no:"3",stop:"CP_T",actual_minute:30,boarded:["SB000003","SB000004"],updates:[{stop:"CP_E",minute:42}]}'
assert_eq "B3 T 报站" "200" "$(post_file "/api/shuttles/$SID/reports" "$WORK/rep-b3t.json")"
assert_eq "B3 实到上车数" "2" "$(jq -r '.boarded|length' "$WORK/resp.json")"
get_path "/api/shuttles/$SID/buses" "$WORK/buses.json" >/dev/null
assert_eq "内联更新后 B3 E 预计 42" "42" "$(jq -r '.buses[]|select(.bus_no=="3")|.stops[]|select(.control_code=="CP_E")|.estimated_minute' "$WORK/buses.json")"

# --------------------------------------------------------------------------- #
say "11. B3 E 站实际 42 报站：两组到终点"
# --------------------------------------------------------------------------- #
make_body "$WORK/rep-b3e.json" '{request_id:"sh-rep-b3e",bus_no:"3",stop:"CP_E",actual_minute:42,boarded:[]}'
assert_eq "B3 E 报站" "200" "$(post_file "/api/shuttles/$SID/reports" "$WORK/rep-b3e.json")"
assert_eq "终点下车预订" "SB000003,SB000004" "$(jq -r '[.alighted[].booking_no]|sort|join(",")' "$WORK/resp.json")"
get_path "/api/shuttles/$SID/groups" "$WORK/groups.json" >/dev/null
assert_eq "G1 已到终点" "arrived" "$(jq -r '.groups[]|select(.code=="G1")|.lifecycle' "$WORK/groups.json")"
assert_eq "G2 已到终点" "arrived" "$(jq -r '.groups[]|select(.code=="G2")|.lifecycle' "$WORK/groups.json")"
get_path "/api/shuttles/$SID/capacity" "$WORK/cap-final.json" >/dev/null
assert_true "全场各段占用清零" '[.buses[].segments[].occupied]|all(.==0)' "$WORK/cap-final.json"
assert_true "全场各段剩余=容量" '[.buses[]|.segments[]|select(.remaining!=(.capacity))]|length==0' "$WORK/cap-final.json"

# --------------------------------------------------------------------------- #
say "12. 办理顺序日志与列表查询"
# --------------------------------------------------------------------------- #
get_path "/api/shuttles/$SID/ops" "$WORK/ops.json" >/dev/null
assert_eq "办理日志条数" "12" "$(jq -r '.ops|length' "$WORK/ops.json")"
assert_true "seq 为 1..12 连续" '[.ops[].seq]==[range(1;13)]' "$WORK/ops.json"
assert_eq "末条为终点报站" "report" "$(jq -r '.ops[-1].op_type' "$WORK/ops.json")"
get_path "/api/shuttles" "$WORK/list.json" >/dev/null
assert_eq "场次列表含本场" "1" "$(jq -r '[.events[]|select(.code=="SH0001")]|length' "$WORK/list.json")"
assert_eq "列表统计到达组数" "2" "$(jq -r '.events[]|select(.code=="SH0001")|.arrived_group_count' "$WORK/list.json")"

say "全部断言通过：接驳联程订位 HTTP 闭环可复跑"
echo "数据库保留在 $DB（可直接用 python3 -m app.main $DB 127.0.0.1 8080 复查）"
echo "SHUTTLE HTTP REPLAY OK"
