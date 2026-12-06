#!/usr/bin/env bash
# 可重放 HTTP 样例：对运行中的后端（默认 127.0.0.1:8080）执行完整业务流。
# 用法：BASE=http://127.0.0.1:8099 bash scripts/http_replay.sh
set -euo pipefail
BASE="${BASE:-http://127.0.0.1:8080}"
j() { python3 -c "import sys,json;print(json.load(sys.stdin)$1)"; }

echo '== 健康检查 =='
curl -s "$BASE/api/health"; echo

echo '== 建控制点 =='
for row in '["C1","起点检查点","checkpoint"]' '["A","旧线替代点","alternate"]' \
           '["B","新线替代点","alternate"]' '["C2","中转检查点","checkpoint"]' \
           '["C3","终点检查点","checkpoint"]'; do
  set -- $(echo "$row" | python3 -c "import sys,json;a=json.load(sys.stdin);print(a[0],a[1],a[2])")
  curl -s -X POST "$BASE/api/controls" -H 'Content-Type: application/json' \
    -d "{\"code\":\"$1\",\"name\":\"$2\",\"kind\":\"$3\"}" >/dev/null
done
echo OK

echo '== 建路线两个版本 + 改道（T=1000, G=60）=='
curl -s -X POST "$BASE/api/routes" -H 'Content-Type: application/json' \
  -d '{"name":"R1","version":"old","sequence":["C1","A","C2","C3"]}'; echo
curl -s -X POST "$BASE/api/routes" -H 'Content-Type: application/json' \
  -d '{"name":"R1","version":"new","sequence":["C1","B","C2","C3"]}'; echo
curl -s -X POST "$BASE/api/diversions" -H 'Content-Type: application/json' \
  -d '{"route_name":"R1","effect_time":1000,"grace":60}'; echo

echo '== 设备授时（d1 精确；d2 宽域）=='
curl -s -X POST "$BASE/api/devices" -H 'Content-Type: application/json' \
  -d '{"device_key":"d1","name":"记录器一号","drift_num":0,"drift_den":1}'; echo
curl -s -X POST "$BASE/api/calibrations" -H 'Content-Type: application/json' \
  -d '{"device_key":"d1","local_time":0,"low":0,"high":0}'; echo
curl -s -X POST "$BASE/api/calibrations" -H 'Content-Type: application/json' \
  -d '{"device_key":"d1","local_time":100000,"low":0,"high":0}'; echo

echo '== 报名 =='
PID=$(curl -s -X POST "$BASE/api/participants" -H 'Content-Type: application/json' \
  -d '{"name":"http-选手"}' | j "['pid']")
echo "pid=$PID"

echo '== 提交多设备证据（老线全程在改道窗口内）=='
curl -s -X POST "$BASE/api/receipts" -H 'Content-Type: application/json' -d "{
  \"participant\": $PID,
  \"receipts\": [
    {\"device_key\":\"d1\",\"local_time\":100,\"control_code\":\"C1\",\"visit_no\":1,\"source_key\":\"h-c1\"},
    {\"device_key\":\"d1\",\"local_time\":500,\"control_code\":\"A\",\"visit_no\":2,\"source_key\":\"h-a\"},
    {\"device_key\":\"d1\",\"local_time\":900,\"control_code\":\"C2\",\"visit_no\":3,\"source_key\":\"h-c2\"},
    {\"device_key\":\"d1\",\"local_time\":1050,\"control_code\":\"C3\",\"visit_no\":4,\"source_key\":\"h-c3\"}
  ]}"; echo

echo '== 裁定并签认 =='
curl -s -X POST "$BASE/api/adjudicate" -H 'Content-Type: application/json' \
  -d "{\"pid\":$PID,\"route_name\":\"R1\"}"; echo

echo '== 重复上报（幂等，不产生新到访）=='
curl -s -X POST "$BASE/api/receipts" -H 'Content-Type: application/json' -d "{
  \"participant\": $PID,
  \"receipts\": [
    {\"device_key\":\"d1\",\"local_time\":100,\"control_code\":\"C1\",\"visit_no\":1,\"source_key\":\"h-c1\"}
  ]}"; echo

echo '== 查询到访合并 / 签认 / 完整裁定 =='
curl -s "$BASE/api/visits?pid=$PID"; echo
curl -s "$BASE/api/certifications?pid=$PID&route_name=R1"; echo
curl -s "$BASE/api/verdict?pid=$PID&route_name=R1" | python3 -m json.tool | head -40
