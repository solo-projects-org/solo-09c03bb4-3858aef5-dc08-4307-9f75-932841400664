"""SQLite 持久层：航班台账、状态修订、提交（台账快照）、试算结果。"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS flights (
    id          INTEGER PRIMARY KEY,
    flight_no   TEXT NOT NULL,
    report_date TEXT NOT NULL,
    created_commit_id INTEGER,
    UNIQUE(flight_no, report_date)
);

CREATE TABLE IF NOT EXISTS commits (
    id         INTEGER PRIMARY KEY,
    committed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS revisions (
    id          INTEGER PRIMARY KEY,
    flight_no   TEXT NOT NULL,
    report_date TEXT NOT NULL,
    revision    INTEGER NOT NULL,
    ingested_at TEXT NOT NULL,
    status      TEXT NOT NULL,
    commit_id   INTEGER NOT NULL,
    UNIQUE(flight_no, report_date, revision),
    FOREIGN KEY(commit_id) REFERENCES commits(id)
);

CREATE INDEX IF NOT EXISTS idx_revisions_lookup
    ON revisions (report_date, flight_no, ingested_at, revision);

CREATE TABLE IF NOT EXISTS trials (
    id            INTEGER PRIMARY KEY,
    report_date   TEXT NOT NULL,
    trial_start   TEXT NOT NULL,
    review_at     TEXT NOT NULL,
    ledger_commit_id INTEGER NOT NULL,
    close_at      TEXT,
    missing_flights TEXT NOT NULL,
    changed_at_close TEXT NOT NULL,
    detail_json   TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    FOREIGN KEY(ledger_commit_id) REFERENCES commits(id)
);
"""


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def aware_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("时间必须带时区")
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        # 每次连接都确保表存在：即便库文件被外部重建也能自愈
        conn.executescript(SCHEMA)
        return conn

    def _init_schema(self) -> None:
        with self._connect():
            pass

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---- 提交（台账快照边界） ------------------------------------------------

    def create_commit(self, conn: sqlite3.Connection) -> int:
        cur = conn.execute(
            "INSERT INTO commits(committed_at) VALUES (?)", (utcnow_iso(),)
        )
        return int(cur.lastrowid)

    def latest_commit_id(self, conn: sqlite3.Connection) -> int | None:
        row = conn.execute("SELECT MAX(id) AS m FROM commits").fetchone()
        return row["m"]

    def get_commit(self, conn: sqlite3.Connection, commit_id: int) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT id, committed_at FROM commits WHERE id=?", (commit_id,)
        ).fetchone()
        return dict(row) if row else None

    # ---- 航班与修订写入 ------------------------------------------------------

    def insert_flights(
        self,
        conn: sqlite3.Connection,
        report_date: str,
        flight_nos: list[str],
        commit_id: int,
    ) -> list[str]:
        """幂等登记应报航班，返回本次新登记的航班号。"""
        inserted: list[str] = []
        for flight_no in flight_nos:
            try:
                conn.execute(
                    "INSERT INTO flights(flight_no, report_date, created_commit_id)"
                    " VALUES (?, ?, ?)",
                    (flight_no, report_date, commit_id),
                )
                inserted.append(flight_no)
            except sqlite3.IntegrityError:
                pass  # 已登记即幂等跳过
        return inserted

    def list_flights(self, conn: sqlite3.Connection, report_date: str) -> list[str]:
        rows = conn.execute(
            "SELECT flight_no FROM flights WHERE report_date=? ORDER BY flight_no",
            (report_date,),
        ).fetchall()
        return [r["flight_no"] for r in rows]

    def insert_revision(
        self,
        conn: sqlite3.Connection,
        report_date: str,
        flight_no: str,
        revision: int,
        ingested_at: datetime,
        status: str,
        commit_id: int,
    ) -> None:
        conn.execute(
            "INSERT INTO revisions(flight_no, report_date, revision, ingested_at,"
            " status, commit_id) VALUES (?, ?, ?, ?, ?, ?)",
            (
                flight_no,
                report_date,
                revision,
                aware_iso(ingested_at),
                status,
                commit_id,
            ),
        )

    def flight_exists(
        self, conn: sqlite3.Connection, report_date: str, flight_no: str
    ) -> bool:
        row = conn.execute(
            "SELECT 1 FROM flights WHERE flight_no=? AND report_date=?",
            (flight_no, report_date),
        ).fetchone()
        return row is not None

    def revision_exists(
        self,
        conn: sqlite3.Connection,
        report_date: str,
        flight_no: str,
        revision: int,
    ) -> bool:
        row = conn.execute(
            "SELECT 1 FROM revisions WHERE flight_no=? AND report_date=? AND revision=?",
            (flight_no, report_date, revision),
        ).fetchone()
        return row is not None

    def list_snapshot_revisions(
        self,
        conn: sqlite3.Connection,
        report_date: str,
        ledger_commit_id: int,
    ) -> list[dict[str, Any]]:
        """读取某次已提交台账内（commit_id <= ledger_commit_id）的全部修订。"""
        rows = conn.execute(
            "SELECT flight_no, revision, ingested_at, status, commit_id"
            " FROM revisions"
            " WHERE report_date=? AND commit_id<=?"
            " ORDER BY ingested_at, revision",
            (report_date, ledger_commit_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_commits(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT id, committed_at FROM commits ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- 试算结果 ------------------------------------------------------------

    def save_trial(self, conn: sqlite3.Connection, payload: dict[str, Any]) -> int:
        cur = conn.execute(
            "INSERT INTO trials(report_date, trial_start, review_at,"
            " ledger_commit_id, close_at, missing_flights, changed_at_close,"
            " detail_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                payload["report_date"],
                payload["trial_start"],
                payload["review_at"],
                payload["ledger_commit_id"],
                payload["close_at"],
                payload["missing_flights"],
                payload["changed_at_close"],
                payload["detail_json"],
                utcnow_iso(),
            ),
        )
        return int(cur.lastrowid)

    def get_trial(self, conn: sqlite3.Connection, trial_id: int) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT * FROM trials WHERE id=?", (trial_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_trials(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT id, report_date, trial_start, review_at, ledger_commit_id,"
            " close_at, missing_flights, changed_at_close, created_at"
            " FROM trials ORDER BY id"
        ).fetchall()
        return [dict(r) for r in rows]
