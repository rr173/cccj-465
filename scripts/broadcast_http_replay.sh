#!/usr/bin/env bash
# ===========================================================================
# 成绩播报 HTTP 端到端可复跑示例（curl + jq，零第三方依赖）。
#
# 演示一条完整链路：
#   1. 用旧接口搭出 RACE 双版本路线、精确授时设备和三名选手的已确认赛段；
#   2. 赛务新增播报：绑定 RACE 与赛段 [1,2]，登记三名选手的公开同意/展示名；
#   3. 为三块初始空白屏开通独立凭据和不同页上限：
#        SLOW  上限 1 行/页，FAST 上限 2 行/页，IDLE 上限 1 行/页但先不领取；
#   4. ★ 撤回 Alina 同意发生在 SLOW 领到第 1 页（A1 upsert）之后、确认之前：
#        - SLOW 直接确认旧页 -> 409 broadcast_page_stale，旧页作废且不推进；
#        - SLOW 重新领取 -> 更大页号的纠正页，只删除它确实领过的 A1；
#        - SLOW 从未领到 A2，所以后续不会收到 A2 删除；
#        - FAST 已确认含 A1/A2 的第 1 页，撤回后先收到 A1/A2 删除页，
#          再按自己的 2 行页上限追完 B/C；
#        - IDLE 此前从未领取，首次领取直接得到当前 B/C，没有任何删除；
#   5. 同一 DB 重启服务，三块屏用原凭据查询进度并继续领取，证明持久接续；
#   6. 再用旧签认接口把 Bruno 两赛段裁定为 suspended/changed：
#        certification 仍保留旧秒数 700/120，但播报当前行不得包含 Bruno；
#      三块屏各自收到 Bruno 行删除并最终只显示 Chen 的两个赛段。
#
# 用法：
#   bash scripts/broadcast_http_replay.sh
#       自启临时服务（默认端口 8093，DB=/tmp/broadcast_http_replay.db）
#   BASE=http://127.0.0.1:8080 bash scripts/broadcast_http_replay.sh
#       对接已运行服务（跳过自启/重启段；建议使用全新 DB）
# 环境变量：PORT、DB
# ===========================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT"

BASE="${BASE:-}"
PORT="${PORT:-8093}"
DB="${DB:-/tmp/broadcast_http_replay.db}"
WORK="$(mktemp -d /tmp/broadcast_replay_XXXX)"
SERVER_PID=""
SELF_STARTED=0
RID="bc-replay-$(date +%s)-$$"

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
  echo "  ok: $desc = $actual" >&2
}

assert_jq() {
  local desc="$1" expr="$2" file="$3"
  if ! jq -e "$expr" "$file" >/dev/null 2>&1; then
    echo "---- $file ----" >&2
    cat "$file" >&2 2>/dev/null || true
    fail "$desc（jq 表达式不成立：$expr）"
  fi
  echo "  ok: $desc" >&2
}

assert_jq_eq() {
  local desc="$1" expected="$2" expr="$3" file="$4" actual
  actual="$(jq -r "$expr" "$file" 2>/dev/null || echo PARSE_ERROR)"
  assert_eq "$desc" "$expected" "$actual"
}

# HTTP 辅助：post_json <path> <body-file> <out-file> [token]
post_json() {
  local path="$1" body="$2" out="$3" token="${4:-}"
  local args=(
    -s -o "$out" -w '%{http_code}' -X POST "$BASE$path"
    -H 'Content-Type: application/json' --data-binary "@$body"
  )
  if [ -n "$token" ]; then
    args+=(-H "Authorization: Bearer $token")
  fi
  curl "${args[@]}"
}

get_json() {
  local path="$1" out="$2" token="${3:-}"
  local args=(-s -o "$out" -w '%{http_code}' "$BASE$path")
  if [ -n "$token" ]; then
    args+=(-H "Authorization: Bearer $token")
  fi
  curl "${args[@]}"
}

req_post_ok() {
  local desc="$1" path="$2" body="$3" out="$4" token="${5:-}" code
  code="$(post_json "$path" "$body" "$out" "$token")"
  if [ "$code" != "200" ]; then
    echo "---- $desc 失败 HTTP $code ----" >&2
    cat "$out" >&2 || true
    fail "$desc"
  fi
  echo "  ok: $desc" >&2
}

req_get_ok() {
  local desc="$1" path="$2" out="$3" token="${4:-}" code
  code="$(get_json "$path" "$out" "$token")"
  if [ "$code" != "200" ]; then
    echo "---- $desc 失败 HTTP $code ----" >&2
    cat "$out" >&2 || true
    fail "$desc"
  fi
  echo "  ok: $desc" >&2
}

