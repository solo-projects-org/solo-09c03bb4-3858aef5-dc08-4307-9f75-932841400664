#!/usr/bin/env bash
# 端到端演示：录入 -> 试算（含暂时对齐后又变动）-> 缺报 -> 回填期间旧台账快照可复算。
# 用法：
#   BASE_URL=http://localhost:8000 scripts/demo.sh
# 依赖：curl。输出为原始 JSON，可用 scripts/verify_demo.py 做断言复核。
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
DAY="${DAY:-2026-11-28}"
BASE_TS="${DAY}T"

post() {  # post <path> <json>
  curl -sS -X POST "${BASE_URL}$1" \
    -H 'Content-Type: application/json' \
    -d "$2"
  echo
}

echo "== 1. 登记应报航班 CA1001 / CA1002 / CA1003 =="
post /api/flights "{
  \"report_date\": \"${DAY}\",
  \"flight_nos\": [\"CA1001\", \"CA1002\", \"CA1003\"]
}"

echo "== 2. CA1001：08:30 准点（与复核结果暂时对齐），09:00 改延误，10:00 又恢复准点 =="
post /api/revisions "{
  \"report_date\": \"${DAY}\",
  \"revisions\": [
    {\"flight_no\": \"CA1001\", \"revision\": 1,
     \"ingested_at\": \"${BASE_TS}08:30:00Z\", \"status\": \"准点\"},
    {\"flight_no\": \"CA1001\", \"revision\": 2,
     \"ingested_at\": \"${BASE_TS}09:00:00Z\", \"status\": \"延误\"},
    {\"flight_no\": \"CA1001\", \"revision\": 3,
     \"ingested_at\": \"${BASE_TS}10:00:00Z\", \"status\": \"准点\"}
  ]
}"

echo "== 3. CA1002：09:30 取消，11:00 修订为延误（复核结果），两条在同一请求内提交 =="
post /api/revisions "{
  \"report_date\": \"${DAY}\",
  \"revisions\": [
    {\"flight_no\": \"CA1002\", \"revision\": 1,
     \"ingested_at\": \"${BASE_TS}09:30:00Z\", \"status\": \"取消\"},
    {\"flight_no\": \"CA1002\", \"revision\": 2,
     \"ingested_at\": \"${BASE_TS}11:00:00Z\", \"status\": \"延误\"}
  ]
}"

echo "== 4. CA1002 同刻补报演示：同一时刻再入仓 rev3（取消），与 rev2 同批，最高修订号生效 =="
post /api/revisions "{
  \"report_date\": \"${DAY}\",
  \"revisions\": [
    {\"flight_no\": \"CA1002\", \"revision\": 3,
     \"ingested_at\": \"${BASE_TS}11:00:00Z\", \"status\": \"取消\"}
  ]
}"

echo "== 5. 首次试算（CA1003 缺报 -> close_at 应为 null，并列出缺报航班） =="
post /api/trials "{
  \"report_date\": \"${DAY}\",
  \"trial_start\": \"${BASE_TS}08:00:00Z\",
  \"review_at\":    \"${BASE_TS}12:00:00Z\"
}"

echo "== 6. 回填 CA1003：10:30 延误，11:30 准点（复核结果） =="
post /api/revisions "{
  \"report_date\": \"${DAY}\",
  \"revisions\": [
    {\"flight_no\": \"CA1003\", \"revision\": 1,
     \"ingested_at\": \"${BASE_TS}10:30:00Z\", \"status\": \"延误\"},
    {\"flight_no\": \"CA1003\", \"revision\": 2,
     \"ingested_at\": \"${BASE_TS}11:30:00Z\", \"status\": \"准点\"}
  ]
}"

echo "== 7. 再次试算：全部到齐，最早关账时刻取各班稳定时刻的最大值 =="
post /api/trials "{
  \"report_date\": \"${DAY}\",
  \"trial_start\": \"${BASE_TS}08:00:00Z\",
  \"review_at\":    \"${BASE_TS}12:00:00Z\"
}"

echo "== 8. 回填继续：CA1001 又来 rev4（11:40 延误），复核时刻同步后移到 13:00 =="
post /api/revisions "{
  \"report_date\": \"${DAY}\",
  \"revisions\": [
    {\"flight_no\": \"CA1001\", \"revision\": 4,
     \"ingested_at\": \"${BASE_TS}11:40:00Z\", \"status\": \"延误\"}
  ]
}"
post /api/trials "{
  \"report_date\": \"${DAY}\",
  \"trial_start\": \"${BASE_TS}08:00:00Z\",
  \"review_at\":    \"${BASE_TS}13:00:00Z\"
}"

echo "== 9. 查看提交台账与历史试算 =="
curl -sS "${BASE_URL}/api/commits"; echo
curl -sS "${BASE_URL}/api/trials"; echo
