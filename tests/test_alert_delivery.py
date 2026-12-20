"""Exercise the same SQLite planning and acknowledgement steps as the hub worker."""

import json

import pytest

from smokemon import alerts, config, core, delivery, hub, hubapi, integrations, notify, outbound, schema, triage

NOW = 1_800_000_000


@pytest.fixture
def worker(seed, hub_db, monkeypatch):
    ro = core.connect_ro(str(hub_db))
    monkeypatch.setattr(hub, "_conn", seed.conn)
    monkeypatch.setattr(hub, "_ro_conn", ro)
    monkeypatch.setattr(config, "NOTIFY_URL", "")
    monkeypatch.setattr(config, "ALERT_NOTIFY_RESOLVED", True)
    monkeypatch.setattr(config, "ALERT_RENOTIFY_S", 1800)
    monkeypatch.setattr(config, "ALERT_MUTE", [])
    monkeypatch.setattr(config, "NOTIFY_MIN_SEVERITY", 2)
    monkeypatch.setattr(config, "ALERT_TRACK", True)
    sent = []

    def post(req):
        sent.append((req.full_url, json.loads(req.data)))
        return 200

    monkeypatch.setattr(outbound, "_post", post)
    try:
        yield sent
    finally:
        ro.close()


def add(conn, name):
    return integrations.change_target(conn, dict(action="save", name=name, kind="generic", url="https://example.org/" + name))


def route(conn, ids, name="North", **opts):
    return integrations.change_rule(conn, dict(action="save", name=name, targets=ids, **opts))


def close(conn, ts=NOW + 5, uid="loss", node="pi", transition="close"):
    schema.insert(conn, "incidents", [dict(ts=ts, uid=uid, transition=transition, signal="ping.loss",
                  opened_ts=NOW - 600, severity="info")], node=node)
    conn.commit()


def test_explicit_routes_only_and_duplicate_matches(seed, worker, monkeypatch):
    db = seed.conn
    seed.heartbeat("pi", NOW - 2, site="North")
    seed.incident("pi", "loss", opened_ts=NOW - 600, severity="info")
    a, b = add(db, "a"), add(db, "b")
    monkeypatch.setattr(config, "ALERT_TRACK", False)
    hub._alert_pass(NOW)
    assert not worker
    route(db, [a, b], site="North", min_severity=1)
    route(db, [a], "Overlap", node="pi", min_severity=1)
    hub._alert_pass(NOW)
    assert sorted(u[-1] for u, _ in worker) == ["a", "b"]
    hub._alert_pass(NOW + 1)
    assert len(worker) == 2
    close(db)
    hub._alert_pass(NOW + 6)
    assert len(worker) == 4 and all("RESOLVED" in p["body"] for _, p in worker[2:])
    assert not alerts.load_state(db, NOW + 6)
    assert not db.execute("SELECT * FROM alert_delivery").fetchall()


def test_failed_firing_and_recovery_retry_independently(seed, worker, monkeypatch):
    db = seed.conn
    seed.heartbeat("pi", NOW, site="North")
    seed.incident("pi", "loss", opened_ts=NOW - 600)
    route(db, [add(db, "ok"), add(db, "fail")])
    attempts = []

    def post(req):
        name = req.full_url.split("/")[-1]
        event = "RESOLVED" if b"RESOLVED" in req.data else "FIRING"
        attempts.append((name, event))
        return 503 if name == "fail" and attempts.count((name, event)) == 1 else 200

    monkeypatch.setattr(outbound, "_post", post)
    hub._alert_pass(NOW)
    assert hubapi.alerts_view(db, NOW)["alerts"][0]["status"] == "partial"
    hub._alert_pass(NOW + 20)
    assert len(attempts) == 2
    schema.init_hub(db)
    hub._alert_pass(NOW + 30)
    assert len(attempts) == 3 and attempts[-1] == ("fail", "FIRING")
    close(db, NOW + 31)
    hub._alert_pass(NOW + 32)
    assert len(attempts) == 5
    assert "loss" in alerts.load_state(db, NOW + 32)
    hub._alert_pass(NOW + 63)
    assert len(attempts) == 6 and attempts[-1] == ("fail", "RESOLVED")
    assert not alerts.load_state(db, NOW + 63)
    history = integrations.view(db)["history"]
    assert len(history) == 6 and [r["error"] for r in history if r["error"]] == ["HTTP 503"] * 2


def test_restart_pending_revalidated_and_no_unsolicited_recovery(seed, worker):
    db = seed.conn
    seed.heartbeat("pi", NOW)
    seed.incident("pi", "loss", opened_ts=NOW - 60)
    route(db, [add(db, "web")])
    with db:
        delivery.enqueue(db, delivery.plan(db, NOW), NOW)
    assert db.execute("SELECT pending FROM alert_delivery").fetchone()[0] == "firing"
    close(db)
    hub._alert_pass(NOW + 10)
    assert not worker and not alerts.load_state(db, NOW + 10)


def test_lost_contact_and_expiry_do_not_send_incident_recovery(seed, worker):
    db = seed.conn
    seed.heartbeat("pi", NOW, interval_s=30, site="west")
    seed.incident("pi", "loss", opened_ts=NOW - 600)
    route(db, [add(db, "web")], kind="ping.*")
    hub._alert_pass(NOW)
    hub._alert_pass(NOW + 100)
    assert len(worker) == 1 and "loss" in alerts.load_state(db, NOW + 100)
    close(db, NOW + 110, transition="expired")
    hub._alert_pass(NOW + 111)
    assert len(worker) == 1 and "loss" not in alerts.load_state(db, NOW + 111)