claim_page() {
  local token="$1" out="$2"
  post_json /api/screens/claim "$WORK/empty.json" "$out" "$token"
}

confirm_page() {
  local token="$1" page_no="$2" out="$3"
  jq -n --argjson p "$page_no" '{page_no:$p}' > "$WORK/confirm-body.json"
  post_json /api/screens/confirm "$WORK/confirm-body.json" "$out" "$token"
}

# 把一页 operations 应用到本地屏幕视图（与屏端同语义：upsert 覆盖，delete 删键）。
apply_page() {
  local view="$1" page="$2"
  local tmp="$view.tmp"
  jq -S --slurpfile p "$page" '
    reduce $p[0].operations[] as $op (.;
      if $op.op == "upsert" then .[$op.key] = $op.row
      elif $op.op == "delete" then del(.[$op.key])
      else . end
    )' "$view" > "$tmp"
  mv "$tmp" "$view"
}

assert_view_keys() {
  local view="$1" expected="$2" actual
  actual="$(jq -r 'keys | sort | join(",")' "$view")"
  assert_eq "屏幕最终公开键集合" "$expected" "$actual"
}

# 持续领取/整页应用/确认，直到空结果；所有页操作追加到 <tag>.ops.jsonl。
catch_up() {
  local token="$1" view="$2" tag="$3"
  local page="$WORK/$tag-page.json" conf="$WORK/$tag-confirm.json"
  local opslog="$WORK/$tag-ops.jsonl" code pno i
  : > "$opslog"
  for i in $(seq 1 40); do
    code="$(claim_page "$token" "$page")"
    assert_eq "$tag 第 $i 次领取 HTTP" 200 "$code"
    if jq -e '.status == "up_to_date"' "$page" >/dev/null; then
      echo "  ok: $tag 已收敛到当前画面"
      return 0
    fi
    pno="$(jq -r '.page_no' "$page")"
    apply_page "$view" "$page"
    jq -c '.operations[]?' "$page" >> "$opslog"
    code="$(confirm_page "$token" "$pno" "$conf")"
    assert_eq "$tag 确认页 $pno HTTP" 200 "$code"
    assert_jq "$tag 页 $pno 确认成功" '.confirmed == true' "$conf"
  done
  fail "$tag 领取超过 40 页仍未收敛"
}

start_server() {
  rm -f "$DB" "$DB-wal" "$DB-shm"
  PYTHONPATH="$ROOT" python3 -m app.main "$DB" 127.0.0.1 "$PORT" \
    >/tmp/broadcast_replay_server.log 2>&1 &
  SERVER_PID=$!
  SELF_STARTED=1
  BASE="http://127.0.0.1:$PORT"
  for _ in $(seq 1 80); do
    curl -sf "$BASE/api/health" >/dev/null 2>&1 && return 0
    sleep 0.1
  done
  kill -0 "$SERVER_PID" 2>/dev/null || { tail -80 /tmp/broadcast_replay_server.log; fail "服务进程已退出"; }
  tail -80 /tmp/broadcast_replay_server.log || true
  fail "服务未在预期时间内启动"
}

restart_server() {
  if [ "$SELF_STARTED" != "1" ]; then
    say "对接外部服务，跳过脚本内重启"
    return 0
  fi
  say "重启后端（同一 DB 文件），验证屏幕原凭据与确认进度"
  kill "$SERVER_PID" 2>/dev/null || true
  for _ in $(seq 1 50); do
    if ! kill -0 "$SERVER_PID" 2>/dev/null; then break; fi
    sleep 0.1
  done
  wait "$SERVER_PID" 2>/dev/null || true
  PYTHONPATH="$ROOT" python3 -m app.main "$DB" 127.0.0.1 "$PORT" \
    >/tmp/broadcast_replay_server.log 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 80); do
    curl -sf "$BASE/api/health" >/dev/null 2>&1 && return 0
    sleep 0.1
  done
  fail "重启后服务未就绪"
}

if [ -z "$BASE" ]; then
  say "启动自有服务（db=$DB port=$PORT）"
  start_server
  echo "  server pid=$SERVER_PID base=$BASE"
else
  say "对接外部服务 $BASE（跳过自启与重启段）"
  curl -sf "$BASE/api/health" >/dev/null || fail "外部服务不可达：$BASE"
