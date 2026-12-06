#!/usr/bin/env bash
# ===========================================================================
# 赛后奖金结算 HTTP 端到端可重放样例（curl + jq，零第三方依赖）。
#
# 演示任务要求的闭环：
#   1. 搭建 R1 双版本赛道 + 精确授时设备 + 四名选手并完成赛段签认；
#   2. 开立结算（名单固定 / 赛段 [1,2] / 名次奖 [10000,6000,3000] 分，池 19000）；
#   3. 发布 v1：甲 800 秒第 1 得 10000；乙/丙 950 并列 2-3 名各 4500；丁 960 第 4 无奖；
#   4. 按 v1 出批次 B1（甲 10000、乙 4500、丙 4500），验证 request_id 幂等与冲突；
#   5. 乙行在改榜前到账；重报同结果/改报相反结果的规则；
#   6. 替换甲的终点证据并两次裁定（第一次中止保留旧版、第二次确认新成绩 950）；
#   7. 发布 v2：甲/乙/丙 950 三人并列 1-3，组奖 19000 平分余 1 归 pid 最小的甲
#      -> 甲 6334、乙 6333、丙 6333；
#   8. 【旧榜在途款改榜后到账】甲的 PL000001 在 v2 发布后才报 paid；丙行拒付释放；
#   9. 账户查出甲多付 3666 可追收；超额退回被拒后登记 3666 退回；
#  10. 旧榜版不能再出新批次、选手超额批次整批拒绝；
#  11. 退回腾池后按 v2 给乙补发 1833、丙补发 6333（B2，合计恰为池可用 8166）；
#  12. 重启服务（同一库文件）验证在途批次可继续办理；乱序回执；
#  13. 最终三人应得=实付净额，奖金池可用 0；历史 v1 原样查回。
#
# 用法：
#   bash scripts/settlement_http_replay.sh                 # 自启临时服务（端口 8091）
#   BASE=http://127.0.0.1:8080 bash scripts/settlement_http_replay.sh
#       （对接已在运行的服务；此时跳过脚本内重启段）
# 环境变量：PORT（默认 8091） DB（默认 /tmp/settlement_http_replay.db）
# ===========================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT"

BASE="${BASE:-}"
PORT="${PORT:-8091}"
DB="${DB:-/tmp/settlement_http_replay.db}"
WORK="$(mktemp -d /tmp/settlement_replay_XXXX)"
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

# 断言两个标量相等
assert_eq() {
  local desc="$1" expected="$2" actual="$3"
  if [ "$expected" != "$actual" ]; then
    fail "$desc：期望 [$expected] 实际 [$actual]"
  fi
  echo "  ok: $desc = $actual"
}

# 断言 jq 表达式在文件上求值为 true
assert_true() {
  local desc="$1" expr="$2" file="$3" v
  v="$(jq -r "$expr" "$file" 2>/dev/null || echo PARSE_ERROR)"
  [ "$v" = "true" ] || { echo "---- $file ----"; cat "$file"; fail "$desc（$expr -> $v）"; }
  echo "  ok: $desc"
}

# POST JSON 文件，输出响应到 $WORK/out.json，打印 HTTP 状态码
post_file() {
  local path="$1" body="$2" out="${3:-$WORK/out.json}"
  curl -s -o "$out" -w '%{http_code}' -X POST "$BASE$path" \
    -H 'Content-Type: application/json' --data-binary "@$body"
}

get_path() {
  local path="$1" out="${2:-$WORK/out.json}"
  curl -s -o "$out" -w '%{http_code}' "$BASE$path"
}

# 期望某请求返回指定 HTTP 状态码
expect_status() {
  local desc="$1" want="$2" method="$3" path="$4" body="$5" code
  code="$(curl -s -o "$WORK/err.json" -w '%{http_code}' -X "$method" "$BASE$path" \
    -H 'Content-Type: application/json' ${body:+--data-binary "@$body"})"
  assert_eq "$desc" "$want" "$code"
  if [ "$want" != "200" ]; then
    echo "    响应：$(jq -c '{error,message,code:.error}' "$WORK/err.json" 2>/dev/null || cat "$WORK/err.json")"
  fi
}

