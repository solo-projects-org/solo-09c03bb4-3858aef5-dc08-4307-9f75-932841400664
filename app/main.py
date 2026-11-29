"""FastAPI 入口：航班/修订录入、台账提交、关账试算。"""
from __future__ import annotations

import json
import os
from datetime import date
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from .database import Database, aware_iso, parse_iso
from .domain import RevisionRecord, compute_trial
from .schemas import (
    CommitOut,
    FlightIngestRequest,
    FlightRoundOut,
    FlightTrialOut,
    RevisionIngestRequest,
    SimpleAck,
    TransitionOut,
    TrialOut,
    TrialRequest,
    WithdrawAck,
    WithdrawRequest,
)

DEFAULT_DB_PATH = "/data/airport.db"

app = FastAPI(
    title="离港日报提前关账试算服务",
    version="1.0.0",
    description=(
        "录入应报航班与状态修订（按提交形成台账快照），"
        "并在给定试算起点与复核时刻下计算最早关账时刻。"
    ),
)


def get_db() -> Database:
    # 运行时读取，便于测试通过环境变量切换库文件
    if not hasattr(app.state, "db"):
        app.state.db = Database(os.environ.get("APP_DB_PATH", DEFAULT_DB_PATH))
    return app.state.db


@app.exception_handler(ValueError)
async def value_error_handler(_request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


# ---- 录入 -------------------------------------------------------------------


@app.post("/api/flights", response_model=SimpleAck, status_code=201)
def register_flights(
    payload: FlightIngestRequest, db: Database = Depends(get_db)
) -> SimpleAck:
    report_date = payload.report_date.isoformat()
    with db.connect() as conn:
        commit_id = db.create_commit(conn)
        inserted, reactivated, ignored = db.upsert_flights(
            conn, report_date, payload.flight_nos, commit_id
        )
    return SimpleAck(
        commit_id=commit_id,
        report_date=report_date,
        accepted=inserted + reactivated,
        ignored_duplicates=ignored,
        reactivated=reactivated,
    )


@app.post("/api/flights/withdraw", response_model=WithdrawAck, status_code=201)
def withdraw_flight(
    payload: WithdrawRequest, db: Database = Depends(get_db)
) -> WithdrawAck:
    """航班改由别的机场起飞：从本站日报应报名单撤下，返回台账提交号。

    撤下后查名单与试算均略过该班；原登记接口重新纳入时另起一轮报送。
    """
    report_date = payload.report_date.isoformat()
    with db.connect() as conn:
        active = db.get_active_round(conn, report_date, payload.flight_no)
        if active is None:
            # 未登记或已撤下：无可撤下的在册航班
            if not _ever_registered(conn, report_date, payload.flight_no):
                raise HTTPException(
                    status_code=404,
                    detail=f"航班 {payload.flight_no} 在 {report_date} 未登记为应报航班",
                )
            raise HTTPException(
                status_code=409,
                detail=f"航班 {payload.flight_no} 在 {report_date} 已撤下，无需重复撤下",
            )
        commit_id = db.create_commit(conn)
        db.withdraw_flight(conn, report_date, payload.flight_no, commit_id)
    return WithdrawAck(
        commit_id=commit_id, report_date=report_date, withdrawn=[payload.flight_no]
    )


def _ever_registered(
    conn, report_date: str, flight_no: str
) -> bool:
    row = conn.execute(
        "SELECT 1 FROM flights WHERE flight_no=? AND report_date=?",
        (flight_no, report_date),
    ).fetchone()
    return row is not None


@app.post("/api/revisions", response_model=SimpleAck, status_code=201)
def register_revisions(
    payload: RevisionIngestRequest, db: Database = Depends(get_db)
) -> SimpleAck:
    report_date = payload.report_date.isoformat()
    with db.connect() as conn:
        # 整批校验：提交时每班必须在册（只要有一班不在册，整批退回）；
        # 修订号按原规则判重（同一航班同一报表日全局唯一）。任一条失败整批回滚。
        active_rounds: dict[str, int] = {}
        for item in payload.revisions:
            active = db.get_active_round(conn, report_date, item.flight_no)
            if active is None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"航班 {item.flight_no} 在 {report_date} 当前不在应报名单"
                        "（未登记或已撤下），整批修订退回"
                    ),
                )
            active_rounds[item.flight_no] = active["round_no"]
            if db.revision_exists(conn, report_date, item.flight_no, item.revision):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"航班 {item.flight_no} 修订号 {item.revision} 已存在，"
                        "同一航班修订号必须唯一（跨轮次不重置）"
                    ),
                )

        commit_id = db.create_commit(conn)
        accepted: list[str] = []
        for item in payload.revisions:
            db.insert_revision(
                conn,
                report_date=report_date,
                flight_no=item.flight_no,
                revision=item.revision,
                ingested_at=item.ingested_at,
                status=item.status,
                commit_id=commit_id,
                round_no=active_rounds[item.flight_no],
            )
            accepted.append(
                f"{item.flight_no}#rev{item.revision}#r{active_rounds[item.flight_no]}"
            )
    return SimpleAck(
        commit_id=commit_id, report_date=report_date, accepted=accepted
    )


