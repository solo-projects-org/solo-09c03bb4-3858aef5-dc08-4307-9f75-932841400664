"""领域算法单测：关账口径、同刻入仓、最高修订号、缺报、起点钳制。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.domain import (
    RevisionRecord,
    compute_trial,
    normalize_status,
)

UTC = timezone.utc


def t(h: int, m: int = 0, day: int = 1) -> datetime:
    return datetime(2026, 11, day, h, m, tzinfo=UTC)


def rec(flight: str, rev: int, at: datetime, status: str) -> RevisionRecord:
    return RevisionRecord(flight, rev, at, normalize_status(status))


def test_temporarily_aligned_then_changed_pushes_close_later() -> None:
    # CA1001：08:30 已与复核结果（准点）一致，09:00 又变延误，10:00 恢复准点
    rows = [
        rec("CA1001", 1, t(8, 30), "准点"),
        rec("CA1001", 2, t(9), "延误"),
        rec("CA1001", 3, t(10), "准点"),
        # CA1002：09:30 取消 → 11:00 延误（复核结果）
        rec("CA1002", 1, t(9, 30), "取消"),
        rec("CA1002", 2, t(11), "延误"),
    ]
    result = compute_trial(["CA1001", "CA1002"], rows, t(8), t(12))

    assert result.missing_flights == []
    assert result.close_at == t(11)
    # 只有 CA1002 在 11:00 这个关账时刻发生状态变更
    assert result.changed_at_close == ["CA1002"]

    ca1001 = next(f for f in result.flights if f.flight_no == "CA1001")
    assert ca1001.final_status == "ON_TIME"
    assert ca1001.stable_from == t(10)
    assert [tr.to_status for tr in ca1001.transitions] == [
        "ON_TIME",
        "DELAYED",
        "ON_TIME",
    ]

    ca1002 = next(f for f in result.flights if f.flight_no == "CA1002")
    assert ca1002.stable_from == t(11)


def test_same_ingestion_time_is_adopted_together_highest_revision_wins() -> None:
    rows = [
        rec("CA1003", 1, t(9), "准点"),
        rec("CA1003", 2, t(9), "延误"),  # 同刻入仓：只认最高修订号
        rec("CA1003", 3, t(10), "准点"),
    ]
    result = compute_trial(["CA1003"], rows, t(8), t(12))
    flight = result.flights[0]
    # 09:00 直接生效为延误，不应出现 准点→延误 的多余跳变
    assert [tr.to_status for tr in flight.transitions] == ["DELAYED", "ON_TIME"]
    assert flight.stable_from == t(10)
    assert result.close_at == t(10)
    assert result.changed_at_close == ["CA1003"]


def test_highest_revision_not_latest_ingestion() -> None:
    # 修订号更大的 rev2 先入仓，rev1 后入仓：有效状态始终由 rev2 决定
    rows = [
        rec("CA1004", 2, t(9), "取消"),
        rec("CA1004", 1, t(10), "准点"),
    ]
    result = compute_trial(["CA1004"], rows, t(8), t(12))
    flight = result.flights[0]
    assert flight.final_status == "CANCELLED"
    assert flight.stable_from == t(9)
    assert len(flight.transitions) == 1
    assert result.close_at == t(9)


def test_missing_flight_yields_null_close() -> None:
    rows = [rec("CA1001", 1, t(9), "准点")]
    result = compute_trial(["CA1001", "CA9999"], rows, t(8), t(12))
    assert result.missing_flights == ["CA9999"]
    assert result.close_at is None
    assert result.changed_at_close == []
    missing = next(f for f in result.flights if f.flight_no == "CA9999")
    assert missing.missing is True and missing.final_status is None


def test_trial_start_clamps_close_forward() -> None:
    rows = [rec("CA1001", 1, t(8, 30), "准点")]
    result = compute_trial(["CA1001"], rows, t(9), t(12))
    assert result.close_at == t(9)


def test_records_after_review_are_invisible() -> None:
    rows = [
        rec("CA1001", 1, t(9), "准点"),
        rec("CA1001", 2, t(13), "延误"),  # 晚于复核，不可见
    ]
    result = compute_trial(["CA1001"], rows, t(8), t(12))
    assert result.flights[0].final_status == "ON_TIME"
    assert result.close_at == t(9)


def test_stable_from_first_ingestion_when_always_aligned() -> None:
    rows = [rec("CA1001", 1, t(10), "准点")]
    result = compute_trial(["CA1001"], rows, t(8), t(12))
    # 首次入仓之前无数据，不能在 10:00 之前关账
    assert result.flights[0].stable_from == t(10)
    assert result.close_at == t(10)


def test_rejects_naive_datetimes_and_bad_window() -> None:
    with pytest.raises(ValueError):
        compute_trial(
            ["CA1001"], [],
            datetime(2026, 11, 1, 8), t(12),
        )
    with pytest.raises(ValueError):
        compute_trial(["CA1001"], [], t(12), t(8))


def test_normalize_status_aliases() -> None:
    assert normalize_status("准点") == "ON_TIME"
    assert normalize_status(" DELAYED ") == "DELAYED"
    with pytest.raises(ValueError):
        normalize_status("备降")


def test_window_across_midnight_uses_full_timestamps() -> None:
    rows = [
        rec("CA1001", 1, datetime(2026, 11, 1, 23, 30, tzinfo=UTC), "延误"),
        rec("CA1001", 2, datetime(2026, 11, 2, 0, 30, tzinfo=UTC), "准点"),
    ]
    start = datetime(2026, 11, 1, 20, tzinfo=UTC)
    review = datetime(2026, 11, 2, 2, tzinfo=UTC)
    result = compute_trial(["CA1001"], rows, start, review)
    assert result.close_at == datetime(2026, 11, 2, 0, 30, tzinfo=UTC)
    assert (result.close_at - start) == timedelta(hours=4, minutes=30)