if [ -z "$BASE" ]; then
  say "启动自有服务（db=$DB port=$PORT）"
  rm -f "$DB" "$DB-wal" "$DB-shm"
  PYTHONPATH="$ROOT" python3 -m app.main "$DB" 127.0.0.1 "$PORT" \
    >/tmp/settlement_replay_server.log 2>&1 &
  SERVER_PID=$!
  SELF_STARTED=1
  BASE="http://127.0.0.1:$PORT"
  for _ in $(seq 1 60); do
    curl -sf "$BASE/api/health" >/dev/null 2>&1 && break
    sleep 0.1
  done
  curl -sf "$BASE/api/health" >/dev/null || { tail -50 /tmp/settlement_replay_server.log; fail "服务未启动"; }
  echo "  server pid=$SERVER_PID base=$BASE"
else
  say "对接外部服务 $BASE（跳过自启与重启段）"
  curl -sf "$BASE/api/health" >/dev/null || fail "外部服务不可达：$BASE"
fi

# --------------------------------------------------------------------------- #
say "1. 搭建控制点 / 双版本路线 / 改道 / 精确设备"
# --------------------------------------------------------------------------- #
for row in '["C1","起点检查点","checkpoint"]' '["A","旧线替代点","alternate"]' \
           '["B","新线替代点","alternate"]' '["C2","中转检查点","checkpoint"]' \
           '["C3","终点检查点","checkpoint"]'; do
  jq -n -c --argjson a "$row" '{code:$a[0],name:$a[1],kind:$a[2]}' > "$WORK/ctl.json"
  code="$(post_file /api/controls "$WORK/ctl.json")"
  [ "$code" = "200" ] || fail "建控制点失败 $code"
done
cat > "$WORK/r_old.json" <<'JSON'
{"name":"R1","version":"old","sequence":["C1","A","C2","C3"]}
JSON
cat > "$WORK/r_new.json" <<'JSON'
{"name":"R1","version":"new","sequence":["C1","B","C2","C3"]}
JSON
post_file /api/routes "$WORK/r_old.json" >/dev/null
post_file /api/routes "$WORK/r_new.json" >/dev/null
cat > "$WORK/div.json" <<'JSON'
{"route_name":"R1","effect_time":1000,"grace":60}
JSON
post_file /api/diversions "$WORK/div.json" >/dev/null
cat > "$WORK/dev.json" <<'JSON'
{"device_key":"d1","name":"精确记录器","drift_num":0,"drift_den":1}
JSON
post_file /api/devices "$WORK/dev.json" >/dev/null
cat > "$WORK/cal0.json" <<'JSON'
{"device_key":"d1","local_time":0,"low":0,"high":0}
JSON
cat > "$WORK/cal1.json" <<'JSON'
{"device_key":"d1","local_time":100000,"low":0,"high":0}
JSON
post_file /api/calibrations "$WORK/cal0.json" >/dev/null
post_file /api/calibrations "$WORK/cal1.json" >/dev/null
echo "  赛道与设备就绪"

# --------------------------------------------------------------------------- #
say "2. 报名四名选手并提交 v1 证据、裁定签认"
# --------------------------------------------------------------------------- #
for name in "甲-旧冠军" "乙-并列" "丙-并列" "丁-末位"; do
  jq -n -c --arg n "$name" '{name:$n}' > "$WORK/p.json"
  post_file /api/participants "$WORK/p.json" >/dev/null
done

cat > "$WORK/rec_jia.json" <<'JSON'
{"participant":"甲-旧冠军","receipts":[
  {"device_key":"d1","local_time":100,"control_code":"C1","visit_no":1,"source_key":"sh-j-c1"},
  {"device_key":"d1","local_time":500,"control_code":"A","visit_no":2,"source_key":"sh-j-a"},
  {"device_key":"d1","local_time":800,"control_code":"C2","visit_no":3,"source_key":"sh-j-c2"},
  {"device_key":"d1","local_time":900,"control_code":"C3","visit_no":4,"source_key":"sh-j-c3"}]}
JSON
cat > "$WORK/rec_yi.json" <<'JSON'
{"participant":"乙-并列","receipts":[
  {"device_key":"d1","local_time":100,"control_code":"C1","visit_no":1,"source_key":"sh-y-c1"},
  {"device_key":"d1","local_time":500,"control_code":"A","visit_no":2,"source_key":"sh-y-a"},
  {"device_key":"d1","local_time":900,"control_code":"C2","visit_no":3,"source_key":"sh-y-c2"},
  {"device_key":"d1","local_time":1050,"control_code":"C3","visit_no":4,"source_key":"sh-y-c3"}]}