fi
echo '{}' > "$WORK/empty.json"
echo '{}' > "$WORK/slow-view.json"
echo '{}' > "$WORK/fast-view.json"
echo '{}' > "$WORK/idle-view.json"
: > "$WORK/slow-head-ops.jsonl"
: > "$WORK/fast-head-ops.jsonl"

# --------------------------------------------------------------------------- #
say "1/8 搭建已有路线与已确认签认（全部走旧可信 HTTP 接口）"
# --------------------------------------------------------------------------- #
for spec in \
  'C1 起点检查点 checkpoint' \
  'A 旧线林间控制点 alternate' \
  'B 新线绕路控制点 alternate' \
  'C2 中转检查点 checkpoint' \
  'C3 终点检查点 checkpoint'; do
  read -r code name kind <<<"$spec"
  jq -n --arg code "$code" --arg name "$name" --arg kind "$kind" \
    '{code:$code,name:$name,kind:$kind}' > "$WORK/control-$code.json"
  req_post_ok "创建控制点 $code" /api/controls \
    "$WORK/control-$code.json" "$WORK/resp.json"
done

jq -n --argjson seq '["C1","A","C2","C3"]' \
  '{name:"RACE",version:"old",sequence:$seq}' > "$WORK/route-old.json"
req_post_ok "创建旧路线版本" /api/routes "$WORK/route-old.json" "$WORK/resp.json"
jq -n --argjson seq '["C1","B","C2","C3"]' \
  '{name:"RACE",version:"new",sequence:$seq}' > "$WORK/route-new.json"
req_post_ok "创建新路线版本" /api/routes "$WORK/route-new.json" "$WORK/resp.json"
jq -n '{route_name:"RACE",effect_time:1000,grace:60}' > "$WORK/diversion.json"
req_post_ok "设置改道窗口" /api/diversions "$WORK/diversion.json" "$WORK/resp.json"

jq -n '{device_key:"timer",name:"精确计时设备",drift_num:0,drift_den:1}' \
  > "$WORK/device.json"
req_post_ok "登记精确设备" /api/devices "$WORK/device.json" "$WORK/resp.json"
for lt in 0 100000; do
  jq -n --argjson lt "$lt" \
    '{device_key:"timer",local_time:$lt,low:0,high:0}' > "$WORK/cal-$lt.json"
  req_post_ok "登记校准点 t=$lt" /api/calibrations \
    "$WORK/cal-$lt.json" "$WORK/resp.json"
done

create_confirmed_player() {
  local key="$1" original="$2" display="$3"
  local t1="$4" ta="$5" t2="$6" t3="$7" pid expected1 expected2
  jq -n --arg name "$original" '{name:$name}' > "$WORK/player-$key.json"
  req_post_ok "报名选手 $original" /api/participants \
    "$WORK/player-$key.json" "$WORK/player-$key-create.json"
  pid="$(jq -r '.pid' "$WORK/player-$key-create.json")"
  echo "$pid" > "$WORK/pid-$key"

  jq -n \
    --arg pid "$pid" --arg key "$key" \
    --argjson t1 "$t1" --argjson ta "$ta" \
    --argjson t2 "$t2" --argjson t3 "$t3" \
    '{participant:($pid|tonumber), receipts:[
      {device_key:"timer",local_time:$t1,control_code:"C1",visit_no:1,source_key:($key+"-C1")},
      {device_key:"timer",local_time:$ta,control_code:"A",visit_no:2,source_key:($key+"-A")},
      {device_key:"timer",local_time:$t2,control_code:"C2",visit_no:3,source_key:($key+"-C2")},
      {device_key:"timer",local_time:$t3,control_code:"C3",visit_no:4,source_key:($key+"-C3")}
    ]}' > "$WORK/receipts-$key.json"
  req_post_ok "提交 $original 证据" /api/receipts \
    "$WORK/receipts-$key.json" "$WORK/receipts-$key-resp.json"

  jq -n --argjson pid "$pid" '{pid:$pid,route_name:"RACE"}' \
    > "$WORK/adjudicate-$key.json"
  req_post_ok "裁定 $original" /api/adjudicate \
    "$WORK/adjudicate-$key.json" "$WORK/verdict-$key.json"
  expected1=$((t2 - t1))
  expected2=$((t3 - t2))
  assert_jq_eq "$original 段1已确认秒数" "$expected1" \
    '[.segments[] | select(.seg_index==1 and .status=="confirmed") | .duration][0]' \
    "$WORK/verdict-$key.json"
  assert_jq_eq "$original 段2已确认秒数" "$expected2" \
    '[.segments[] | select(.seg_index==2 and .status=="confirmed") | .duration][0]' \
    "$WORK/verdict-$key.json"
  echo "  $original -> $display pid=$pid 段秒数=$expected1/$expected2"
}