# ---- 查询台账 ---------------------------------------------------------------


@app.get("/api/flights")
def get_flights(
    report_date: date = Query(...), db: Database = Depends(get_db)
) -> dict[str, Any]:
    with db.connect() as conn:
        flights = db.list_flights(conn, report_date.isoformat())
    return {"report_date": report_date.isoformat(), "flight_nos": flights}


@app.get("/api/flights/rounds", response_model=list[FlightRoundOut])
def get_flight_rounds(
    report_date: date = Query(...), db: Database = Depends(get_db)
) -> list[FlightRoundOut]:
    """每班的报送轮次历史（入册/撤下对应的台账提交号）。"""
    with db.connect() as conn:
        rows = db.list_rounds(conn, report_date.isoformat())
    return [
        FlightRoundOut(
            flight_no=r["flight_no"],
            round_no=r["round_no"],
            started_commit_id=r["started_commit_id"],
            ended_commit_id=r["ended_commit_id"],
        )
        for r in rows
    ]


@app.get("/api/commits", response_model=list[CommitOut])
def get_commits(db: Database = Depends(get_db)) -> list[CommitOut]:
    with db.connect() as conn:
        rows = db.list_commits(conn)
    return [CommitOut(id=r["id"], committed_at=parse_iso(r["committed_at"])) for r in rows]


@app.get("/api/commits/{commit_id}", response_model=CommitOut)
def get_commit(commit_id: int, db: Database = Depends(get_db)) -> CommitOut:
    with db.connect() as conn:
        row = db.get_commit(conn, commit_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"提交 {commit_id} 不存在")
    return CommitOut(id=row["id"], committed_at=parse_iso(row["committed_at"]))


# ---- 试算 -------------------------------------------------------------------


def _serialize_flight(ft) -> dict[str, Any]:
    return {
        "flight_no": ft.flight_no,
        "missing": ft.missing,
        "final_status": ft.final_status,
        "stable_from": ft.stable_from.isoformat() if ft.stable_from else None,
        "transitions": [
            {
                "at": t.at.isoformat(),
                "revision": t.revision,
                "from_status": t.from_status,
                "to_status": t.to_status,
            }
            for t in ft.transitions
        ],
    }