def test_mute_ack_maintenance_toggle_and_main_route(seed, worker, monkeypatch):
    db = seed.conn
    seed.heartbeat("pi", NOW)
    seed.incident("pi", "loss", opened_ts=NOW - 600)
    a = add(db, "web")
    r = route(db, [a])
    monkeypatch.setattr(config, "ALERT_MUTE", ["lo*"])
    hub._alert_pass(NOW)
    monkeypatch.setattr(config, "ALERT_MUTE", [])
    triage.record(db, dict(action="maintenance", node="pi", minutes=1), NOW)
    hub._alert_pass(NOW + 10)
    triage.record(db, dict(action="ack", uid="loss"), NOW + 11)
    hub._alert_pass(NOW + 65)
    triage.record(db, dict(action="unack", uid="loss"), NOW + 66)
    integrations.change_rule(db, dict(action="enabled", id=r, enabled=False))
    hub._alert_pass(NOW + 67)
    integrations.change_rule(db, dict(action="enabled", id=r, enabled=True))
    integrations.change_target(db, dict(action="enabled", id=a, enabled=False))
    hub._alert_pass(NOW + 68)
    assert not worker
    integrations.change_target(db, dict(action="enabled", id=a, enabled=True))
    monkeypatch.setattr(config, "NOTIFY_URL", "https://example.org/env")
    monkeypatch.setattr(config, "NOTIFY_MIN_SEVERITY", 4)
    legacy = []
    monkeypatch.setattr(notify, "send", lambda t, b: legacy.append(b) or True)
    hub._alert_pass(NOW + 69)
    assert len(worker) == 1 and not legacy
    monkeypatch.setattr(config, "NOTIFY_MIN_SEVERITY", 2)
    hub._alert_pass(NOW + 70)
    assert len(worker) == len(legacy) == 1
    close(db, ts=NOW + 71)
    hub._alert_pass(NOW + 72)
    assert len(worker) == len(legacy) == 2


def test_scheduled_recovery_waits_for_next_window(seed, worker):
    from datetime import datetime, timezone

    now = datetime(2026, 12, 21, 17, 58, tzinfo=timezone.utc).timestamp()
    seed.heartbeat("pi", now)
    seed.incident("pi", "loss", opened_ts=now - 60)
    route(seed.conn, [add(seed.conn, "ops")], kind="ping.*", start="08:00", end="18:00")
    hub._alert_pass(now)
    close(seed.conn, ts=now + 120)
    hub._alert_pass(now + 180)
    assert hubapi.alerts_view(seed.conn, now + 180)["alerts"][0]["status"] == "scheduled"
    assert len(worker) == 1
    hub._alert_pass(now + 15 * 3600)
    assert len(worker) == 2 and "RESOLVED" in worker[1][1]["body"]


def test_clustered_contact_alert_duration(seed, worker):
    for node in (f"pi-{i}" for i in range(25)):
        seed.heartbeat(node, NOW - 100, interval_s=30, site="North")
    route(seed.conn, [add(seed.conn, "ops")], kind="contact", duration_s=60, min_nodes=3)
    hub._alert_pass(NOW)
    assert not worker
    hub._alert_pass(NOW + 51)
    assert len(worker) == 1 and "25 related signals" in worker[0][1]["body"]


def test_upgrade_preserves_cooldown(seed, worker, monkeypatch):
    db = seed.conn
    seed.heartbeat("pi", NOW)
    seed.incident("pi", "loss", opened_ts=NOW - 600)
    alerts.persist(db, alerts.evaluate(db, NOW), [], {"loss"}, NOW)
    db.execute("DROP TABLE alert_delivery")
    schema.init_hub(db)
    monkeypatch.setattr(config, "NOTIFY_URL", "https://example.org/legacy")
    monkeypatch.setattr(notify, "send", lambda t, b: worker.append(b) or True)
    hub._alert_pass(NOW + 3)
    assert not worker
    close(db)
    hub._alert_pass(NOW + 6)
    assert len(worker) == 1 and "RESOLVED" in worker[0]


def test_failed_reminder_preserves_original_recovery_route(seed, worker, monkeypatch):
    db = seed.conn
    seed.heartbeat("pi", NOW)
    seed.incident("pi", "loss", opened_ts=NOW - 600)
    target = add(db, "web")
    original = route(db, [target])
    hub._alert_pass(NOW)
    integrations.change_rule(db, dict(action="enabled", id=original, enabled=False))
    reminder = route(db, [target], "Later")
    monkeypatch.setattr(config, "ALERT_RENOTIFY_S", 15)
    with monkeypatch.context() as m:
        m.setattr(outbound, "_post", lambda req: 503)
        hub._alert_pass(NOW + 20)
    integrations.change_rule(db, dict(action="enabled", id=original, enabled=True))
    integrations.change_rule(db, dict(action="delete", id=reminder))
    close(db, NOW + 21)
    hub._alert_pass(NOW + 22)
    assert len(worker) == 2 and "RESOLVED" in worker[1][1]["body"]