create_confirmed_player alina 选手甲 林岚 100 500 900 1050
create_confirmed_player bruno 选手乙 沈渡 200 560 900 1020
create_confirmed_player chen  选手丙 周野 300 600 980 1040

# --------------------------------------------------------------------------- #
say "2/8 赛务开通播报、登记公开同意与展示名"
# --------------------------------------------------------------------------- #
jq -n --arg rid "$RID-bc" '{
  request_id:$rid, name:"赛场出口计时屏", route_name:"RACE", seg_indices:[1,2]
}' > "$WORK/bc-create.json"
req_post_ok "开通 RACE 成绩播报" /api/broadcasts \
  "$WORK/bc-create.json" "$WORK/bc.json"
BC_ID="$(jq -r '.broadcast_id' "$WORK/bc.json")"
echo "  broadcast_id=$BC_ID code=$(jq -r '.code' "$WORK/bc.json")"

register_consent() {
  local key="$1" display="$2" pid; pid="$(cat "$WORK/pid-$key")"
  jq -n --arg rid "$RID-consent-$key" --argjson pid "$pid" --arg name "$display" '{
    request_id:$rid, participant:$pid, display_name:$name
  }' > "$WORK/consent-$key.json"
  req_post_ok "登记 $key 公开同意（展示名 $display）" \
    "/api/broadcasts/$BC_ID/consents" \
    "$WORK/consent-$key.json" "$WORK/consent-$key-resp.json"
  jq -e '.status=="active" and .new_broadcast_number==true' \
    "$WORK/consent-$key-resp.json" >/dev/null || fail "$key 同意登记响应异常"
  jq -r '.broadcast_no' "$WORK/consent-$key-resp.json"
}
A_NO="$(register_consent alina 林岚)"
B_NO="$(register_consent bruno 沈渡)"
C_NO="$(register_consent chen 周野)"
A1_KEY="$A_NO#S001"; A2_KEY="$A_NO#S002"
B1_KEY="$B_NO#S001"; B2_KEY="$B_NO#S002"
C1_KEY="$C_NO#S001"; C2_KEY="$C_NO#S002"
echo "  播报编号：Alina=$A_NO Bruno=$B_NO Chen=$C_NO"

# 连续同意期间重复登记同一展示名：编号必须稳定。
jq -n --arg rid "$RID-consent-alina-rename" --argjson pid "$(cat "$WORK/pid-alina")" '{
  request_id:$rid, participant:$pid, display_name:"林岚"
}' > "$WORK/consent-alina-repeat.json"
req_post_ok "重复登记 Alina（连续同意）" \
  "/api/broadcasts/$BC_ID/consents" \
  "$WORK/consent-alina-repeat.json" "$WORK/consent-alina-repeat-resp.json"
assert_jq_eq "连续同意编号稳定" "$A_NO" '.broadcast_no' \
  "$WORK/consent-alina-repeat-resp.json"
assert_jq "重复登记不发新编号" '.new_broadcast_number==false' \
  "$WORK/consent-alina-repeat-resp.json"

# --------------------------------------------------------------------------- #
say "3/8 为三块初始空白屏幕开通独立凭据和页上限"
# --------------------------------------------------------------------------- #
create_screen() {
  local key="$1" name="$2" limit="$3"
  jq -n --arg rid "$RID-screen-$key" --arg name "$name" --argjson limit "$limit" '{
    request_id:$rid, name:$name, page_size_limit:$limit
  }' > "$WORK/screen-$key.json"
  req_post_ok "开通屏幕 $name（上限 $limit）" \
    "/api/broadcasts/$BC_ID/screens" \
    "$WORK/screen-$key.json" "$WORK/screen-$key-resp.json"
  jq -r '.credential' "$WORK/screen-$key-resp.json" > "$WORK/token-$key"
  jq -r '.screen_id' "$WORK/screen-$key-resp.json" > "$WORK/screen-id-$key"
}
create_screen slow 出口慢屏 1
create_screen fast 出口快屏 2
create_screen idle 从未领取屏 1
SLOW_TOKEN="$(cat "$WORK/token-slow")"
FAST_TOKEN="$(cat "$WORK/token-fast")"
IDLE_TOKEN="$(cat "$WORK/token-idle")"
SLOW_ID="$(cat "$WORK/screen-id-slow")"
FAST_ID="$(cat "$WORK/screen-id-fast")"
IDLE_ID="$(cat "$WORK/screen-id-idle")"

