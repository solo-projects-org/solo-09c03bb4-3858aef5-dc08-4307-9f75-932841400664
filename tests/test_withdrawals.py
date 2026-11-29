"""撤下 / 重新纳入 / 报送轮次 / 旧快照重算的 API 集成测试。"""
from __future__ import annotations

DAY = "2026-11-28"


def _register(client, flights=("CA1001", "CA1002", "CA1003")):
    return client.post(
        "/api/flights",
        json={"report_date": DAY, "flight_nos": list(flights)},
    )


def _add(client, flight, rev, at, status):
    return client.post(
        "/api/revisions",
        json={
            "report_date": DAY,
            "revisions": [
                {"flight_no": flight, "revision": rev,
                 "ingested_at": f"{DAY}T{at}:00Z", "status": status}
            ],
        },
    )


def _trial(client, review="12:00", start="08:00", commit=None):
    body = {
        "report_date": DAY,
        "trial_start": f"{DAY}T{start}:00Z",
        "review_at": f"{DAY}T{review}:00Z",
    }
    if commit is not None:
        body["ledger_commit_id"] = commit
    return client.post("/api/trials", json=body)


def test_withdraw_removes_flight_from_roster_and_trial(client) -> None:
    _register(client)
    _add(client, "CA1001", 1, "09:00", "准点")
    _add(client, "CA1002", 1, "09:30", "延误")
    _add(client, "CA1003", 1, "10:00", "取消")

    # 撤下 CA1003，返回台账提交号
    wd = client.post(
        "/api/flights/withdraw",
        json={"report_date": DAY, "flight_no": "CA1003"},
    )
    assert wd.status_code == 201, wd.text
    wd_body = wd.json()
    assert wd_body["withdrawn"] == ["CA1003"]
    assert isinstance(wd_body["commit_id"], int)

    # 当前名单略过该班
    roster = client.get("/api/flights", params={"report_date": DAY}).json()
    assert roster["flight_nos"] == ["CA1001", "CA1002"]

    # 试算不再把 CA1003 计为缺报，只用在册两班
    trial = _trial(client).json()
    assert trial["missing_flights"] == []
    assert {f["flight_no"] for f in trial["flights"]} == {"CA1001", "CA1002"}
    assert trial["close_at"] == f"{DAY}T09:30:00Z"


def test_withdraw_unknown_404_and_double_withdraw_409(client) -> None:
    _register(client, flights=("CA1001",))
    unknown = client.post(
        "/api/flights/withdraw",
        json={"report_date": DAY, "flight_no": "CA9999"},
    )
    assert unknown.status_code == 404

    first = client.post(
        "/api/flights/withdraw",
        json={"report_date": DAY, "flight_no": "CA1001"},
    )
    assert first.status_code == 201
    again = client.post(
        "/api/flights/withdraw",
        json={"report_date": DAY, "flight_no": "CA1001"},
    )
    assert again.status_code == 409


def test_revision_batch_rejected_when_any_flight_off_roster(client) -> None:
    _register(client, flights=("CA1001", "CA1002"))
    _add(client, "CA1001", 1, "09:00", "准点")
    client.post(
        "/api/flights/withdraw",
        json={"report_date": DAY, "flight_no": "CA1002"},
    )

    # 一批里含已撤下的 CA1002：整批退回（404），在册的 CA1001 也不得入账
    resp = client.post(
        "/api/revisions",
        json={
            "report_date": DAY,
            "revisions": [
                {"flight_no": "CA1001", "revision": 2,
                 "ingested_at": f"{DAY}T10:00:00Z", "status": "延误"},
                {"flight_no": "CA1002", "revision": 1,
                 "ingested_at": f"{DAY}T10:00:00Z", "status": "取消"},
            ],
        },
    )
    assert resp.status_code == 404, resp.text

    # 整批回滚：CA1001 的 rev2 不存在，rev1 仍是唯一修订
    trial = _trial(client).json()
    ca1001 = next(f for f in trial["flights"] if f["flight_no"] == "CA1001")
    assert [t["revision"] for t in ca1001["transitions"]] == [1]


