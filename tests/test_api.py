"""API 集成测试：录入、提交快照、试算、回填隔离、校验错误。"""
from __future__ import annotations


def _register_flights(client, date_str="2026-11-28", flights=("CA1001", "CA1002")):
    return client.post(
        "/api/flights",
        json={"report_date": date_str, "flight_nos": list(flights)},
    )


def _add(client, flight, rev, at, status, date_str="2026-11-28"):
    return client.post(
        "/api/revisions",
        json={
            "report_date": date_str,
            "revisions": [
                {
                    "flight_no": flight,
                    "revision": rev,
                    "ingested_at": at,
                    "status": status,
                }
            ],
        },
    )


def test_end_to_end_trial_with_temporary_alignment(client) -> None:
    assert _register_flights(client).status_code == 201

    assert _add(client, "CA1001", 1, "2026-11-28T08:30:00Z", "准点").status_code == 201
    assert _add(client, "CA1001", 2, "2026-11-28T09:00:00Z", "延误").status_code == 201
    assert _add(client, "CA1001", 3, "2026-11-28T10:00:00Z", "准点").status_code == 201
    assert _add(client, "CA1002", 1, "2026-11-28T09:30:00Z", "取消").status_code == 201
    assert _add(client, "CA1002", 2, "2026-11-28T11:00:00Z", "延误").status_code == 201

    resp = client.post(
        "/api/trials",
        json={
            "report_date": "2026-11-28",
            "trial_start": "2026-11-28T08:00:00Z",
            "review_at": "2026-11-28T12:00:00Z",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["close_at"] == "2026-11-28T11:00:00Z"
    assert body["missing_flights"] == []
    assert body["changed_at_close"] == ["CA1002"]
    assert body["ledger_commit_id"] >= 1

    # 可通过 GET 取回同一结果
    got = client.get(f"/api/trials/{body['id']}").json()
    assert got["close_at"] == body["close_at"]


def test_missing_flight_response_has_null_close(client) -> None:
    _register_flights(client, flights=("CA1001", "CA1002"))
    _add(client, "CA1001", 1, "2026-11-28T09:00:00Z", "准点")

    resp = client.post(
        "/api/trials",
        json={
            "report_date": "2026-11-28",
            "trial_start": "2026-11-28T08:00:00Z",
            "review_at": "2026-11-28T12:00:00Z",
        },
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["close_at"] is None
    assert body["missing_flights"] == ["CA1002"]


def test_trial_uses_fixed_ledger_snapshot_while_backfill_continues(client) -> None:
    _register_flights(client, flights=("CA1001",))
    _add(client, "CA1001", 1, "2026-11-28T09:00:00Z", "准点")

    first = client.post(
        "/api/trials",
        json={
            "report_date": "2026-11-28",
            "trial_start": "2026-11-28T08:00:00Z",
            "review_at": "2026-11-28T12:00:00Z",
        },
    ).json()
    snapshot_commit = first["ledger_commit_id"]
    assert first["close_at"] == "2026-11-28T09:00:00Z"

    # 回填：新修订在复核窗口内改变状态
    _add(client, "CA1001", 2, "2026-11-28T10:30:00Z", "延误")

    # 显式用旧台账试算：结果必须与首次完全一致
    old = client.post(
        "/api/trials",
        json={
            "report_date": "2026-11-28",
            "trial_start": "2026-11-28T08:00:00Z",
            "review_at": "2026-11-28T12:00:00Z",
            "ledger_commit_id": snapshot_commit,
        },
    ).json()
    assert old["ledger_commit_id"] == snapshot_commit
    assert old["close_at"] == "2026-11-28T09:00:00Z"

    # 用最新台账试算：关账时刻被推迟到 10:30
    latest = client.post(
        "/api/trials",
        json={
            "report_date": "2026-11-28",
            "trial_start": "2026-11-28T08:00:00Z",
            "review_at": "2026-11-28T12:00:00Z",
        },
    ).json()
    assert latest["close_at"] == "2026-11-28T10:30:00Z"
    assert latest["ledger_commit_id"] > snapshot_commit


def test_same_ingestion_batch_and_revision_conflict(client) -> None:
    _register_flights(client, flights=("CA1003",))
    # 同刻两条一起提交，rev2 为最高修订
    resp = client.post(
        "/api/revisions",
        json={
            "report_date": "2026-11-28",
            "revisions": [
                {"flight_no": "CA1003", "revision": 1,
                 "ingested_at": "2026-11-28T09:00:00Z", "status": "准点"},
                {"flight_no": "CA1003", "revision": 2,
                 "ingested_at": "2026-11-28T09:00:00Z", "status": "延误"},
            ],
        },
    )
    assert resp.status_code == 201

    # 重复修订号 → 409
    dup = _add(client, "CA1003", 2, "2026-11-28T09:30:00Z", "取消")
    assert dup.status_code == 409

    # 未登记航班 → 404
    unknown = _add(client, "CA7777", 1, "2026-11-28T09:30:00Z", "取消")
    assert unknown.status_code == 404

    body = client.post(
        "/api/trials",
        json={
            "report_date": "2026-11-28",
            "trial_start": "2026-11-28T08:00:00Z",
            "review_at": "2026-11-28T12:00:00Z",
        },
    ).json()
    flight = body["flights"][0]
    assert [t["to_status"] for t in flight["transitions"]] == ["DELAYED"]


def test_validation_errors(client) -> None:
    # 无时区时间 → 422
    bad_tz = client.post(
        "/api/trials",
        json={
            "report_date": "2026-11-28",
            "trial_start": "2026-11-28T08:00:00",
            "review_at": "2026-11-28T12:00:00Z",
        },
    )
    assert bad_tz.status_code == 422

    # 起点晚于复核 → 422
    bad_order = client.post(
        "/api/trials",
        json={
            "report_date": "2026-11-28",
            "trial_start": "2026-11-28T13:00:00Z",
            "review_at": "2026-11-28T12:00:00Z",
        },
    )
    assert bad_order.status_code == 422

    # 非法状态 → 422
    _register_flights(client, flights=("CA1001",))
    bad_status = _add(client, "CA1001", 1, "2026-11-28T09:00:00Z", "备降")
    assert bad_status.status_code == 422

    # 未知台账快照 → 404
    bad_commit = client.post(
        "/api/trials",
        json={
            "report_date": "2026-11-28",
            "trial_start": "2026-11-28T08:00:00Z",
            "review_at": "2026-11-28T12:00:00Z",
            "ledger_commit_id": 9999,
        },
    )
    assert bad_commit.status_code == 404


def test_flight_registration_is_idempotent_and_commits_listed(client) -> None:
    r1 = _register_flights(client, flights=("CA1001", "CA1002"))
    assert r1.json()["accepted"] == ["CA1001", "CA1002"]
    r2 = _register_flights(client, flights=("CA1002", "CA1003"))
    assert r2.json()["accepted"] == ["CA1003"]
    assert r2.json()["ignored_duplicates"] == ["CA1002"]

    flights = client.get("/api/flights", params={"report_date": "2026-11-28"}).json()
    assert flights["flight_nos"] == ["CA1001", "CA1002", "CA1003"]

    commits = client.get("/api/commits").json()
    assert {c["id"] for c in commits} == {r1.json()["commit_id"], r2.json()["commit_id"]}