code="$(get_json /api/screens/me "$WORK/noauth.json")"
assert_eq "无凭据访问屏端接口 401" 401 "$code"
code="$(get_json /api/screens/me "$WORK/badauth.json" 'scr_bad-token')"
assert_eq "错误凭据访问屏端接口 401" 401 "$code"
code="$(get_json /api/screens/me "$WORK/me-slow.json" "$SLOW_TOKEN")"
assert_eq "SLOW 凭据访问 /me 200" 200 "$code"
assert_jq_eq "SLOW 初始屏号" "$SLOW_ID" '.screen_id' "$WORK/me-slow.json"
assert_jq_eq "SLOW 初始确认页号 0" 0 '.confirmed_page_no' "$WORK/me-slow.json"

# --------------------------------------------------------------------------- #
say "4/8 发页：SLOW 领到 A1 但暂不确认；FAST 确认 A1+A2"
# --------------------------------------------------------------------------- #
code="$(claim_page "$SLOW_TOKEN" "$WORK/slow-p1.json")"
assert_eq "SLOW 首次领取 200" 200 "$code"
assert_jq_eq "SLOW 第 1 页号" 1 '.page_no' "$WORK/slow-p1.json"
assert_jq_eq "SLOW 每页上限 1" 1 '.operation_count' "$WORK/slow-p1.json"
assert_jq_eq "SLOW 首行公开键" "$A1_KEY" '.operations[0].key' "$WORK/slow-p1.json"
jq -e --arg A1_KEY "$A1_KEY" --arg A_NO "$A_NO" \
  '.operations[0].op=="upsert"
   and .operations[0].row.key==$A1_KEY
   and .operations[0].row.broadcast_no==$A_NO
   and .operations[0].row.display_name=="林岚"
   and .operations[0].row.seg_index==1
   and .operations[0].row.duration_seconds==800' \
  "$WORK/slow-p1.json" >/dev/null || fail "SLOW 首行公开字段不正确"
echo "  ok: SLOW 首行公开字段正确（不含 pid/原始姓名/回执）" >&2
apply_page "$WORK/slow-view.json" "$WORK/slow-p1.json"
jq -c '.operations[]?' "$WORK/slow-p1.json" >> "$WORK/slow-head-ops.jsonl"

code="$(claim_page "$SLOW_TOKEN" "$WORK/slow-p1-repeat.json")"
assert_eq "SLOW 重复领取 200" 200 "$code"
assert_jq_eq "重复领取取回同一页号" 1 '.page_no' "$WORK/slow-p1-repeat.json"
assert_jq "重复领取标记 repeated" '.repeated==true' "$WORK/slow-p1-repeat.json"

code="$(claim_page "$FAST_TOKEN" "$WORK/fast-p1.json")"
assert_eq "FAST 首次领取 200" 200 "$code"
assert_jq_eq "FAST 第 1 页号" 1 '.page_no' "$WORK/fast-p1.json"
assert_jq_eq "FAST 第一页两个操作" 2 '.operation_count' "$WORK/fast-p1.json"
assert_jq_eq "FAST 第一页键顺序" "$A1_KEY,$A2_KEY" \
  '([.operations[].key] | join(","))' "$WORK/fast-p1.json"
apply_page "$WORK/fast-view.json" "$WORK/fast-p1.json"
jq -c '.operations[]?' "$WORK/fast-p1.json" >> "$WORK/fast-head-ops.jsonl"
code="$(confirm_page "$FAST_TOKEN" 1 "$WORK/fast-confirm-p1.json")"
assert_eq "FAST 整页确认 200" 200 "$code"
assert_jq "FAST 确认结果" '.confirmed==true and .replayed==false' \
  "$WORK/fast-confirm-p1.json"
code="$(confirm_page "$FAST_TOKEN" 1 "$WORK/fast-confirm-p1-repeat.json")"
assert_eq "FAST 重复确认已成功页 200" 200 "$code"
assert_jq "已成功确认页可重报" '.confirmed==true and .replayed==true' \
  "$WORK/fast-confirm-p1-repeat.json"

# --------------------------------------------------------------------------- #
say "5/8 ★ 撤回 Alina 同意：恰好发生在 SLOW 发页与确认之间"
# --------------------------------------------------------------------------- #
A_PID="$(cat "$WORK/pid-alina")"
jq -n --arg rid "$RID-withdraw-alina" --argjson pid "$A_PID" '{
  request_id:$rid, participant:$pid
}' > "$WORK/withdraw-alina.json"
req_post_ok "赛务撤回 Alina 公开同意" \
  "/api/broadcasts/$BC_ID/consents/withdraw" \
  "$WORK/withdraw-alina.json" "$WORK/withdraw-alina-resp.json"
