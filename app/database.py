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

-- 应报名单的在册轮次：航班每次（重新）纳入开启一轮，撤下时闭合该轮。
-- ended_commit_id 为 NULL 表示当前在册；同一航班同一报表日的轮次号递增。
CREATE TABLE IF NOT EXISTS flight_rounds (
    id                INTEGER PRIMARY KEY,
    flight_no         TEXT NOT NULL,
    report_date       TEXT NOT NULL,
    round_no          INTEGER NOT NULL,
    started_commit_id INTEGER NOT NULL,
    ended_commit_id   INTEGER,
    UNIQUE(flight_no, report_date, round_no),
    FOREIGN KEY(started_commit_id) REFERENCES commits(id)
);

CREATE INDEX IF NOT EXISTS idx_rounds_roster
    ON flight_rounds (report_date, ended_commit_id, started_commit_id);

CREATE TABLE IF NOT EXISTS revisions (
    id          INTEGER PRIMARY KEY,
    flight_no   TEXT NOT NULL,
    report_date TEXT NOT NULL,
    revision    INTEGER NOT NULL,
    ingested_at TEXT NOT NULL,
    status      TEXT NOT NULL,
    commit_id   INTEGER NOT NULL,
    round_no    INTEGER,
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
        self._migrate_legacy(conn)
        return conn

    def _migrate_legacy(self, conn: sqlite3.Connection) -> None:
        """升级旧库：旧库没有轮次概念，既有登记与修订整体作为第 1 轮报送。"""
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(revisions)")}
        if "round_no" not in cols:
            conn.execute("ALTER TABLE revisions ADD COLUMN round_no INTEGER")

        already = conn.execute(
            "SELECT 1 FROM flight_rounds LIMIT 1"
        ).fetchone()
        if already:
            return

        legacy = conn.execute(
            "SELECT DISTINCT flight_no, report_date, created_commit_id FROM flights"
        ).fetchall()
        if not legacy:
            return

        # 极端情况下旧库有航班却无提交行：补一个迁移提交，保证外键可指向。
        if conn.execute("SELECT 1 FROM commits LIMIT 1").fetchone() is None:
            conn.execute(
                "INSERT INTO commits(committed_at) VALUES (?)", (utcnow_iso(),)
            )
        for row in legacy:
            commit_id = row["created_commit_id"] or conn.execute(
                "SELECT MIN(id) AS m FROM commits"
            ).fetchone()["m"]
            conn.execute(
                "INSERT INTO flight_rounds(flight_no, report_date, round_no,"
                " started_commit_id, ended_commit_id) VALUES (?, ?, 1, ?, NULL)",
                (row["flight_no"], row["report_date"], commit_id),
            )
        # 旧修订全部挂到当时（第 1 轮）报送。
        conn.execute(
            "UPDATE revisions SET round_no=1 WHERE round_no IS NULL"
        )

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

    def upsert_flights(
        self,
        conn: sqlite3.Connection,
        report_date: str,
        flight_nos: list[str],
        commit_id: int,
    ) -> tuple[list[str], list[str], list[str]]:
        """登记应报航班（幂等）。

        已撤下的航班由此重新纳入：另起一轮报送。
        返回 (新登记, 重新纳入, 已在册忽略) 三个航班号列表。
        """
        inserted: list[str] = []
        reactivated: list[str] = []
        ignored: list[str] = []
        for flight_no in flight_nos:
            conn.execute(
                "INSERT OR IGNORE INTO flights(flight_no, report_date, created_commit_id)"
                " VALUES (?, ?, ?)",
                (flight_no, report_date, commit_id),
            )
            active = self.get_active_round(conn, report_date, flight_no)
            if active is not None:
                ignored.append(flight_no)
                continue
            last_round = conn.execute(
                "SELECT MAX(round_no) AS m FROM flight_rounds"
                " WHERE flight_no=? AND report_date=?",
                (flight_no, report_date),
            ).fetchone()["m"]
            next_round = 1 if last_round is None else int(last_round) + 1
            conn.execute(
                "INSERT INTO flight_rounds(flight_no, report_date, round_no,"
                " started_commit_id, ended_commit_id) VALUES (?, ?, ?, ?, NULL)",
                (flight_no, report_date, next_round, commit_id),
            )
            if next_round == 1:
                inserted.append(flight_no)
            else:
                reactivated.append(flight_no)
        return inserted, reactivated, ignored

    def withdraw_flight(
        self,
        conn: sqlite3.Connection,
        report_date: str,
        flight_no: str,
        commit_id: int,
    ) -> bool:
        """把航班从当日报送应报名单撤下（闭合当前轮次）。返回是否实际撤下。"""
        active = self.get_active_round(conn, report_date, flight_no)
        if active is None:
            return False
        conn.execute(
            "UPDATE flight_rounds SET ended_commit_id=?"
            " WHERE id=?",
            (commit_id, active["id"]),
        )
        return True

    def get_active_round(
        self, conn: sqlite3.Connection, report_date: str, flight_no: str
    ) -> dict[str, Any] | None:
        row = conn.execute(
            "SELECT id, round_no, started_commit_id FROM flight_rounds"
            " WHERE flight_no=? AND report_date=? AND ended_commit_id IS NULL",
            (flight_no, report_date),
        ).fetchone()
        return dict(row) if row else None

    def list_flights(self, conn: sqlite3.Connection, report_date: str) -> list[str]:
        """当前在册（未撤下）的应报航班。"""
        rows = conn.execute(
            "SELECT flight_no FROM flight_rounds"
            " WHERE report_date=? AND ended_commit_id IS NULL"
            " ORDER BY flight_no",
            (report_date,),
        ).fetchall()
        return [r["flight_no"] for r in rows]

    def list_rounds(
        self, conn: sqlite3.Connection, report_date: str
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT flight_no, round_no, started_commit_id, ended_commit_id"
            " FROM flight_rounds WHERE report_date=?"
            " ORDER BY flight_no, round_no",
            (report_date,),
        ).fetchall()
        return [dict(r) for r in rows]

    def roster_snapshot(
        self,
        conn: sqlite3.Connection,
        report_date: str,
        ledger_commit_id: int,
    ) -> list[dict[str, Any]]:
        """还原某提交时刻的应报名单及其当时所处轮次。

        轮次在该提交已开启（started_commit_id <= 快照）且尚未撤下
        （未闭合，或撤下发生在该提交之后）即在册。
        """
        rows = conn.execute(
            "SELECT flight_no, round_no, started_commit_id, ended_commit_id"
            " FROM flight_rounds"
            " WHERE report_date=? AND started_commit_id<=?"
            "   AND (ended_commit_id IS NULL OR ended_commit_id>?)"
            " ORDER BY flight_no",
            (report_date, ledger_commit_id, ledger_commit_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def insert_revision(
        self,
        conn: sqlite3.Connection,
        report_date: str,
        flight_no: str,
        revision: int,
        ingested_at: datetime,
        status: str,
        commit_id: int,
        round_no: int,
    ) -> None:
        conn.execute(
            "INSERT INTO revisions(flight_no, report_date, revision, ingested_at,"
            " status, commit_id, round_no) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                flight_no,
                report_date,
                revision,
                aware_iso(ingested_at),
                status,
                commit_id,
                round_no,
            ),
        )

    def revision_exists(
        self,
        conn: sqlite3.Connection,
        report_date: str,
        flight_no: str,
        revision: int,
    ) -> bool:
        # 修订号判重按原规则：同一航班同一报表日全局唯一，不按轮次重置。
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
        """读取某次已提交台账内的有效修订。

        只取快照时刻已提交（revisions.commit_id <= 快照）、且提交时所属轮次
        在快照时刻仍在册的修订——即"当时的名单 + 每班当时那一轮已提交的修订"。
        撤下期间入仓的修订（所属轮次已闭合，或闭合早于快照）不在其中。
        """
        rows = conn.execute(
            "SELECT r.flight_no AS flight_no, r.revision AS revision,"
            " r.ingested_at AS ingested_at, r.status AS status,"
            " r.commit_id AS commit_id, r.round_no AS round_no"
            " FROM revisions r"
            " JOIN flight_rounds fr"
            "   ON fr.flight_no = r.flight_no"
            "  AND fr.report_date = r.report_date"
            "  AND fr.round_no = r.round_no"
            " WHERE r.report_date=? AND r.commit_id<=?"
            "   AND fr.started_commit_id<=?"
            "   AND (fr.ended_commit_id IS NULL OR fr.ended_commit_id>?)"
            " ORDER BY r.ingested_at, r.revision",
            (
                report_date,
                ledger_commit_id,
                ledger_commit_id,
                ledger_commit_id,
            ),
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
