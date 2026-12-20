"""Verify the measurements and times available to notification renderers."""

from smokemon import alerts, config, delivery, schema

NOW = 1_800_000_000


def _track(seed, key):
    current = alerts.evaluate(seed.conn, NOW, include_health=True, min_severity=1)
    alerts.persist(seed.conn, current, [], {key}, NOW)
    return current[key]


def test_recovery_keeps_firing_threshold_final_peak_and_actual_interval(seed):
    seed.heartbeat("pi", NOW)
    base = dict(uid="loss", signal="ping.loss", entity="1.1.1.1", opened_ts=NOW - 180)
    schema.insert(seed.conn, "incidents", [
        dict(base, transition="open", ts=NOW - 180, severity="error", threshold=10, worst_value=20),
    ], node="pi")
    active = _track(seed, "loss")
    assert (active["threshold"], active["worst_value"], active["opened_ts"]) == (10, 20, NOW - 180)
    schema.insert(seed.conn, "incidents", [
        dict(base, transition="update", ts=NOW + 20, severity="error", worst_value=50),
        dict(base, transition="close", ts=NOW + 30, severity="info", threshold=5),
    ], node="pi")
    recovery = alerts.load_state(seed.conn, NOW + 7200)["loss"]
    assert recovery["confirmed_closed"]
    assert (recovery["threshold"], recovery["worst_value"]) == (10, 50)
    assert (recovery["since"], recovery["duration_s"]) == (NOW - 180, 210)


def test_recovery_uses_hub_time_for_buffered_reports_across_retries(seed, monkeypatch):
    monkeypatch.setattr(config, "NOTIFY_URL", "https://hooks.slack.com/services/example")
    monkeypatch.setattr(config, "NOTIFY_KIND", "slack")
    monkeypatch.setattr(config, "ALERT_NOTIFY_RESOLVED", True)
    monkeypatch.setattr(config, "ALERT_MUTE", [])
    monkeypatch.setattr(config, "ALERT_RENOTIFY_S", 1800)
    db = seed.conn
    seed.heartbeat("pi", NOW - 180, interval_s=30)

    def plan(now):
        with db:
            return delivery.enqueue(db, delivery.plan(db, now), now)

    [(target, [(event, group)])] = plan(NOW)
    assert event == "firing" and group[0]["duration_s"] == 90
    with db:
        delivery.finish(db, target, event, group, "Opening", "", NOW)
    # Backfilled readings from a disconnected node predate the actual reconnect.
    for offset in range(-90, 511, 30):
        seed.heartbeat("pi", NOW + offset, interval_s=30)
    [(_, [(event, group)])] = plan(NOW + 510)
    assert event == "resolved" and group[0]["duration_s"] == 600
    with db:
        delivery.finish(db, target, event, group, "Recovery", "HTTP 503", NOW + 510)
    schema.init_hub(db)
    [(_, [(event, group)])] = plan(NOW + 570)
    assert event == "resolved" and group[0]["duration_s"] == 600
    # Another outage before the retry succeeds starts its own clock.
    assert plan(NOW + 630) == []
    state = alerts.load_state(db, NOW + 630)["silent:pi"]
    assert state["recovered_ts"] is None and state["first_ts"] == NOW + 600


def test_missing_checks_recovery_needs_a_complete_report(seed):
    seed.heartbeat("pi", NOW, probe_faults="wifi")
    _track(seed, "coverage:pi")
    seed.heartbeat("pi", NOW + 10, signals=0)
    seed.heartbeat("pi", NOW + 20, signal_drops=2)
    seed.heartbeat("pi", NOW + 30, probe_faults="ping")
    assert alerts.load_state(seed.conn, NOW + 31)["coverage:pi"]["duration_s"] is None
    seed.heartbeat("pi", NOW + 40, signal_drops=2, signal_drops_interval=0)
    recovery = alerts.load_state(seed.conn, NOW + 41)["coverage:pi"]
    assert recovery["confirmed_closed"]
    assert (recovery["since"], recovery["duration_s"]) == (NOW, 41)
