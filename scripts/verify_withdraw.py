#!/usr/bin/env python
"""撤下 / 重新纳入 / 旧提交号重算的端到端断言演示（仅用标准库）。

用法：python -I scripts/verify_withdraw.py [base_url]
对运行中的服务完整走一遍：
  登记 -> 首轮报送 -> 撤下（拿提交号）-> 撤下期间试算/修订被退回 ->
  重新纳入（另起一轮，本轮无入仓计缺报）-> 新一轮报送 -> 按旧提交号逐档重算。
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request


def call(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def main(base: str) -> int:
    day = "2026-11-29"
    t = lambda hhmm: f"{day}T{hhmm}:00Z"  # noqa: E731

    # 1) 登记三班，首轮各报一次
    _, reg = call("POST", f"{base}/api/flights", {
        "report_date": day,
        "flight_nos": ["CA2001", "CA2002", "CA2003"],
    })
    print(f"[1] 登记应报航班，提交号={reg['commit_id']}")
    call("POST", f"{base}/api/revisions", {
        "report_date": day,
        "revisions": [
            {"flight_no": "CA2001", "revision": 1,
             "ingested_at": t("08:30"), "status": "准点"},
            {"flight_no": "CA2002", "revision": 1,
             "ingested_at": t("09:00"), "status": "延误"},
            {"flight_no": "CA2003", "revision": 1,
             "ingested_at": t("09:30"), "status": "取消"},
        ],
    })

    # 首轮全员试算：无缺报，关账取最晚稳定时刻 09:30
    _, full = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
    })
    assert full["missing_flights"] == [] and full["close_at"] == t("09:30"), full
    round1_commit = full["ledger_commit_id"]
    print(f"[2] 首轮全员试算 close_at={full['close_at']}，台账提交号={round1_commit}")

    # 2) 撤下 CA2003（航班改由别的机场起飞），返回台账提交号
    code, wd = call("POST", f"{base}/api/flights/withdraw", {
        "report_date": day, "flight_no": "CA2003",
    })
    assert code == 201 and wd["withdrawn"] == ["CA2003"], wd
    withdraw_commit = wd["commit_id"]
    print(f"[3] 撤下 CA2003，台账提交号={withdraw_commit}")

    # 名单与试算都略过该班
    _, roster = call("GET", f"{base}/api/flights?report_date={day}")
    assert roster["flight_nos"] == ["CA2001", "CA2002"], roster
    _, trial_during = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
    })
    assert "CA2003" not in [f["flight_no"] for f in trial_during["flights"]]
    assert trial_during["missing_flights"] == [], trial_during
    print("[4] 撤下后查名单/试算均已略过 CA2003")

    # 撤下期间给该班报修订：整批退回（404）
    code, blocked = call("POST", f"{base}/api/revisions", {
        "report_date": day,
        "revisions": [
            {"flight_no": "CA2003", "revision": 2,
             "ingested_at": t("10:00"), "status": "准点"},
        ],
    })
    assert code == 404, blocked
    print("[5] 撤下期间提交修订被整批退回：404")

    # 重复撤下 -> 409；未登记航班撤下 -> 404
    code, _ = call("POST", f"{base}/api/flights/withdraw", {
        "report_date": day, "flight_no": "CA2003"})
    assert code == 409
    code, _ = call("POST", f"{base}/api/flights/withdraw", {
        "report_date": day, "flight_no": "CA9999"})
    assert code == 404
    print("[6] 重复撤下 409、撤下未登记航班 404")

    # 3) 原登记接口重新纳入：另起一轮报送
    code, readd = call("POST", f"{base}/api/flights", {
        "report_date": day, "flight_nos": ["CA2003"],
    })
    assert code == 201 and readd["reactivated"] == ["CA2003"], readd
    print(f"[7] 重新纳入 CA2003，提交号={readd['commit_id']}，reactivated 已标注")

    _, rounds = call("GET", f"{base}/api/flights/rounds?report_date={day}")
    r1 = next(r for r in rounds if r["flight_no"] == "CA2003" and r["round_no"] == 1)
    r2 = next(r for r in rounds if r["flight_no"] == "CA2003" and r["round_no"] == 2)
    assert r1["ended_commit_id"] == withdraw_commit and r2["ended_commit_id"] is None
    print(f"[8] 轮次历史：第1轮闭合于提交 {r1['ended_commit_id']}，第2轮在册")

    # 本轮尚无入仓状态 -> 复核计为缺报
    _, missing = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
    })
    assert missing["close_at"] is None and missing["missing_flights"] == ["CA2003"]
    print("[9] 重新纳入后本轮无入仓，复核计为缺报：missing_flights=['CA2003']")

    # 修订号仍按原规则判重：rev1 已存在 -> 409；rev2 才接受，且记入第 2 轮
    code, _ = call("POST", f"{base}/api/revisions", {
        "report_date": day,
        "revisions": [{"flight_no": "CA2003", "revision": 1,
                       "ingested_at": t("10:30"), "status": "准点"}],
    })
    assert code == 409
    _, rev2 = call("POST", f"{base}/api/revisions", {
        "report_date": day,
        "revisions": [{"flight_no": "CA2003", "revision": 2,
                       "ingested_at": t("10:30"), "status": "准点"}],
    })
    assert rev2["accepted"] == ["CA2003#rev2#r2"], rev2
    round2_commit = rev2["commit_id"]
    print(f"[10] 修订号跨轮判重（rev1 冲突 409），rev2 入账第2轮，提交号={round2_commit}")

    # 新一轮全员到齐
    _, full2 = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
    })
    assert full2["missing_flights"] == []
    f2003 = next(f for f in full2["flights"] if f["flight_no"] == "CA2003")
    # 第 2 轮时间线只有 rev2（首轮 rev1 不属于本轮）
    assert [tr["revision"] for tr in f2003["transitions"]] == [2], f2003
    print(f"[11] 新一轮试算全员到齐，CA2003 时间线仅含本轮 rev2")

    # 4) 按旧提交号重算：用当时的名单和每班当时那一轮已提交的修订
    _, old1 = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
        "ledger_commit_id": round1_commit,
    })
    assert old1["missing_flights"] == []
    old_flights = {f["flight_no"]: f for f in old1["flights"]}
    assert set(old_flights) == {"CA2001", "CA2002", "CA2003"}
    assert [tr["revision"] for tr in old_flights["CA2003"]["transitions"]] == [1]
    print(f"[12] 旧提交号 {round1_commit} 重算：三班在册，CA2003 只含首轮 rev1")

    code, old2 = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
        "ledger_commit_id": withdraw_commit,
    })
    # 撤下提交时刻：CA2003 已不在册，只剩两班，试算正常返回（201）
    assert code == 201, old2
    assert set(f["flight_no"] for f in old2["flights"]) == {"CA2001", "CA2002"}
    print(f"[13] 撤下提交号 {withdraw_commit} 重算：名单不含 CA2003，仅两班在册")

    _, old3 = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
        "ledger_commit_id": round2_commit,
    })
    f3 = next(f for f in old3["flights"] if f["flight_no"] == "CA2003")
    assert [tr["revision"] for tr in f3["transitions"]] == [2]
    print(f"[14] 第2轮提交号 {round2_commit} 重算：CA2003 只含本轮 rev2")

    print("全部断言通过。")
    return 0


if __name__ == "__main__":
    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
    raise SystemExit(main(base_url.rstrip("/")))