JSON
cat > "$WORK/rec_bing.json" <<'JSON'
{"participant":"丙-并列","receipts":[
  {"device_key":"d1","local_time":100,"control_code":"C1","visit_no":1,"source_key":"sh-b-c1"},
  {"device_key":"d1","local_time":500,"control_code":"A","visit_no":2,"source_key":"sh-b-a"},
  {"device_key":"d1","local_time":900,"control_code":"C2","visit_no":3,"source_key":"sh-b-c2"},
  {"device_key":"d1","local_time":1050,"control_code":"C3","visit_no":4,"source_key":"sh-b-c3"}]}
JSON
cat > "$WORK/rec_ding.json" <<'JSON'
{"participant":"丁-末位","receipts":[
  {"device_key":"d1","local_time":100,"control_code":"C1","visit_no":1,"source_key":"sh-d-c1"},
  {"device_key":"d1","local_time":500,"control_code":"A","visit_no":2,"source_key":"sh-d-a"},
  {"device_key":"d1","local_time":990,"control_code":"C2","visit_no":3,"source_key":"sh-d-c2"},
  {"device_key":"d1","local_time":1060,"control_code":"C3","visit_no":4,"source_key":"sh-d-c3"}]}
JSON
for f in rec_jia rec_yi rec_bing rec_ding; do
  code="$(post_file /api/receipts "$WORK/$f.json" "$WORK/$f.resp.json")"
  [ "$code" = "200" ] || { cat "$WORK/$f.resp.json"; fail "证据提交失败 $f"; }
done
for name in "甲-旧冠军" "乙-并列" "丙-并列" "丁-末位"; do
  jq -n -c --arg n "$name" '{pid:$n,route_name:"R1"}' > "$WORK/adj.json"
  code="$(post_file /api/adjudicate "$WORK/adj.json" "$WORK/adj.resp.json")"
  [ "$code" = "200" ] || { cat "$WORK/adj.resp.json"; fail "裁定失败 $name"; }
  assert_true "$name 两段均 confirmed" \
    '[.segments[] | select(.status=="confirmed")] | length==2' "$WORK/adj.resp.json"
done
echo "  v1 签认：甲总 800；乙/丙总 950；丁总 960"

# --------------------------------------------------------------------------- #
say "3. 开立结算并发布 v1 榜"
# --------------------------------------------------------------------------- #
cat > "$WORK/create.json" <<'JSON'
{"request_id":"sh-create-1","name":"HTTP 重放闭环结算","route_name":"R1",
 "segments":[1,2],"rank_prizes":[10000,6000,3000],
 "participants":["甲-旧冠军","乙-并列","丙-并列","丁-末位"]}
JSON
code="$(post_file /api/settlements "$WORK/create.json" "$WORK/create.resp.json")"
assert_eq "开立结算 HTTP 状态" "200" "$code"
SID="$(jq -r '.settlement_id' "$WORK/create.resp.json")"
assert_eq "奖金池=名次奖之和 19000 分" "19000" \
  "$(jq -r '.pool_total' "$WORK/create.resp.json")"
echo "  settlement_id=$SID"

cat > "$WORK/pub1.json" <<'JSON'
{"request_id":"sh-pub-1"}
JSON
code="$(post_file "/api/settlements/$SID/boards" "$WORK/pub1.json" "$WORK/b1.json")"
assert_eq "发布 v1 HTTP 状态" "200" "$code"
BID1="$(jq -r '.board_id' "$WORK/b1.json")"
assert_eq "v1 甲第1 得 10000" "10000" \
  "$(jq -r '.rankings[]|select(.name=="甲-旧冠军")|.amount' "$WORK/b1.json")"
assert_eq "v1 甲总秒数 800" "800" \
  "$(jq -r '.rankings[]|select(.name=="甲-旧冠军")|.total_seconds' "$WORK/b1.json")"
assert_eq "v1 乙并列名次起点 2" "2" \
  "$(jq -r '.rankings[]|select(.name=="乙-并列")|.rank' "$WORK/b1.json")"
assert_eq "v1 乙占连续名次末位 3" "3" \
  "$(jq -r '.rankings[]|select(.name=="乙-并列")|.rank_end' "$WORK/b1.json")"