assert_jq "撤回响应状态" '.status=="withdrawn" and .changed==true' \
  "$WORK/withdraw-alina-resp.json"
jq -e --arg k1 "$A1_KEY" --arg k2 "$A2_KEY" \
  '(.withdrawn_row_keys | index($k1)) != null
   and (.withdrawn_row_keys | index($k2)) != null' \
  "$WORK/withdraw-alina-resp.json" >/dev/null || fail "撤回响应未列出 A1/A2"
echo "  ok: 撤回事件已提交；SLOW 旧页仍在客户端手中且尚未确认"

code="$(confirm_page "$SLOW_TOKEN" 1 "$WORK/slow-confirm-old.json")"
assert_eq "SLOW 确认过时旧页被拒绝" 409 "$code"
assert_jq "旧页确认返回 broadcast_page_stale" \
  '.error=="broadcast_page_stale" and .details.page_no==1' \
  "$WORK/slow-confirm-old.json"
echo "  ok: 作废页没有推进确认进度"

code="$(claim_page "$SLOW_TOKEN" "$WORK/slow-corr.json")"
assert_eq "SLOW 领取纠正页 200" 200 "$code"
assert_jq_eq "纠正页有更大页号" 2 '.page_no' "$WORK/slow-corr.json"
assert_jq_eq "纠正页取代旧页号" 1 '.replaces_page_no' "$WORK/slow-corr.json"
assert_jq_eq "纠正页只含一个操作" 1 '.operation_count' "$WORK/slow-corr.json"
jq -e --arg k "$A1_KEY" \
  '.operations[0].op=="delete" and .operations[0].key==$k' \
  "$WORK/slow-corr.json" >/dev/null || fail "SLOW 纠正页必须删除它领过的 A1"
echo "  ok: 纠正页为 delete $A1_KEY（即使旧页从未确认）"
apply_page "$WORK/slow-view.json" "$WORK/slow-corr.json"
jq -c '.operations[]?' "$WORK/slow-corr.json" >> "$WORK/slow-head-ops.jsonl"
if jq -e --arg k "$A1_KEY" 'has($k)' "$WORK/slow-view.json" >/dev/null; then
  fail "应用纠正页后 SLOW 本地仍有 A1"
fi
code="$(confirm_page "$SLOW_TOKEN" 2 "$WORK/slow-confirm-corr.json")"
assert_eq "SLOW 确认纠正页 200" 200 "$code"
assert_jq "SLOW 纠正页确认成功" '.confirmed==true and .page_no==2' \
  "$WORK/slow-confirm-corr.json"

# FAST 下一次领取必须先拿到 A1/A2 删除；它已经确认过这两行。
code="$(claim_page "$FAST_TOKEN" "$WORK/fast-after-a.json")"
assert_eq "FAST 撤回后领取 200" 200 "$code"
assert_jq_eq "FAST 撤回后第 2 页号" 2 '.page_no' "$WORK/fast-after-a.json"
assert_jq_eq "FAST 撤回后首页为两个删除" "$A1_KEY,$A2_KEY" \
  '([.operations[] | select(.op=="delete") | .key] | join(","))' \
  "$WORK/fast-after-a.json"
assert_jq "FAST 该页没有夹带被撤内容" \
  'all(.operations[]; .op=="delete")' "$WORK/fast-after-a.json"
apply_page "$WORK/fast-view.json" "$WORK/fast-after-a.json"
jq -c '.operations[]?' "$WORK/fast-after-a.json" >> "$WORK/fast-head-ops.jsonl"
code="$(confirm_page "$FAST_TOKEN" 2 "$WORK/fast-confirm-after-a.json")"
assert_eq "FAST 确认 A 删除页 200" 200 "$code"
assert_jq "FAST A 删除页确认成功" '.confirmed==true' \
  "$WORK/fast-confirm-after-a.json"

# --------------------------------------------------------------------------- #
say "6/8 两块屏按各自页上限继续领取，IDLE 首次接入"
# --------------------------------------------------------------------------- #
catch_up "$SLOW_TOKEN" "$WORK/slow-view.json" slow-tail
catch_up "$FAST_TOKEN" "$WORK/fast-view.json" fast-tail
catch_up "$IDLE_TOKEN" "$WORK/idle-view.json" idle