def test_readd_starts_new_round_and_missing_counts_in_new_round(client) -> None:
    _register(client, flights=("CA1001", "CA1002"))
    _add(client, "CA1001", 1, "09:00", "准点")
    _add(client, "CA1002", 1, "09:30", "延误")

    # 撤下 CA1002 前先留一份台账快照号
    before = _trial(client).json()
    assert before["missing_flights"] == []
    snapshot_before_withdraw = before["ledger_commit_id"]

    wd = client.post(
        "/api/flights/withdraw",
        json={"report_date": DAY, "flight_no": "CA1002"},
    ).json()
    withdraw_commit = wd["commit_id"]

    # 撤下期间试算：只剩 CA1001
    during = _trial(client).json()
    assert {f["flight_no"] for f in during["flights"]} == {"CA1001"}

    # 重新纳入：原登记接口，另起一轮报送
    readd = client.post(
        "/api/flights",
        json={"report_date": DAY, "flight_nos": ["CA1002"]},
    ).json()
    assert readd["reactivated"] == ["CA1002"]
    assert readd["accepted"] == ["CA1002"]
    assert readd["ignored_duplicates"] == []

    rounds = client.get(
        "/api/flights/rounds", params={"report_date": DAY}
    ).json()
    r2 = next(
        r for r in rounds
        if r["flight_no"] == "CA1002" and r["round_no"] == 2
    )
    assert r2["ended_commit_id"] is None
    r1 = next(
        r for r in rounds
        if r["flight_no"] == "CA1002" and r["round_no"] == 1
    )
    assert r1["ended_commit_id"] == withdraw_commit

    # 本轮（第 2 轮）尚无任何入仓 → 复核计为缺报
    after = _trial(client).json()
    assert after["close_at"] is None
    assert after["missing_flights"] == ["CA1002"]

    # 旧提交号重算：撤下之前的台账里 CA1002 仍在册，结果与当时一致
    old = _trial(client, commit=snapshot_before_withdraw).json()
    assert old["ledger_commit_id"] == snapshot_before_withdraw
    assert old["missing_flights"] == []
    assert {f["flight_no"] for f in old["flights"]} == {"CA1001", "CA1002"}

    # 撤下提交号重算：CA1002 已不在册
    at_withdraw = _trial(client, commit=withdraw_commit).json()
    assert {f["flight_no"] for f in at_withdraw["flights"]} == {"CA1001"}


def test_revision_dedup_keeps_original_rule_across_rounds(client) -> None:
    _register(client, flights=("CA1001",))
    assert _add(client, "CA1001", 1, "09:00", "准点").status_code == 201

    client.post(
        "/api/flights/withdraw",
        json={"report_date": DAY, "flight_no": "CA1001"},
    )
    readd = client.post(
        "/api/flights",
        json={"report_date": DAY, "flight_nos": ["CA1001"]},
    ).json()
    assert readd["reactivated"] == ["CA1001"]

    # 新一轮里重复旧修订号 → 仍按原规则 409 判重（修订号跨轮次不重置）
    dup = _add(client, "CA1001", 1, "10:00", "延误")
    assert dup.status_code == 409
    # 新修订号可以正常入账，且记在第 2 轮
    ok = _add(client, "CA1001", 2, "10:00", "延误")
    assert ok.status_code == 201
    assert ok.json()["accepted"] == ["CA1001#rev2#r2"]


def test_snapshot_uses_then_roster_and_then_round_revisions(client) -> None:
    # 完整时间线：首轮报 rev1 -> 撤下（撤下期间的修订被退回）->
    # 重新纳入第 2 轮报 rev2 -> 用各历史提交号重算，核对名单与修订
    _register(client, flights=("CA1001",))
    r1 = _add(client, "CA1001", 1, "09:00", "准点").json()
    first_rev_commit = r1["commit_id"]

    wd = client.post(
        "/api/flights/withdraw",
        json={"report_date": DAY, "flight_no": "CA1001"},
    ).json()
    withdraw_commit = wd["commit_id"]

    # 撤下期间不能提交修订
    blocked = _add(client, "CA1001", 2, "09:30", "延误")
    assert blocked.status_code == 404

    client.post(
        "/api/flights",
        json={"report_date": DAY, "flight_nos": ["CA1001"]},
    )
    r2 = _add(client, "CA1001", 2, "10:30", "延误").json()
    second_rev_commit = r2["commit_id"]

    # 首轮提交号重算：只看到 rev1，状态准点
    old = _trial(client, commit=first_rev_commit).json()
    f = next(x for x in old["flights"] if x["flight_no"] == "CA1001")
    assert f["final_status"] == "ON_TIME"
    assert [t["revision"] for t in f["transitions"]] == [1]

    # 撤下提交号重算：航班不在册 → 无在册航班，400
    resp = _trial(client, commit=withdraw_commit)
    assert resp.status_code == 400

    # 第二轮修订提交号重算：只看第 2 轮已提交修订（rev2），
    # 首轮 rev1 不属于本轮，时间线里只有 rev2
    cur = _trial(client, commit=second_rev_commit).json()
    f2 = next(x for x in cur["flights"] if x["flight_no"] == "CA1001")
    assert f2["final_status"] == "DELAYED"
    assert [t["revision"] for t in f2["transitions"]] == [2]
    assert cur["close_at"] == f"{DAY}T10:30:00Z"


