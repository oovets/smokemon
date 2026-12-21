"""Cross-layer regression cases for the current view, evidence and delivery."""

import sqlite3

import pytest

from smokemon import alerts, analyze, config, core, hub, hubapi, notify, report, schema, storage, triage

NOW = 2_000_000.0


def transition(db, uid, op, ts, seq, *, node="pi", generation="legacy", **fields):
    db.execute(
        """INSERT INTO incidents (node,uid,src_id,generation,ts,opened_ts,transition,signal,
        entity,severity,worst_value,threshold) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            node,
            uid,
            seq,
            generation,
            ts,
            fields.get("opened", NOW - 300),
            op,
            "ping.loss",
            "example",
            "info" if op in ("close", "stale", "expired") else "error",
            fields.get("worst", 20),
            fields.get("threshold", 10),
        ),
    )
    db.commit()


def test_history_never_displaces_live_work_and_queries_are_bounded(seed):
    db = seed.conn
    seed.heartbeat("pi", NOW - 10)
    seed.incident("pi", "long", opened_ts=NOW - 7 * 3600, severity="crit")
    db.executemany(
        "INSERT INTO incidents(node,uid,ts,opened_ts,transition,signal,severity)"
        " VALUES ('pi',?,?,?,'close','host.mem','info')",
        ((str(i), NOW - i, NOW - i - 5) for i in range(10000)),
    )
    db.commit()
    # Even a clock ahead by 10 minutes on another node cannot trigger
    # a replay of every past incident in the fleet.
    seed.incident("ahead", "future", opened_ts=NOW + 600)
    schema.init_hub(db)
    db.execute("ANALYZE")
    steps = []
    db.set_progress_handler(lambda: steps.append(1), 100)
    try:
        assert {x["node"]: x["state"] for x in hubapi.fleet(db, NOW)}["pi"] == "critical"
        assert set(alerts.evaluate(db, NOW)) == {"long"}
        assert "long" in report.status_line(db, NOW - 3600, NOW, node="pi")
        first = hubapi.incidents_feed(db, now=NOW, limit=3)
        assert [i["uid"] for i in first["incidents"]] == ["long", "0", "1"]
        assert first["truncated"]
        page = hubapi.incidents_feed(db, scope="history", now=NOW, offset=2, limit=2)
        assert [i["uid"] for i in page["incidents"]] == ["2", "3"]
        assert len(steps) < 600, "live read scanned the closed incident history"
    finally:
        db.set_progress_handler(None, 0)


def test_late_updates_and_reopens_follow_source_order(seed):
    db = seed.conn
    seed.heartbeat("pi", NOW - 120)
    transition(db, "a", "close", NOW - 30, 3, threshold=1, worst=100)
    transition(db, "a", "open", NOW - 300, 1)
    transition(db, "a", "update", NOW - 80, 2, worst=90)
    result = hubapi.incident_detail(db, "a", NOW)
    assert (result["state"], result["threshold"], result["worst_value"]) == ("closed", 10, 100)
    assert not hubapi.incidents_feed(db, scope="active", now=NOW)["incidents"]
    before_close = hubapi.incidents_feed(db, scope="active", now=NOW - 50)["incidents"]
    assert before_close[0]["worst_value"] == 90
    transition(db, "a", "reopen", NOW - 50, 4, opened=NOW - 50)
    assert hubapi.fleet(db, NOW)[0]["open_incidents"] == 1
    assert hubapi.incident_detail(db, "a", NOW)["state"] == "ongoing"


def test_reinstalled_node_does_not_reactivate_old_incidents(seed):
    transition(seed.conn, "before", "open", NOW - 300, 1, generation="before")
    seed.conn.execute("INSERT INTO heartbeats(node,generation,ts,interval_s) VALUES('pi','after',?,300)", (NOW - 1,))
    seed.conn.commit()
    assert not alerts.evaluate(seed.conn, NOW)
    assert hubapi.incident_detail(seed.conn, "before", NOW)["unknown_reason"] == "different installation"
    assert hubapi.fleet(seed.conn, NOW)[0]["unknown_incidents"] == 1


def test_coverage_interval_recovers_without_erasing_lifetime_count(seed):
    seed.heartbeat("pi", NOW - 600, signal_drops=12, signal_drops_interval=12, signals=48, probe_faults="ping")
    assert hubapi.fleet(seed.conn, NOW - 590)[0]["coverage"] == "incomplete"
    seed.heartbeat("pi", NOW - 30, signal_drops=12, signal_drops_interval=0, signals=42)
    assert hubapi.fleet(seed.conn, NOW)[0]["state"] == "ok"


def test_silence_stale_and_expiry_are_never_confirmed_recoveries(seed):
    db = seed.conn
    seed.heartbeat("pi", NOW - 1)
    transition(db, "a", "open", NOW - 300, 1)
    alerts.persist(db, alerts.evaluate(db, NOW), [], {"a"}, NOW)
    assert not alerts.plan({}, {"unknown": {"notified_ts": NOW}}, NOW)[1]
    assert not alerts.plan({}, alerts.load_state(db, NOW + 901), NOW + 901)[1]
    assert alerts.evaluate(db, NOW + 901, include_health=True)["silent:pi"]["kind"] == "contact"
    transition(db, "a", "stale", NOW - 30, 2)
    assert hubapi.incidents_feed(db, scope="active", now=NOW)["incidents"][0]["unknown_reason"] == "probe silent"
    assert not alerts.plan({}, alerts.load_state(db, NOW), NOW)[1]
    transition(db, "a", "expired", NOW - 15, 3)
    assert not hubapi.incidents_feed(db, scope="active", now=NOW)["incidents"]
    assert hubapi.incidents_feed(db, scope="history", now=NOW)["incidents"][0]["unknown_reason"] == "rule expired"
    assert not alerts.plan({}, alerts.load_state(db, NOW), NOW)[1]


def test_retry_notification_and_recovery_only_after_explicit_close(seed, hub_db, monkeypatch):
    db = seed.conn
    seed.heartbeat("pi", NOW - 1)
    transition(db, "a", "open", NOW - 300, 1)
    ro = core.connect_ro(str(hub_db))
    monkeypatch.setattr(hub, "_conn", db)
    monkeypatch.setattr(hub, "_ro_conn", ro)
    monkeypatch.setattr(config, "NOTIFY_URL", "https://example.invalid")
    monkeypatch.setattr(config, "ALERT_NOTIFY_RESOLVED", True)
    messages = []

    def send(title, body):
        assert not db.in_transaction and not ro.in_transaction
        messages.append(body)
        return len(messages) in (2, 4)

    monkeypatch.setattr(notify, "send", send)
    try:
        for i in range(3):
            hub._alert_pass(NOW + i)
        assert len(messages) == 2 and "FIRING" in messages[0]
        transition(db, "a", "close", NOW + 4, 2)
        hub._alert_pass(NOW + 5)
        assert "a" in alerts.load_state(db, NOW + 5)
        hub._alert_pass(NOW + 6)
        assert not alerts.load_state(db, NOW + 6)
        assert len(messages) == 4 and "RESOLVED" in messages[2] and messages[2] == messages[3]
    finally:
        ro.close()


def test_site_grouping_escalation_and_evidence(seed, monkeypatch):
    for n, site in [("pi", "north"), ("pi2", "north"), ("pi3", "south")]:
        seed.heartbeat(n, NOW - 10, site=site)
        seed.incident(n, n, opened_ts=NOW - 60, severity="error", worst_value=100)
    seed.incident("pi", "loss-run", opened_ts=NOW - 55, severity="crit", signal="ping.loss_run", worst_value=100)
    db = seed.conn
    schema.insert(
        db,
        "incident_samples",
        [
            dict(ts=NOW - 60, phase="context", uid="pi", signal=signal, entity=e, value=v)
            for signal, e, v in [("ping.gateway_loss", "gw", 0), ("ping.loss", "other", 100)]
        ],
        node="pi",
    )
    db.commit()
    view = hubapi.overview(db, NOW)
    assert len(view["problems"]) == 2
    group = view["problems"][0]
    assert group["nodes"] == ["pi", "pi2"] and group["uid"] == "loss-run"
    assert len(group["members"]) == 3
    d = hubapi.incident_detail(db, "pi", NOW)
    assert len(d["context"]) == 2 and not d["samples"] and "uplink" in d["step"]
    monkeypatch.setattr(config, "PUBLIC_URL", "https://example.invalid")
    body = alerts.render(list(alerts.evaluate(db, NOW).values()), [])[1]
    assert body.count("FIRING") == 2 and "#incident=loss-run" in body
    seed.incident("pi3", "later", opened_ts=NOW + 150, severity="crit", signal="ping.loss_run")
    assert len(hubapi.overview(db, NOW + 155)["problems"]) == 2


def test_an_explicit_gateway_is_first_hop(monkeypatch):
    monkeypatch.setenv("SMOKEMON_GATEWAY", "192.0.2.1")
    assert config._resolve_targets(["gw", "example"]) == ["192.0.2.1", "example"]
    inc = dict(signal="ping.loss", entity="gw", state="ongoing", worst_value=100)
    assert (
        analyze.diagnosis(inc, [dict(signal="ping.gateway_loss", value=100, entity="gw")])[0] == "No gateway ping reply"
    )


def test_trends_keep_gaps_and_recurrence(seed):
    for n in ("pi", "elsewhere"):
        for t in (NOW - 3500, NOW - 10):
            seed.heartbeat(n, t, signal_drops_interval=0, ping_rtt_ms=30, ping_loss_pct=20)
        seed.incident(n, n, opened_ts=NOW - 80)
    data = hubapi.trends(seed.conn, "pi", 1, NOW)
    assert [r["bucket"] for r in data["points"]] == [0, 11]
    assert data["points"][0]["loss"] == 20
    assert data["recurring"][0]["count"] == 1


def test_operator_actions_preserve_measurements_and_retire_with_history(seed, monkeypatch):
    db = seed.conn
    seed.heartbeat("pi", NOW - 1)
    transition(db, "a", "open", NOW - 300, 1)
    monkeypatch.setattr(config, "NOTIFY_URL", "https://example.invalid")

    def paging():
        return alerts.to_page(list(alerts.evaluate(db, NOW).values()))

    assert paging()
    triage.record(db, dict(action="ack", uid="a", note="checking"), NOW)
    assert not paging()
    assert hubapi.incident_detail(db, "a", NOW)["notes"][0]["note"] == "checking"
    triage.record(db, dict(action="unack", uid="a"), NOW)
    assert paging()
    triage.record(db, dict(action="maintenance", minutes=20, node="pi"), NOW)
    assert not paging()
    assert triage.maintenance(db, NOW + 1300) == {}
    triage.record(db, dict(action="maintenance", minutes=0, node="pi"), NOW)
    assert paging()
    with pytest.raises(ValueError):
        triage.record(db, dict(action="cause", uid="a", note="   "))
    assert db.execute("SELECT COUNT(*) FROM incidents").fetchone() == (1,)
    transition(db, "a", "close", NOW, 2)
    storage.prune_hub(db, NOW + 2 * 86400, 1)
    assert not triage.notes(db, "a")


def test_incompatible_backup_is_never_overwritten(tmp_path):
    db = tmp_path / "a.db"
    previous = tmp_path / "a.db.old-v0"
    previous.write_bytes(b"keep")
    sqlite3.connect(db).close()
    core.connect(str(db)).close()
    assert previous.read_bytes() == b"keep"
    assert (tmp_path / "a.db.old-v0.1").exists()


def test_storage_check_keeps_legacy_store_in_place(tmp_path, monkeypatch, capsys):
    import json
    import sys

    from smokemon import cli

    path = tmp_path / "legacy.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE old_samples(ts REAL)")
    db.close()
    original = path.read_bytes()
    monkeypatch.setattr(sys, "argv", ["smoke", "storage", "--db", str(path), "--check", "--tables", "--json"])
    assert cli.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["quick_check"] == "ok"
    assert not result["incident_store"] and result["schema_version"] == 0
    assert path.read_bytes() == original and not list(tmp_path.glob("*.old-*"))


def test_storage_broken_table_surfaces_error_without_compaction(tmp_path, monkeypatch, capsys):
    import json
    import sys

    from smokemon import cli

    path = tmp_path / "broken.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE ingest_log(other TEXT)")
    db.close()
    original = path.read_bytes()
    monkeypatch.setattr(sys, "argv", ["smoke", "storage", "--db", str(path), "--json", "--check"])
    assert cli.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["read_error"] and result["status"] == "critical"
    assert path.read_bytes() == original