assert_view_keys "$WORK/slow-view.json" "$B1_KEY,$B2_KEY,$C1_KEY,$C2_KEY"
assert_view_keys "$WORK/fast-view.json" "$B1_KEY,$B2_KEY,$C1_KEY,$C2_KEY"
assert_view_keys "$WORK/idle-view.json" "$B1_KEY,$B2_KEY,$C1_KEY,$C2_KEY"

jq -e --arg k "$B1_KEY" '.[$k].duration_seconds==700' "$WORK/slow-view.json" >/dev/null || fail "SLOW B1 秒数错误"
jq -e --arg k "$B2_KEY" '.[$k].duration_seconds==120' "$WORK/slow-view.json" >/dev/null || fail "SLOW B2 秒数错误"
jq -e --arg k "$C1_KEY" '.[$k].duration_seconds==680' "$WORK/fast-view.json" >/dev/null || fail "FAST C1 秒数错误"
jq -e --arg k "$C2_KEY" '.[$k].duration_seconds==60' "$WORK/idle-view.json" >/dev/null || fail "IDLE C2 秒数错误"
echo "  ok: 三块屏最终都只显示 B/C 四个当前公开行" >&2

# SLOW 只领过 A1：全部操作日志中应有 A1 的 upsert+delete，绝无 A2。
if jq -s -e --arg k "$A2_KEY" 'any(.[]; .key==$k)' \
   "$WORK/slow-head-ops.jsonl" "$WORK/slow-tail-ops.jsonl" >/dev/null; then
  fail "SLOW 从未领取 A2，却收到了 A2 操作"
fi
assert_eq "SLOW 对 A1 恰好一次删除" 1 \
  "$(jq -s --arg k "$A1_KEY" '[.[] | select(.op=="delete" and .key==$k)] | length' \
     "$WORK/slow-head-ops.jsonl" "$WORK/slow-tail-ops.jsonl")"
assert_eq "IDLE 全程没有删除操作" 0 \
  "$(jq -s '[.[] | select(.op=="delete")] | length' "$WORK/idle-ops.jsonl")"
assert_eq "IDLE 首次同步恰好 4 个 upsert" 4 \
  "$(jq -s '[.[] | select(.op=="upsert")] | length' "$WORK/idle-ops.jsonl")"
echo "  ok: 删除只发给领过对应行的屏幕；IDLE 未收到 A 删除"

# --------------------------------------------------------------------------- #
say "7/8 重启服务：原凭据、页号和已确认画面继续可用"
# --------------------------------------------------------------------------- #
restart_server
req_get_ok "重启后健康检查" /api/health "$WORK/health-after-restart.json"
code="$(get_json /api/screens/me "$WORK/me-slow-after.json" "$SLOW_TOKEN")"
assert_eq "重启后 SLOW /me 200" 200 "$code"
assert_jq_eq "SLOW 重启后确认进度仍为 6" 6 '.confirmed_page_no' "$WORK/me-slow-after.json"
assert_jq_eq "SLOW 重启后无未确认页" null '.pending_page_no' "$WORK/me-slow-after.json"
code="$(get_json /api/screens/me "$WORK/me-fast-after.json" "$FAST_TOKEN")"
assert_eq "重启后 FAST /me 200" 200 "$code"
assert_jq_eq "FAST 重启后确认进度仍为 4" 4 '.confirmed_page_no' "$WORK/me-fast-after.json"
code="$(get_json /api/screens/me "$WORK/me-idle-after.json" "$IDLE_TOKEN")"
assert_eq "重启后 IDLE /me 200" 200 "$code"
assert_jq_eq "IDLE 重启后确认进度仍为 4" 4 '.confirmed_page_no' "$WORK/me-idle-after.json"

for pair in "slow $SLOW_TOKEN" "fast $FAST_TOKEN" "idle $IDLE_TOKEN"; do
  set -- $pair
  tag="$1"; token="$2"
  code="$(claim_page "$token" "$WORK/$tag-after-restart.json")"
  assert_eq "$tag 重启后领取 200" 200 "$code"
  assert_jq "$tag 重启后无变化返回空结果" '.status=="up_to_date" and .operations==[] and .page_no==null' \
    "$WORK/$tag-after-restart.json"
done