def test_legacy_db_migration_treats_existing_data_as_round_one(
    client, tmp_path, monkeypatch
) -> None:
    # 直接用旧版表结构（无 flight_rounds、revisions 无 round_no）造一个旧库
    import sqlite3

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE commits (id INTEGER PRIMARY KEY, committed_at TEXT NOT NULL);
        CREATE TABLE flights (
            id INTEGER PRIMARY KEY, flight_no TEXT NOT NULL,
            report_date TEXT NOT NULL, created_commit_id INTEGER,
            UNIQUE(flight_no, report_date));
        CREATE TABLE revisions (
            id INTEGER PRIMARY KEY, flight_no TEXT NOT NULL,
            report_date TEXT NOT NULL, revision INTEGER NOT NULL,
            ingested_at TEXT NOT NULL, status TEXT NOT NULL,
            commit_id INTEGER NOT NULL,
            UNIQUE(flight_no, report_date, revision));
        CREATE TABLE trials (
            id INTEGER PRIMARY KEY, report_date TEXT NOT NULL,
            trial_start TEXT NOT NULL, review_at TEXT NOT NULL,
            ledger_commit_id INTEGER NOT NULL, close_at TEXT,
            missing_flights TEXT NOT NULL, changed_at_close TEXT NOT NULL,
            detail_json TEXT NOT NULL, created_at TEXT NOT NULL);
        INSERT INTO commits(id, committed_at) VALUES
            (1, '2026-11-28T07:00:00+00:00'),
            (2, '2026-11-28T08:00:00+00:00');
        INSERT INTO flights(flight_no, report_date, created_commit_id)
            VALUES ('CA1001', '2026-11-28', 1);
        INSERT INTO revisions(flight_no, report_date, revision, ingested_at,
            status, commit_id)
            VALUES ('CA1001', '2026-11-28', 1, '2026-11-28T09:00:00+00:00',
                    'ON_TIME', 2);
        """
    )
    conn.commit()
    conn.close()

    # 用新代码打开旧库
    from app.database import Database

    db = Database(str(db_path))
    with db.connect() as c:
        rounds = db.list_rounds(c, "2026-11-28")
        assert len(rounds) == 1
        assert rounds[0]["round_no"] == 1
        assert rounds[0]["started_commit_id"] == 1
        assert rounds[0]["ended_commit_id"] is None
        rows = db.list_snapshot_revisions(c, "2026-11-28", 2)
        assert len(rows) == 1 and rows[0]["round_no"] == 1
        # 旧登记航班当前在册，可直接试算
        assert db.list_flights(c, "2026-11-28") == ["CA1001"]

    # 迁移后可正常走 API：重新纳入会得到第 2 轮
    monkeypatch.setenv("APP_DB_PATH", str(db_path))
    from fastapi.testclient import TestClient

    from app.main import app

    if hasattr(app.state, "db"):
        delattr(app.state, "db")
    with TestClient(app) as c2:
        wd = c2.post(
            "/api/flights/withdraw",
            json={"report_date": DAY, "flight_no": "CA1001"},
        )
        assert wd.status_code == 201
        readd = c2.post(
            "/api/flights",
            json={"report_date": DAY, "flight_nos": ["CA1001"]},
        ).json()
        assert readd["reactivated"] == ["CA1001"]
        rounds_now = c2.get(
            "/api/flights/rounds", params={"report_date": DAY}
        ).json()
        assert [r["round_no"] for r in rounds_now] == [1, 2]