assert_eq "v1 乙平分 4500" "4500" \
  "$(jq -r '.rankings[]|select(.name=="乙-并列")|.amount' "$WORK/b1.json")"
assert_eq "v1 丙平分 4500" "4500" \
  "$(jq -r '.rankings[]|select(.name=="丙-并列")|.amount' "$WORK/b1.json")"
assert_eq "v1 丁第4 未设奖金=0" "0" \
  "$(jq -r '.rankings[]|select(.name=="丁-末位")|.amount' "$WORK/b1.json")"
assert_true "v1 奖金全额分配" '.allocated_total==19000' "$WORK/b1.json"

# --------------------------------------------------------------------------- #
say "4. 财务按 v1 提交批次 B1（三行，合计 19000=池）"
# --------------------------------------------------------------------------- #
jq -n -c --argjson bid "$BID1" '{
  request_id:"sh-batch-1", board_id:$bid,
  lines:[
    {participant:"甲-旧冠军",amount:10000},
    {participant:"乙-并列",amount:4500},
    {participant:"丙-并列",amount:4500}]}' > "$WORK/b1req.json"
code="$(post_file "/api/settlements/$SID/batches" "$WORK/b1req.json" "$WORK/b1batch.json")"
assert_eq "提交 B1 HTTP 状态" "200" "$code"
assert_eq "批次号 B0001" "B0001" "$(jq -r '.batch_no' "$WORK/b1batch.json")"
L_JIA="$(jq -r '.lines[0].line_no' "$WORK/b1batch.json")"
L_YI="$(jq -r '.lines[1].line_no' "$WORK/b1batch.json")"
L_BING="$(jq -r '.lines[2].line_no' "$WORK/b1batch.json")"
echo "  行编号：甲=$L_JIA 乙=$L_YI 丙=$L_BING"
for ln in "$L_JIA" "$L_YI" "$L_BING"; do
  if [[ "$ln" =~ ^PL[0-9]{6}$ ]]; then
    echo "  ok: 行号格式独立编号 $ln"
  else
    fail "行号格式不符：$ln"
  fi
done

# 同 request_id 原样重送 -> 取原结果
code="$(post_file "/api/settlements/$SID/batches" "$WORK/b1req.json" "$WORK/b1replay.json")"
assert_eq "幂等重放 HTTP 状态" "200" "$code"
assert_eq "幂等重放返回同一批次" \
  "$(jq -r '.batch_id' "$WORK/b1batch.json")" \
  "$(jq -r '.batch_id' "$WORK/b1replay.json")"
assert_eq "幂等重放行号一致" \
  "$(jq -r '[.lines[].line_no]|join(",")' "$WORK/b1batch.json")" \
  "$(jq -r '[.lines[].line_no]|join(",")' "$WORK/b1replay.json")"
# 同号改内容 -> 409
jq '.lines[0].amount=9999' "$WORK/b1req.json" > "$WORK/b1conflict.json"
expect_status "同请求号改内容报冲突" "409" POST \
  "/api/settlements/$SID/batches" "$WORK/b1conflict.json"

# --------------------------------------------------------------------------- #
say "5. 乙行改榜前到账；重报同结果允许；改报相反 409"
# --------------------------------------------------------------------------- #
jq -n -c --arg ln "$L_YI" '{request_id:"sh-rcpt-yi",line_no:$ln,result:"paid",bank_ref:"BANK-YI-1"}' \
  > "$WORK/rcpt_yi.json"
code="$(post_file /api/bank-receipts "$WORK/rcpt_yi.json" "$WORK/rcpt_yi.resp.json")"
assert_eq "乙行到账 HTTP" "200" "$code"
assert_eq "乙行状态 paid" "paid" "$(jq -r '.status' "$WORK/rcpt_yi.resp.json")"
assert_eq "乙行动作 transitioned" "transitioned" \
  "$(jq -r '.action' "$WORK/rcpt_yi.resp.json")"
jq -n -c --arg ln "$L_YI" '{request_id:"sh-rcpt-yi-dup",line_no:$ln,result:"paid"}' \
  > "$WORK/rcpt_yi_dup.json"
post_file /api/bank-receipts "$WORK/rcpt_yi_dup.json" "$WORK/rcpt_yi_dup.resp.json" >/dev/null
assert_eq "终态重报同结果" "replayed_same_result" \
  "$(jq -r '.action' "$WORK/rcpt_yi_dup.resp.json")"