# --------------------------------------------------------------------------- #
say "8/8 签认中止：Bruno 旧秒数保留在赛务侧，但不能继续上屏"
# --------------------------------------------------------------------------- #
B_PID="$(cat "$WORK/pid-bruno")"
jq -n --arg pid "$B_PID" '{participant:($pid|tonumber), receipts:[
  {device_key:"timer",local_time:500,control_code:"B",visit_no:2,
   source_key:"bruno-B-v2",replaces:"bruno-A"},
  {device_key:"timer",local_time:1070,control_code:"C2",visit_no:3,
   source_key:"bruno-C2-v2",replaces:"bruno-C2"},
  {device_key:"timer",local_time:1200,control_code:"C3",visit_no:4,
   source_key:"bruno-C3-v2",replaces:"bruno-C3"}
]}' > "$WORK/suspend-bruno-receipts.json"
req_post_ok "提交 Bruno 改道替换证据" /api/receipts \
  "$WORK/suspend-bruno-receipts.json" "$WORK/suspend-bruno-receipts-resp.json"

jq -n --argjson pid "$B_PID" '{pid:$pid,route_name:"RACE"}' \
  > "$WORK/adjudicate-bruno-suspend.json"
req_post_ok "重新裁定 Bruno（应中止 changed）" /api/adjudicate \
  "$WORK/adjudicate-bruno-suspend.json" "$WORK/verdict-bruno-suspend.json"
assert_jq "Bruno 两段均因结果改变中止" \
  '[.certification_actions[] | select(.action=="suspended_changed")] | length==2' \
  "$WORK/verdict-bruno-suspend.json"

code="$(get_json "/api/certifications?pid=$B_PID&route_name=RACE" \
  "$WORK/cert-bruno-suspended.json")"
assert_eq "查询 Bruno 签认状态 200" 200 "$code"
jq -e --argjson b1 700 --argjson b2 120 '
  (.certifications[] | select(.seg_index==1) | .status=="suspended"
   and .duration==$b1 and .reason=="changed")
  and (.certifications[] | select(.seg_index==2) | .status=="suspended"
   and .duration==$b2 and .reason=="changed")' \
  "$WORK/cert-bruno-suspended.json" >/dev/null \
  || fail "中止记录必须保留 Bruno 旧秒数 700/120"
echo "  ok: 赛务侧中止记录保留旧秒数 700/120"

req_get_ok "查询播报当前公开行" "/api/broadcasts/$BC_ID" \
  "$WORK/bc-final-before-b-delete.json"
jq -e --arg b "$B_NO" \
  '[.current_public_rows[] | select(.broadcast_no==$b)] | length==0' \
  "$WORK/bc-final-before-b-delete.json" >/dev/null \
  || fail "Bruno 中止后仍有公开行"
echo "  ok: 播报当前结果已不含 Bruno 的旧秒数"

# 三块屏都已确认过 Bruno 行；继续领取/确认即可收到删除并收敛到 Chen。
catch_up "$SLOW_TOKEN" "$WORK/slow-view.json" slow-b-suspend
catch_up "$FAST_TOKEN" "$WORK/fast-view.json" fast-b-suspend
catch_up "$IDLE_TOKEN" "$WORK/idle-view.json" idle-b-suspend

assert_view_keys "$WORK/slow-view.json" "$C1_KEY,$C2_KEY"
assert_view_keys "$WORK/fast-view.json" "$C1_KEY,$C2_KEY"
assert_view_keys "$WORK/idle-view.json" "$C1_KEY,$C2_KEY"
for tag in slow-b-suspend fast-b-suspend idle-b-suspend; do
  assert_eq "$tag 收到 Bruno 删除操作" 2 \
    "$(jq -s --arg b "$B_NO" \
       '[.[] | select(.op=="delete" and (.key|startswith($b+"#S")))] | length' \
       "$WORK/$tag-ops.jsonl")"
done

say "最终对账"
echo "  播报场次: $BC_ID ($(jq -r '.code' "$WORK/bc.json"))"
echo "  Alina 同意编号: $A_NO（已撤回；SLOW 只删 A1，FAST 删 A1/A2，IDLE 未收 A）"
echo "  Bruno 同意编号: $B_NO（签认中止；三屏均删除 B1/B2）"
echo "  Chen  同意编号: $C_NO（继续显示 680/60 秒）"
for pair in "SLOW $WORK/slow-view.json" "FAST $WORK/fast-view.json" "IDLE $WORK/idle-view.json"; do
  set -- $pair
  name="$1"; view="$2"
  echo "  $name 最终画面: $(jq -c 'to_entries | map({key:.key,broadcast_no:.value.broadcast_no,display_name:.value.display_name,seg_index:.value.seg_index,duration_seconds:.value.duration_seconds})' "$view")"
done
echo
echo "REPLAY_OK: 撤回发生在发页与确认之间；两块（及第三块）屏幕已按各自进度收敛。"
