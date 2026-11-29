"""请求/响应模型。时间一律要求带时区（前端请传 UTC ISO-8601）。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from .domain import normalize_status

StatusLiteral = Literal["ON_TIME", "DELAYED", "CANCELLED", "准点", "延误", "取消"]


class FlightIngestRequest(BaseModel):
    report_date: date = Field(..., description="报表日期（应报日）")
    flight_nos: list[str] = Field(..., min_length=1)

    @field_validator("flight_nos")
    @classmethod
    def _strip_and_dedupe(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values if v.strip()]
        if not cleaned:
            raise ValueError("flight_nos 不能为空")
        # 去重但保序
        return list(dict.fromkeys(cleaned))


class RevisionItem(BaseModel):
    flight_no: str = Field(..., min_length=1)
    revision: int = Field(..., ge=1, description="修订号，越大越新")
    ingested_at: AwareDatetime = Field(..., description="入仓 UTC 时刻，带时区")
    status: StatusLiteral

    @field_validator("status")
    @classmethod
    def _normalize_status(cls, v: str) -> str:
        return normalize_status(v)

    @field_validator("flight_no")
    @classmethod
    def _strip_flight(cls, v: str) -> str:
        return v.strip()


class RevisionIngestRequest(BaseModel):
    report_date: date
    revisions: list[RevisionItem] = Field(..., min_length=1)


class WithdrawRequest(BaseModel):
    report_date: date = Field(..., description="日报日期（应报日）")
    flight_no: str = Field(..., min_length=1, description="要从应报名单撤下的航班号")

    @field_validator("flight_no")
    @classmethod
    def _strip_flight(cls, v: str) -> str:
        return v.strip()


class TrialRequest(BaseModel):
    report_date: date
    trial_start: AwareDatetime = Field(..., description="试算起点，带时区")
    review_at: AwareDatetime = Field(..., description="复核时刻，带时区")
    ledger_commit_id: int | None = Field(
        None, description="所用台账快照（提交号）；缺省取最新已提交台账"
    )

    @model_validator(mode="after")
    def _check_order(self) -> "TrialRequest":
        if self.trial_start > self.review_at:
            raise ValueError("trial_start 不能晚于 review_at")
        return self


class TransitionOut(BaseModel):
    at: datetime
    revision: int
    from_status: Literal["ON_TIME", "DELAYED", "CANCELLED"] | None
    to_status: Literal["ON_TIME", "DELAYED", "CANCELLED"]


class FlightTrialOut(BaseModel):
    flight_no: str
    missing: bool
    final_status: Literal["ON_TIME", "DELAYED", "CANCELLED"] | None
    stable_from: datetime | None
    transitions: list[TransitionOut]


class TrialOut(BaseModel):
    id: int
    report_date: str
    trial_start: datetime
    review_at: datetime
    ledger_commit_id: int
    close_at: datetime | None
    missing_flights: list[str]
    changed_at_close: list[str]
    flights: list[FlightTrialOut]
    created_at: datetime


class CommitOut(BaseModel):
    id: int
    committed_at: datetime


class SimpleAck(BaseModel):
    commit_id: int
    report_date: str
    accepted: list[str] = []
    ignored_duplicates: list[str] = []
    reactivated: list[str] = Field(
        default=[], description="本次重新纳入（另起一轮报送）的航班"
    )


class WithdrawAck(BaseModel):
    commit_id: int = Field(..., description="本次撤下生成的台账提交号")
    report_date: str
    withdrawn: list[str] = Field(..., description="实际撤下的航班号")


class FlightRoundOut(BaseModel):
    flight_no: str
    round_no: int
    started_commit_id: int
    ended_commit_id: int | None = Field(
        None, description="撤下时的台账提交号；null 表示当前在册"
    )