assert_eq "重报标记 duplicate=1" "1" "$(jq -r '.duplicate' "$WORK/rcpt_yi_dup.resp.json")"
jq -n -c --arg ln "$L_YI" '{request_id:"sh-rcpt-yi-flip",line_no:$ln,result:"rejected"}' \
  > "$WORK/rcpt_yi_flip.json"
expect_status "已到账行改报拒付冲突" "409" POST /api/bank-receipts "$WORK/rcpt_yi_flip.json"
jq -n -c '{request_id:"sh-rcpt-missing",line_no:"PL999999",result:"paid"}' \
  > "$WORK/rcpt_missing.json"
expect_status "未知行回执 404" "404" POST /api/bank-receipts "$WORK/rcpt_missing.json"

# --------------------------------------------------------------------------- #
say "6. 改榜证据：替换甲终点 C3=1050，两次裁定确认新成绩 950"
# --------------------------------------------------------------------------- #
cat > "$WORK/chg_jia.json" <<'JSON'
{"participant":"甲-旧冠军","receipts":[
  {"device_key":"d1","local_time":1050,"control_code":"C3","visit_no":4,
   "source_key":"sh-j-c3-v2","replaces":"sh-j-c3"}]}
JSON
code="$(post_file /api/receipts "$WORK/chg_jia.json" "$WORK/chg_jia.resp.json")"
assert_eq "替换证据 HTTP" "200" "$code"
jq -n -c '{pid:"甲-旧冠军",route_name:"R1"}' > "$WORK/adj_jia.json"
post_file /api/adjudicate "$WORK/adj_jia.json" "$WORK/adj_jia1.json" >/dev/null
c2_first="$(jq -r '.certification_actions[]|select(.seg_index==2)|.action' "$WORK/adj_jia1.json")"
assert_eq "首次重裁赛段2 中止 changed（保留旧版）" "suspended_changed" "$c2_first"
post_file /api/adjudicate "$WORK/adj_jia.json" "$WORK/adj_jia2.json" >/dev/null
c2_second="$(jq -r '.certification_actions[]|select(.seg_index==2)|.action' "$WORK/adj_jia2.json")"
assert_eq "二次裁定确认新成绩" "confirmed" "$c2_second"

# --------------------------------------------------------------------------- #
say "7. 赛务发布 v2：三人 950 并列 1-3，余 1 分归 pid 最小的甲"
# --------------------------------------------------------------------------- #
cat > "$WORK/pub2.json" <<'JSON'
{"request_id":"sh-pub-2"}
JSON
code="$(post_file "/api/settlements/$SID/boards" "$WORK/pub2.json" "$WORK/b2.json")"
assert_eq "发布 v2 HTTP" "200" "$code"
BID2="$(jq -r '.board_id' "$WORK/b2.json")"
assert_eq "v2 版本号 2" "2" "$(jq -r '.version_no' "$WORK/b2.json")"
assert_eq "v2 甲新总秒 950" "950" \
  "$(jq -r '.rankings[]|select(.name=="甲-旧冠军")|.total_seconds' "$WORK/b2.json")"
assert_eq "v2 三人并列名次起点 1" "1" \
  "$(jq -r '[.rankings[]|select(.name=="乙-并列")|.rank][0]' "$WORK/b2.json")"
assert_eq "v2 甲分得 6334（余分+1）" "6334" \
  "$(jq -r '.rankings[]|select(.name=="甲-旧冠军")|.amount' "$WORK/b2.json")"
assert_eq "v2 甲余分标记 1" "1" \
  "$(jq -r '.rankings[]|select(.name=="甲-旧冠军")|.remainder_bonus' "$WORK/b2.json")"
assert_eq "v2 乙分得 6333" "6333" \
  "$(jq -r '.rankings[]|select(.name=="乙-并列")|.amount' "$WORK/b2.json")"
assert_eq "v2 丙分得 6333" "6333" \
  "$(jq -r '.rankings[]|select(.name=="丙-并列")|.amount' "$WORK/b2.json")"
assert_true "v2 奖金全额分配 19000" '.allocated_total==19000' "$WORK/b2.json"

# --------------------------------------------------------------------------- #
say "8. 旧榜在途款改榜后到账（甲 PL1 paid）；丙 PL3 拒付释放"
# --------------------------------------------------------------------------- #
jq -n -c --arg ln "$L_JIA" '{request_id:"sh-rcpt-jia-after",line_no:$ln,result:"paid",bank_ref:"BANK-JIA-LATE"}' \
  > "$WORK/rcpt_jia.json"
