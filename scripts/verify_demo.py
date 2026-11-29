#!/usr/bin/env python
"""对运行中的服务跑演示断言（仅用标准库）。

用法：python -I scripts/verify_demo.py [base_url]
通常先执行 scripts/demo.sh 完成数据录入，再运行本脚本复核结果。
"""
from __future__ import annotations

import json
import sys
import urllib.request
from datetime import datetime


def call(method: str, url: str, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def parse(ts: str | None) -> datetime | None:
    return datetime.fromisoformat(ts) if ts else None


def main(base: str) -> int:
    day = "2026-11-28"
    t = lambda hhmm: f"{day}T{hhmm}:00Z"  # noqa: E731

    call("POST", f"{base}/api/flights",
         {"report_date": day, "flight_nos": ["CA1001", "CA1002", "CA1003"]})
    call("POST", f"{base}/api/revisions", {
        "report_date": day,
        "revisions": [
            {"flight_no": "CA1001", "revision": 1, "ingested_at": t("08:30"), "status": "准点"},
            {"flight_no": "CA1001", "revision": 2, "ingested_at": t("09:00"), "status": "延误"},
            {"flight_no": "CA1001", "revision": 3, "ingested_at": t("10:00"), "status": "准点"},
        ],
    })
    call("POST", f"{base}/api/revisions", {
        "report_date": day,
        "revisions": [
            {"flight_no": "CA1002", "revision": 1, "ingested_at": t("09:30"), "status": "取消"},
            {"flight_no": "CA1002", "revision": 2, "ingested_at": t("11:00"), "status": "延误"},
        ],
    })

    # 1) 缺报：CA1003 未报，close_at 必须为 None
    trial_missing = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
    })
    assert trial_missing["close_at"] is None, trial_missing
    assert trial_missing["missing_flights"] == ["CA1003"], trial_missing
    snapshot = trial_missing["ledger_commit_id"]
    print(f"[OK] 缺报试算 close_at=None, missing={trial_missing['missing_flights']}")

    # 2) 回填后全部到齐：关账时刻 = 各班稳定时刻最大值
    call("POST", f"{base}/api/revisions", {
        "report_date": day,
        "revisions": [
            {"flight_no": "CA1003", "revision": 1, "ingested_at": t("10:30"), "status": "延误"},
            {"flight_no": "CA1003", "revision": 2, "ingested_at": t("11:30"), "status": "准点"},
        ],
    })
    full = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
    })
    # CA1001 暂时对齐后又变动 -> 10:00 起才稳定；CA1002 11:00；CA1003 11:30
    assert parse(full["close_at"]) == parse(t("11:30")), full["close_at"]
    assert full["missing_flights"] == []
    assert full["changed_at_close"] == ["CA1003"], full["changed_at_close"]
    f1001 = next(f for f in full["flights"] if f["flight_no"] == "CA1001")
    assert [tr["to_status"] for tr in f1001["transitions"]] == [
        "ON_TIME", "DELAYED", "ON_TIME"
    ], f1001
    print(f"[OK] 全员试算 close_at={full['close_at']}, 关账时刻变更={full['changed_at_close']}")

    # 3) 旧台账快照复算：回填不影响已提交台账
    old = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
        "ledger_commit_id": snapshot,
    })
    assert old["ledger_commit_id"] == snapshot
    assert old["close_at"] is None and old["missing_flights"] == ["CA1003"], old
    print(f"[OK] 快照 {snapshot} 复算与原结果一致（回填隔离）")

    # 4) 同刻入仓按最高修订号生效
    call("POST", f"{base}/api/revisions", {
        "report_date": day,
        "revisions": [
            {"flight_no": "CA1002", "revision": 3, "ingested_at": t("11:00"), "status": "取消"},
        ],
    })
    batch = call("POST", f"{base}/api/trials", {
        "report_date": day, "trial_start": t("08:00"), "review_at": t("12:00"),
    })
    f1002 = next(f for f in batch["flights"] if f["flight_no"] == "CA1002")
    assert f1002["final_status"] == "CANCELLED", f1002
    # rev1(09:30 取消) 即与最终结果一致；11:00 同批 rev2 延误被 rev3 取消压过，
    # 不产生新的有效跳变，稳定时刻仍是 09:30
    assert parse(f1002["stable_from"]) == parse(t("09:30")), f1002
    assert [tr["to_status"] for tr in f1002["transitions"]] == ["CANCELLED"], f1002
    print("[OK] 同一时刻入仓按最高修订号（rev3 取消）生效，低修订号不产生跳变")

    print("全部断言通过。")
    return 0


if __name__ == "__main__":
    base_url = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000"
    raise SystemExit(main(base_url.rstrip("/")))
