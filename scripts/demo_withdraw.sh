#!/usr/bin/env bash
# 撤下 / 重新纳入 / 旧提交号重算 的 curl 演示。
# 用法：
#   BASE_URL=http://localhost:8000 scripts/demo_withdraw.sh
# 依赖：curl（提取提交号用到 grep/cut）。断言复核见 scripts/verify_withdraw.py。
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
DAY="${DAY:-2026-11-29}"
TS="${DAY}T"

post() {  # post <path> <json>
  curl -sS -X POST "${BASE_URL}$1" \
    -H 'Content-Type: application/json' \
    -d "$2"
  echo
}

commit_of() {  # 从上一条 JSON 里提取 commit_id
  grep -o '"commit_id":[0-9]*' | cut -d: -f2 | sed -n '1p' || true
}

echo "== 1. 登记应报航班 CA2001 / CA2002 / CA2003 =="
REG=$(post /api/flights "{
  \"report_date\": \"${DAY}\",
  \"flight_nos\": [\"CA2001\", \"CA2002\", \"CA2003\"]
}")
echo "$REG"

echo "== 2. 首轮报送：三班各入仓一条修订 =="
post /api/revisions "{
  \"report_date\": \"${DAY}\",
  \"revisions\": [
    {\"flight_no\": \"CA2001\", \"revision\": 1,
     \"ingested_at\": \"${TS}08:30:00Z\", \"status\": \"准点\"},
    {\"flight_no\": \"CA2002\", \"revision\": 1,
     \"ingested_at\": \"${TS}09:00:00Z\", \"status\": \"延误\"},
    {\"flight_no\": \"CA2003\", \"revision\": 1,
     \"ingested_at\": \"${TS}09:30:00Z\", \"status\": \"取消\"}
  ]
}"

echo "== 3. 首轮全员试算（记录台账提交号，供后面旧版重算） =="
FULL=$(post /api/trials "{
  \"report_date\": \"${DAY}\",
  \"trial_start\": \"${TS}08:00:00Z\",
  \"review_at\":    \"${TS}12:00:00Z\"
}")
echo "$FULL"
ROUND1_COMMIT=$(echo "$FULL" | commit_of)
echo ">>> 首轮台账提交号: ${ROUND1_COMMIT}"

echo "== 4. 撤下 CA2003（航班改由别的机场起飞），返回台账提交号 =="
WD=$(post /api/flights/withdraw "{
  \"report_date\": \"${DAY}\",
  \"flight_no\": \"CA2003\"
}")
echo "$WD"
WITHDRAW_COMMIT=$(echo "$WD" | commit_of)
echo ">>> 撤下台账提交号: ${WITHDRAW_COMMIT}"

echo "== 5. 查当前应报名单：CA2003 已不在册 =="
curl -sS "${BASE_URL}/api/flights?report_date=${DAY}"; echo

echo "== 6. 撤下期间试算：名单略过 CA2003，不计缺报 =="
post /api/trials "{
  \"report_date\": \"${DAY}\",
  \"trial_start\": \"${TS}08:00:00Z\",
  \"review_at\":    \"${TS}12:00:00Z\"
}"

echo "== 7. 撤下期间给 CA2003 报修订：整批退回（404） =="
post /api/revisions "{
  \"report_date\": \"${DAY}\",
  \"revisions\": [
    {\"flight_no\": \"CA2003\", \"revision\": 2,
     \"ingested_at\": \"${TS}10:00:00Z\", \"status\": \"准点\"}
  ]
}"

echo "== 8. 原登记接口重新纳入 CA2003：另起一轮报送（reactivated 标注） =="
post /api/flights "{
  \"report_date\": \"${DAY}\",
  \"flight_nos\": [\"CA2003\"]
}"

echo "== 9. 查看轮次历史：第 1 轮已闭合、第 2 轮在册 =="
curl -sS "${BASE_URL}/api/flights/rounds?report_date=${DAY}"; echo

echo "== 10. 重新纳入后本轮尚无入仓 -> 复核计为缺报（close_at=null） =="
post /api/trials "{
  \"report_date\": \"${DAY}\",
  \"trial_start\": \"${TS}08:00:00Z\",
  \"review_at\":    \"${TS}12:00:00Z\"
}"

echo "== 11. 修订号仍按原规则判重：rev1 冲突 409；rev2 入账第 2 轮 =="
post /api/revisions "{
  \"report_date\": \"${DAY}\",
  \"revisions\": [
    {\"flight_no\": \"CA2003\", \"revision\": 1,
     \"ingested_at\": \"${TS}10:30:00Z\", \"status\": \"准点\"}
  ]
}"
REV2=$(post /api/revisions "{
  \"report_date\": \"${DAY}\",
  \"revisions\": [
    {\"flight_no\": \"CA2003\", \"revision\": 2,
     \"ingested_at\": \"${TS}10:30:00Z\", \"status\": \"准点\"}
  ]
}")
echo "$REV2"
ROUND2_COMMIT=$(echo "$REV2" | commit_of)
echo ">>> 第2轮修订提交号: ${ROUND2_COMMIT}"

echo "== 12. 旧提交号重算 A：首轮台账（${ROUND1_COMMIT}）-> 三班在册，CA2003 仅 rev1 =="
post /api/trials "{
  \"report_date\": \"${DAY}\",
  \"trial_start\": \"${TS}08:00:00Z\",
  \"review_at\":    \"${TS}12:00:00Z\",
  \"ledger_commit_id\": ${ROUND1_COMMIT}
}"

echo "== 13. 旧提交号重算 B：撤下台账（${WITHDRAW_COMMIT}）-> 无在册航班，400 =="
post /api/trials "{
  \"report_date\": \"${DAY}\",
  \"trial_start\": \"${TS}08:00:00Z\",
  \"review_at\":    \"${TS}12:00:00Z\",
  \"ledger_commit_id\": ${WITHDRAW_COMMIT}
}"

echo "== 14. 旧提交号重算 C：第2轮台账（${ROUND2_COMMIT}）-> CA2003 仅本轮 rev2 =="
post /api/trials "{
  \"report_date\": \"${DAY}\",
  \"trial_start\": \"${TS}08:00:00Z\",
  \"review_at\":    \"${TS}12:00:00Z\",
  \"ledger_commit_id\": ${ROUND2_COMMIT}
}"