code="$(post_file /api/bank-receipts "$WORK/rcpt_jia.json" "$WORK/rcpt_jia.resp.json")"
assert_eq "旧榜甲行改榜后到账 HTTP" "200" "$code"
assert_eq "甲行动作 transitioned" "transitioned" \
  "$(jq -r '.action' "$WORK/rcpt_jia.resp.json")"
assert_eq "甲行状态 paid" "paid" "$(jq -r '.status' "$WORK/rcpt_jia.resp.json")"
jq -n -c --arg ln "$L_BING" '{request_id:"sh-rcpt-bing-rej",line_no:$ln,result:"rejected"}' \
  > "$WORK/rcpt_bing.json"
code="$(post_file /api/bank-receipts "$WORK/rcpt_bing.json" "$WORK/rcpt_bing.resp.json")"
assert_eq "丙行拒付 HTTP" "200" "$code"
assert_eq "丙行状态 rejected" "rejected" "$(jq -r '.status' "$WORK/rcpt_bing.resp.json")"

# --------------------------------------------------------------------------- #
say "9. 当前账户：甲应退 3666；乙尚需 1833；丙尚需 6333；池可用 4500"
# --------------------------------------------------------------------------- #
get_path "/api/settlements/$SID/accounts" "$WORK/acc1.json" >/dev/null
assert_eq "甲 当前应得 6334" "6334" \
  "$(jq -r '.accounts[]|select(.name=="甲-旧冠军")|.entitlement' "$WORK/acc1.json")"
assert_eq "甲 实付净额 10000" "10000" \
  "$(jq -r '.accounts[]|select(.name=="甲-旧冠军")|.net_paid' "$WORK/acc1.json")"
assert_eq "甲 可追收超额 3666" "3666" \
  "$(jq -r '.accounts[]|select(.name=="甲-旧冠军")|.recoverable_excess' "$WORK/acc1.json")"
assert_eq "乙 扣除在途尚需 1833" "1833" \
  "$(jq -r '.accounts[]|select(.name=="乙-并列")|.still_payable' "$WORK/acc1.json")"
assert_eq "丙 拒付释放后尚需 6333" "6333" \
  "$(jq -r '.accounts[]|select(.name=="丙-并列")|.still_payable' "$WORK/acc1.json")"
assert_eq "奖金池实际可用 4500" "4500" \
  "$(jq -r '.pool.available' "$WORK/acc1.json")"

# 退回越界校验
jq -n -c --arg ln "$L_JIA" '{request_id:"sh-rf-bad-amount",line_no:$ln,amount:4000}' \
  > "$WORK/rf_bad1.json"
expect_status "退回超可追收超额 -> 400" "400" POST /api/refunds "$WORK/rf_bad1.json"
jq -n -c --arg ln "$L_YI" '{request_id:"sh-rf-bad-yi",line_no:$ln,amount:1}' \
  > "$WORK/rf_bad2.json"
expect_status "乙未超额不能退 -> 400" "400" POST /api/refunds "$WORK/rf_bad2.json"
jq -n -c --arg ln "$L_BING" '{request_id:"sh-rf-bad-rej",line_no:$ln,amount:1}' \
  > "$WORK/rf_bad3.json"
expect_status "拒付行不能登记退回 -> 400" "400" POST /api/refunds "$WORK/rf_bad3.json"

say "10. 登记甲退回 3666（引用原到账行）"
jq -n -c --arg ln "$L_JIA" '{request_id:"sh-rf-1",line_no:$ln,amount:3666,reason:"改榜后多付，退回差额"}' \
  > "$WORK/rf1.json"
code="$(post_file /api/refunds "$WORK/rf1.json" "$WORK/rf1.resp.json")"
assert_eq "退回登记 HTTP" "200" "$code"
assert_eq "退回单号 RF000001" "RF000001" "$(jq -r '.refund_no' "$WORK/rf1.resp.json")"
get_path "/api/settlements/$SID/accounts" "$WORK/acc2.json" >/dev/null
assert_eq "退回后甲净额 6334=应得" "6334" \
  "$(jq -r '.accounts[]|select(.name=="甲-旧冠军")|.net_paid' "$WORK/acc2.json")"