@app.post("/api/trials", response_model=TrialOut, status_code=201)
def create_trial(
    payload: TrialRequest, db: Database = Depends(get_db)
) -> TrialOut:
    report_date = payload.report_date.isoformat()

    with db.connect() as conn:
        if payload.ledger_commit_id is not None:
            commit_row = db.get_commit(conn, payload.ledger_commit_id)
            if commit_row is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"台账提交 {payload.ledger_commit_id} 不存在",
                )
            ledger_commit_id = payload.ledger_commit_id
        else:
            latest = db.latest_commit_id(conn)
            if latest is None:
                raise HTTPException(status_code=409, detail="台账尚无任何提交")
            ledger_commit_id = latest

        # 用该提交时刻的应报名单（撤下/重纳轮次按提交边界还原）
        roster = db.roster_snapshot(conn, report_date, ledger_commit_id)
        if not roster:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"{report_date} 在台账提交 {ledger_commit_id} 时无在册应报航班，"
                    "无法试算"
                ),
            )
        expected = [r["flight_no"] for r in roster]
        rows = db.list_snapshot_revisions(conn, report_date, ledger_commit_id)

    records = [
        RevisionRecord(
            flight_no=r["flight_no"],
            revision=r["revision"],
            ingested_at=parse_iso(r["ingested_at"]),
            status=r["status"],
        )
        for r in rows
    ]

    result = compute_trial(
        expected_flights=expected,
        records=records,
        trial_start=payload.trial_start,
        review_at=payload.review_at,
    )

    flights_payload = [_serialize_flight(ft) for ft in result.flights]
    detail = {
        "report_date": report_date,
        "trial_start": payload.trial_start.isoformat(),
        "review_at": payload.review_at.isoformat(),
        "ledger_commit_id": ledger_commit_id,
        "close_at": result.close_at.isoformat() if result.close_at else None,
        "missing_flights": result.missing_flights,
        "changed_at_close": result.changed_at_close,
        "flights": flights_payload,
    }

    with db.connect() as conn:
        trial_id = db.save_trial(
            conn,
            {
                "report_date": report_date,
                "trial_start": aware_iso(payload.trial_start),
                "review_at": aware_iso(payload.review_at),
                "ledger_commit_id": ledger_commit_id,
                "close_at": aware_iso(result.close_at) if result.close_at else None,
                "missing_flights": json.dumps(result.missing_flights),
                "changed_at_close": json.dumps(result.changed_at_close),
                "detail_json": json.dumps(detail, ensure_ascii=False),
            },
        )
        saved = db.get_trial(conn, trial_id)

    return _trial_out(saved)


def _trial_out(row: dict[str, Any]) -> TrialOut:
    detail = json.loads(row["detail_json"])
    return TrialOut(
        id=row["id"],
        report_date=detail["report_date"],
        trial_start=parse_iso(detail["trial_start"]),
        review_at=parse_iso(detail["review_at"]),
        ledger_commit_id=detail["ledger_commit_id"],
        close_at=parse_iso(detail["close_at"]) if detail["close_at"] else None,
        missing_flights=detail["missing_flights"],
        changed_at_close=detail["changed_at_close"],
        flights=[
            FlightTrialOut(
                flight_no=f["flight_no"],
                missing=f["missing"],
                final_status=f["final_status"],
                stable_from=parse_iso(f["stable_from"]) if f["stable_from"] else None,
                transitions=[
                    TransitionOut(
                        at=parse_iso(t["at"]),
                        revision=t["revision"],
                        from_status=t["from_status"],
                        to_status=t["to_status"],
                    )
                    for t in f["transitions"]
                ],
            )
            for f in detail["flights"]
        ],
        created_at=parse_iso(row["created_at"]),
    )


@app.get("/api/trials", response_model=list[TrialOut])
def list_trials(db: Database = Depends(get_db)) -> list[TrialOut]:
    with db.connect() as conn:
        rows = db.list_trials(conn)
        full = [db.get_trial(conn, r["id"]) for r in rows]
    return [_trial_out(r) for r in full if r is not None]


@app.get("/api/trials/{trial_id}", response_model=TrialOut)
def get_trial(trial_id: int, db: Database = Depends(get_db)) -> TrialOut:
    with db.connect() as conn:
        row = db.get_trial(conn, trial_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"试算 {trial_id} 不存在")
    return _trial_out(row)
