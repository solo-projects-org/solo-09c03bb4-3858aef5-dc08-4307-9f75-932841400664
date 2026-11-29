"""关账试算的纯领域逻辑（不依赖 FastAPI / SQLite，便于单测）。

业务口径
--------
1. 每条状态修订带修订号、入仓 UTC 时刻、状态（准点/延误/取消）。
2. 某一时刻只认当时已入仓（ingested_at <= 该时刻）的最高修订号记录；
   同一时刻入仓的多条记录作为一个批次一起纳入，批次内取最高修订号。
3. 复核时刻 review_at 的有效状态即复核结果；复核时仍无任何入仓记录的航班为缺报。
4. 从关账时刻到复核时刻，每班的有效状态必须始终与复核结果一致；
   关账时刻本身也要有有效状态（此前无数据视为尚未对齐）。
5. 取满足条件的最早时刻为关账时刻；并列出恰好在关账时刻发生状态变更的航班。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Status = Literal["ON_TIME", "DELAYED", "CANCELLED"]

STATUS_VALUES: tuple[str, ...] = ("ON_TIME", "DELAYED", "CANCELLED")
STATUS_ALIASES: dict[str, str] = {
    "准点": "ON_TIME",
    "延误": "DELAYED",
    "取消": "CANCELLED",
}
STATUS_LABELS: dict[str, str] = {
    "ON_TIME": "准点",
    "DELAYED": "延误",
    "CANCELLED": "取消",
}


def normalize_status(value: str) -> Status:
    """接受英文枚举或中文状态名，统一成英文枚举。"""
    v = value.strip()
    if v in STATUS_ALIASES:
        return STATUS_ALIASES[v]  # type: ignore[return-value]
    if v in STATUS_VALUES:
        return v  # type: ignore[return-value]
    allowed = "ON_TIME/DELAYED/CANCELLED 或 准点/延误/取消"
    raise ValueError(f"非法状态 {value!r}，应为 {allowed}")


@dataclass(frozen=True)
class RevisionRecord:
    flight_no: str
    revision: int
    ingested_at: datetime
    status: Status


@dataclass(frozen=True)
class Transition:
    """某航班在某个入仓时刻发生的一次有效状态变化。"""

    at: datetime
    revision: int
    from_status: Status | None
    to_status: Status


@dataclass
class FlightTrial:
    flight_no: str
    missing: bool
    final_status: Status | None
    stable_from: datetime | None
    transitions: list[Transition]


@dataclass
class TrialResult:
    trial_start: datetime
    review_at: datetime
    close_at: datetime | None
    missing_flights: list[str]
    changed_at_close: list[str]
    flights: list[FlightTrial]


def _group_timeline(rows: list[RevisionRecord]) -> list[tuple[datetime, RevisionRecord]]:
    """折叠有效状态时间线。

    规则：在任一时刻只认当时已入仓的最高修订号；同一时刻入仓的记录作为一个
    批次一起纳入，批次内同样取最高修订号。修订号高的记录即便先入仓也一直有效，
    后到的低修订号记录不会把它覆盖。
    """
    ingested_times = sorted({r.ingested_at for r in rows})
    groups: list[tuple[datetime, RevisionRecord]] = []
    for ts in ingested_times:
        # 截至该时刻已入仓的全部记录里取最高修订号
        candidates = [r for r in rows if r.ingested_at <= ts]
        winner = max(candidates, key=lambda r: r.revision)
        if not groups or groups[-1][1].revision != winner.revision:
            groups.append((ts, winner))
    return groups


def compute_trial(
    expected_flights: list[str],
    records: list[RevisionRecord],
    trial_start: datetime,
    review_at: datetime,
) -> TrialResult:
    """计算最早关账时刻。

    参数中的时间必须是带时区的 datetime；入仓晚于 review_at 的记录对本次试算不可见。
    """
    if trial_start.tzinfo is None or review_at.tzinfo is None:
        raise ValueError("trial_start 与 review_at 必须带时区")
    if trial_start > review_at:
        raise ValueError("试算起点不能晚于复核时刻")

    visible = [r for r in records if r.ingested_at <= review_at]
    by_flight: dict[str, list[RevisionRecord]] = defaultdict(list)
    for rec in visible:
        by_flight[rec.flight_no].append(rec)

    flight_trials: list[FlightTrial] = []
    stable_candidates: list[datetime] = []

    for flight_no in expected_flights:
        rows = by_flight.get(flight_no, [])
        if not rows:
            # 复核时仍缺报：无法给出关账时刻
            flight_trials.append(
                FlightTrial(flight_no, True, None, None, [])
            )
            continue

        groups = _group_timeline(rows)
        final_status = groups[-1][1].status

        transitions: list[Transition] = []
        previous: Status | None = None
        for ts, rec in groups:
            if rec.status != previous:
                transitions.append(
                    Transition(ts, rec.revision, previous, rec.status)
                )
            previous = rec.status

        # 最后一个与复核结果不一致的批次；其下一批次时刻起恢复对齐。
        mismatch_indexes = [
            i for i, (_, rec) in enumerate(groups) if rec.status != final_status
        ]
        if mismatch_indexes:
            stable_from = groups[mismatch_indexes[-1] + 1][0]
        else:
            # 全程与复核结果一致，但首次入仓之前属于无数据（未对齐）。
            stable_from = groups[0][0]

        flight_trials.append(
            FlightTrial(flight_no, False, final_status, stable_from, transitions)
        )
        stable_candidates.append(stable_from)

    missing_flights = sorted(ft.flight_no for ft in flight_trials if ft.missing)

    if missing_flights:
        close_at = None
        changed_at_close: list[str] = []
    else:
        close_at = max([trial_start, *stable_candidates])
        changed_at_close = sorted(
            ft.flight_no
            for ft in flight_trials
            if any(t.at == close_at for t in ft.transitions)
        )

    return TrialResult(
        trial_start=trial_start,
        review_at=review_at,
        close_at=close_at,
        missing_flights=missing_flights,
        changed_at_close=changed_at_close,
        flights=flight_trials,
    )