assert_eq "退回后池可用腾到 8166" "8166" "$(jq -r '.pool.available' "$WORK/acc2.json")"
# 退满后再退 1 分被拒
jq -n -c --arg ln "$L_JIA" '{request_id:"sh-rf-extra",line_no:$ln,amount:1}' \
  > "$WORK/rf_extra.json"
expect_status "退满超额后再退 -> 400" "400" POST /api/refunds "$WORK/rf_extra.json"

# 旧榜版失效 + 选手超额整批拒绝
jq -n -c --argjson bid "$BID1" --arg name "乙-并列" '{
  request_id:"sh-batch-stale",board_id:$bid,lines:[{participant:$name,amount:1}]}' \
  > "$WORK/batch_stale.json"
expect_status "按已替代旧榜出新批次 -> 409" "409" POST \
  "/api/settlements/$SID/batches" "$WORK/batch_stale.json"
jq -n -c --argjson bid "$BID2" --arg name "甲-旧冠军" '{
  request_id:"sh-batch-over",board_id:$bid,lines:[{participant:$name,amount:1}]}' \
  > "$WORK/batch_over.json"
expect_status "选手超额批次整批拒绝 -> 400" "400" POST \
  "/api/settlements/$SID/batches" "$WORK/batch_over.json"
get_path "/api/settlements/$SID/batches" "$WORK/batches_before.json" >/dev/null
assert_eq "被拒批次不留记录（仍只有 B1）" "1" "$(jq '.batches|length' "$WORK/batches_before.json")"

# --------------------------------------------------------------------------- #
say "11. 退回入账后按 v2 给新赢家补发 B2（乙 1833 + 丙 6333 = 8166）"
# --------------------------------------------------------------------------- #
jq -n -c --argjson bid "$BID2" '{
  request_id:"sh-batch-2",board_id:$bid,
  lines:[{participant:"乙-并列",amount:1833},{participant:"丙-并列",amount:6333}]}' \
  > "$WORK/b2req.json"
code="$(post_file "/api/settlements/$SID/batches" "$WORK/b2req.json" "$WORK/b2batch.json")"
assert_eq "补发批次 B2 HTTP" "200" "$code"
assert_eq "补发批次号 B0002" "B0002" "$(jq -r '.batch_no' "$WORK/b2batch.json")"
L_YI2="$(jq -r '.lines[0].line_no' "$WORK/b2batch.json")"
L_BING2="$(jq -r '.lines[1].line_no' "$WORK/b2batch.json")"
echo "  补发行：乙=$L_YI2 丙=$L_BING2"

# --------------------------------------------------------------------------- #
say "12. 重启服务（同一库）验证在途款可继续办理；乱序回执"
# --------------------------------------------------------------------------- #
if [ "$SELF_STARTED" = "1" ]; then
  kill "$SERVER_PID" 2>/dev/null || true
  wait "$SERVER_PID" 2>/dev/null || true
  SERVER_PID=""
  PYTHONPATH="$ROOT" python3 -m app.main "$DB" 127.0.0.1 "$PORT" \
    >/tmp/settlement_replay_server2.log 2>&1 &
  SERVER_PID=$!
  for _ in $(seq 1 60); do
    curl -sf "$BASE/api/health" >/dev/null 2>&1 && break
    sleep 0.1
  done
  curl -sf "$BASE/api/health" >/dev/null || { tail -50 /tmp/settlement_replay_server2.log; fail "重启失败"; }
  echo "  服务已重启 pid=$SERVER_PID（库 $DB）"
  get_path "/api/settlements/$SID/accounts" "$WORK/acc_restart.json" >/dev/null
  assert_eq "重启后乙补发行仍在途 1833" "1833" \
    "$(jq -r '.accounts[]|select(.name=="乙-并列")|.in_flight' "$WORK/acc_restart.json")"
  assert_eq "重启后丙补发行仍在途 6333" "6333" \
    "$(jq -r '.accounts[]|select(.name=="丙-并列")|.in_flight' "$WORK/acc_restart.json")"
else
  echo "  外部 BASE 模式：跳过重启断言"
fi

# 乱序：先报丙补发(P L_BING2) 到账，再报乙补发(L_YI2) 到账
jq -n -c --arg ln "$L_BING2" '{request_id:"sh-rcpt-bing2",line_no:$ln,result:"paid"}' \
  > "$WORK/rcpt_bing2.json"
post_file /api/bank-receipts "$WORK/rcpt_bing2.json" "$WORK/rcpt_bing2.resp.json" >/dev/null
assert_eq "丙补发行到账" "paid" "$(jq -r '.status' "$WORK/rcpt_bing2.resp.json")"
jq -n -c --arg ln "$L_YI2" '{request_id:"sh-rcpt-yi2",line_no:$ln,result:"paid"}' \
  > "$WORK/rcpt_yi2.json"
post_file /api/bank-receipts "$WORK/rcpt_yi2.json" "$WORK/rcpt_yi2.resp.json" >/dev/null
assert_eq "乙补发行到账" "paid" "$(jq -r '.status' "$WORK/rcpt_yi2.resp.json")"

# --------------------------------------------------------------------------- #
say "13. 终态核对：人人结清、池可用 0；历史 v1 原样查回；原记录可查"
# --------------------------------------------------------------------------- #
get_path "/api/settlements/$SID/accounts" "$WORK/acc_final.json" >/dev/null
assert_eq "甲 实付净额=应得 6334" "6334" \
  "$(jq -r '.accounts[]|select(.name=="甲-旧冠军")|.net_paid' "$WORK/acc_final.json")"
assert_eq "乙 实付净额=应得 6333" "6333" \
  "$(jq -r '.accounts[]|select(.name=="乙-并列")|.net_paid' "$WORK/acc_final.json")"
assert_eq "丙 实付净额=应得 6333" "6333" \
  "$(jq -r '.accounts[]|select(.name=="丙-并列")|.net_paid' "$WORK/acc_final.json")"
assert_true "所有人尚需付款与可追收均为 0" \
  '[.accounts[] | select(.still_payable!=0 or .recoverable_excess!=0)] | length==0' \
  "$WORK/acc_final.json"
assert_eq "奖金池实付净额合计 19000" "19000" "$(jq -r '.pool.net_paid' "$WORK/acc_final.json")"
assert_eq "奖金池实际可用 0" "0" "$(jq -r '.pool.available' "$WORK/acc_final.json")"

get_path "/api/settlements/$SID/boards/$BID1" "$WORK/old1.json" >/dev/null
assert_eq "历史 v1 状态 superseded" "superseded" "$(jq -r '.status' "$WORK/old1.json")"
assert_eq "历史 v1 甲金额仍是 10000" "10000" \
  "$(jq -r '.rankings[]|select(.name=="甲-旧冠军")|.amount' "$WORK/old1.json")"
assert_eq "历史 v1 甲所用赛段2签认时长仍为 100" "100" \
  "$(jq -r '.rankings[]|select(.name=="甲-旧冠军")|.basis[1].duration' "$WORK/old1.json")"
assert_eq "历史 v1 甲签认依据含 evidence_fp" "true" \
  "$(jq -r '[.rankings[]|select(.name=="甲-旧冠军")|.basis[].evidence_fp] | length==2' "$WORK/old1.json")"

get_path "/api/settlements/$SID/refunds" "$WORK/refunds.json" >/dev/null
assert_eq "退回原记录 1 笔 RF000001/3666" "RF000001:3666" \
  "$(jq -r '.refunds[0]|.refund_no+":"+(.amount|tostring)' "$WORK/refunds.json")"
get_path "/api/payment-lines/$L_JIA" "$WORK/line_jia.json" >/dev/null
assert_true "甲行保留到账回执与退回记录" \
  '(.receipts|length>=1) and (.refunds|length==1) and .refunded_amount==3666' \
  "$WORK/line_jia.json"
get_path "/api/settlements/$SID/batches" "$WORK/batches_final.json" >/dev/null
assert_eq "批次原记录共 2 个" "2" "$(jq '.batches|length' "$WORK/batches_final.json")"

echo
echo "============================================================"
echo " 结算 HTTP 重放全部断言通过 ✅"
echo "  - 旧榜在途款（$L_JIA，甲 10000）改榜 v2 后到账"
echo "  - 甲退回 3666 入账后，按 v2 给乙补发 1833、丙补发 6333"
echo "  - 重启后继续办理，乱序回执，最终池可用 0、人人结清"
echo "  - 服务日志：/tmp/settlement_replay_server.log（首次）、/tmp/settlement_replay_server2.log（重启）"
echo "============================================================"
