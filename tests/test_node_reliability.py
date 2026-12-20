"""Integration boundaries between detector, SQLite, probes and the incident reader."""

import sqlite3
import subprocess

import pytest

from smokemon import baseline, config, detect, events, incidents, query, signals
from smokemon.probes import ping


@pytest.fixture
def db(node_db, monkeypatch):
    signals.reset()
    detect.reset()
    detect.reload_rules("")
    baseline.reset()
    monkeypatch.setattr(events, "_active", set())
    incidents.ensure_table(node_db)
    baseline.load(node_db)
    yield node_db
    signals.reset()
    detect.reset()
    detect.reload_rules("")
    baseline.reset()


def feed(db, t, value, signal="ping.loss", entity="gw"):
    return incidents.apply(db, detect.evaluate(signal, entity, value, t, t))


def history(db):
    return db.execute("SELECT transition, severity, worst_value FROM incidents ORDER BY id").fetchall()


def test_locked_db_retries_open_and_close_with_original_timestamps(db, tmp_db):
    db.execute("PRAGMA busy_timeout=1")
    feed(db, 100, 50)
    feed(db, 110, 50)
    blocker = sqlite3.connect(tmp_db)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        assert feed(db, 120, 50) == 0
        assert history(db) == []
        assert "incidents" in signals.probe_errors()
        blocker.rollback()
        feed(db, 130, 50)
        assert history(db) == [("open", "error", 50)]
        assert "incidents" not in signals.probe_errors()

        feed(db, 140, 0)
        blocker.execute("BEGIN IMMEDIATE")
        assert feed(db, 200, 0) == 0
        blocker.rollback()
        # The probe never reported again. The periodic sweep must still replay close.
        assert incidents.apply(db, detect.sweep(240, 240)) == 1
        assert not detect.sweep(300, 300)
    finally:
        blocker.close()
    assert db.execute("SELECT transition,ts FROM incidents ORDER BY id").fetchall() == [
        ("open", 120), ("close", 200)]
    assert db.execute("SELECT event,ts FROM ext_events ORDER BY id").fetchall() == [
        ("incident-open", 120), ("incident-close", 200)]
    assert incidents.open_count(db) == 0


def test_failed_batch_does_not_commit_a_subset(db, monkeypatch):
    actions = []
    for target in ("a", "b"):
        feed(db, 100, 100, entity=target)
        actions += detect.evaluate("ping.loss", target, 100, 120, 120)
    original = events.record

    def fail_second(*args, **kwargs):
        original(*args, **kwargs)
        if incidents.open_count(db) == 2:
            raise sqlite3.OperationalError("simulated failure after event insert")

    monkeypatch.setattr(events, "record", fail_second)
    assert incidents.apply(db, actions) == 0
    for table in ("incidents", "incident_state", "ext_events", "incident_samples"):
        assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    monkeypatch.setattr(events, "record", original)
    assert incidents.apply(db, detect.sweep(180, 180)) == 2
    assert incidents.open_count(db) == 2


def test_peak_at_onset_and_new_live_peak_survive_restart(db):
    for t, v in [(100, 60), (110, 50), (120, 40), (130, 95)]:
        feed(db, t, v)
    assert history(db) == [("open", "error", 60), ("update", "error", 95)]
    detect.reset()
    assert incidents.load_open(db, 135, 135) == 1
    feed(db, 140, 0)
    feed(db, 200, 0)
    assert history(db)[-1] == ("close", "info", 95)
    incident = query.load_incidents(db, 0, 300)[0]
    assert incident["threshold"] == 10 and incident["worst_value"] == 95


@pytest.mark.parametrize("rising", [False, True])
def test_long_outage_has_bounded_sql_writes(db, rising):
    commits = []
    db.set_trace_callback(lambda q: commits.append(q) if q == "COMMIT" else None)
    for t in range(10, 86401, 10):
        feed(db, t, 30 + t / 2000 if rising else 100)
    db.set_trace_callback(None)
    assert len(commits) <= (125 if rising else 24)
    assert db.execute("SELECT COUNT(*) FROM incident_samples").fetchone()[0] <= 24
    assert len(history(db)) <= (125 if rising else 1)
    feed(db, 86410, 0)
    feed(db, 86470, 0)
    assert history(db)[-1] == ("close", "info", 73.2 if rising else 100)


def test_persistent_fault_really_closes_when_it_recovers(db, monkeypatch):
    monkeypatch.setattr(config, "INCIDENT_MAX_OPEN_S", 60)
    feed(db, 100, 80)
    feed(db, 120, 80)
    feed(db, 160, 0)
    incidents.apply(db, detect.sweep(180, 180))
    assert history(db) == [("open", "error", 80), ("persistent", "error", 80)]
    assert incidents.open_count(db) == 1
    assert not detect.sweep(181, 181)
    feed(db, 220, 0)
    assert history(db)[-1] == ("close", "info", 80)
    assert incidents.open_count(db) == 0


def test_expiry_forgets_the_frozen_baseline_on_disk(db, monkeypatch):
    for t in range(100, 500, 10):
        feed(db, t, 10, "ping.rtt_med")
    baseline.maybe_flush(db, 500, force=True)
    for t in (500, 510, 520):
        feed(db, t, 200, "ping.rtt_med")
    monkeypatch.setattr(config, "INCIDENT_MAX_OPEN_S", 60)
    incidents.apply(db, detect.sweep(580, 580))
    assert history(db)[-1][0] == "expired"
    baseline.reset()
    baseline.load(db)
    assert baseline.get("ping.rtt_med", "gw").n == 0
    feed(db, 590, 200, "ping.rtt_med")
    assert baseline.get("ping.rtt_med", "gw").n == 1


@pytest.mark.parametrize("broken_on_return", [True, False])
def test_stale_resumes_without_fabricating_recovery(db, broken_on_return):
    feed(db, 100, 50)
    feed(db, 120, 50)
    incidents.apply(db, detect.sweep(730, 730))
    assert [r[0] for r in history(db)] == ["open", "stale"]
    detect.reset()
    assert incidents.load_open(db, 2000, 2000) == 1
    if broken_on_return:
        feed(db, 2010, 100)
        assert history(db)[-1] == ("reopen", "error", 100)
    feed(db, 2020, 0)
    feed(db, 2050, None)
    feed(db, 2080, 0)
    assert history(db)[-1][0] != "close"
    feed(db, 2140, 0)
    assert history(db)[-1][0] == "close"
    assert db.execute("SELECT COUNT(DISTINCT uid) FROM incidents").fetchone()[0] == 1


def test_gap_breaks_debounce_and_elapsed_cooldown_does_not_bypass_it(db):
    for t, value in [(100, 50), (110, None), (120, 50), (800, 50)]:
        feed(db, t, value)
    assert not history(db)
    feed(db, 820, 50)
    feed(db, 830, 0)
    feed(db, 890, 0)
    detect.reset()
    incidents.load_open(db, 4000, 4000)
    feed(db, 4010, 100)
    feed(db, 4020, 0)
    assert [r[0] for r in history(db)] == ["open", "close"]


def test_repeated_reopens_share_an_evidence_budget_and_extremum(db):
    for t in range(10, 100, 10):
        feed(db, t, 0)
    feed(db, 100, 90)
    feed(db, 120, 90)
    for t in range(130, 4130, 100):
        feed(db, t, 0)
        feed(db, t + 60, 0)
        feed(db, t + 70, 40)
    assert history(db)[-1] == ("reopen", "error", 90)
    assert db.execute("SELECT COUNT(DISTINCT uid) FROM incidents").fetchone()[0] == 1
    phases = db.execute("SELECT phase, COUNT(*) FROM incident_samples GROUP BY phase").fetchall()
    assert dict(phases) == {"pre": 6, "during": 24, "post": 3}


def test_over_budget_incidents_do_not_start_writing_on_the_next_sample(db, monkeypatch):
    monkeypatch.setattr(config, "INCIDENT_MAX_OPEN", 0)
    for t in range(10, 500, 10):
        feed(db, t, 100 if t < 300 else 0)
    assert [r[0] for r in history(db)] == ["open", "close"]
    assert db.execute("SELECT COUNT(*) FROM incident_samples").fetchone()[0] == 0


def test_ping_flood_preserves_host_and_app_coverage(db):
    detect.register_app_rule("depth", trip=7, clear=4, direction="+",
                             for_s=0, clear_for_s=0, severity="error")
    for t in range(10, 181, 10):
        for i in range(20):
            for name in ("ping.loss", "ping.loss_run", "ping.rtt_med"):
                feed(db, t, 0, name, str(i))
        feed(db, t, 99, "host.mem", "")
    feed(db, 200, 8, "app.depth", "value")
    feed(db, 210, 0, "app.depth", "value")
    assert signals.drops() > 0 and signals.stats()[0] <= config.SIGNAL_MAX
    rows = db.execute("SELECT signal,transition FROM incidents ORDER BY id").fetchall()
    assert rows == [("host.mem", "open"), ("app.depth", "open"), ("app.depth", "close")]


def test_broken_probe_reports_coverage_and_real_loss_gets_same_cycle_context(db, monkeypatch):
    targets = ["down", "working", "partial", "peer", "other", "gw"]
    monkeypatch.setattr(config, "TARGETS", targets)
    monkeypatch.setattr(config, "default_gateway", lambda: "gw")
    monkeypatch.setattr(ping.subprocess, "run", lambda *a, **k:
                        subprocess.CompletedProcess(a, 4, "", "fping: permission denied"))
    for t in (100, 110, 120):
        monkeypatch.setattr(ping.time, "monotonic", lambda t=t: t)
        monkeypatch.setattr(ping.time, "time", lambda t=t: t)
        ping.collect(db)
    assert not history(db)
    assert "ping" in signals.probe_errors()
    assert db.execute("SELECT event FROM ext_events").fetchall() == [("ping-unmeasured",)]

    for t in (130, 140, 150):
        monkeypatch.setattr(ping.time, "monotonic", lambda t=t: t)
        monkeypatch.setattr(ping.time, "time", lambda t=t: t)
        results = dict.fromkeys(targets, [2.0])
        results["down"] = [None] * 5
        results["partial"] = [1.0] * 19 + [None]
        monkeypatch.setattr(ping, "_run_fping", lambda r=results: r)
        ping.collect(db)
    assert "ping" not in signals.probe_errors()
    assert db.execute("SELECT event FROM ext_events ORDER BY id LIMIT 2").fetchall() == [
        ("ping-unmeasured",), ("ping-unmeasured-recovered",)]
    rows = db.execute("SELECT ts,signal,entity,value FROM incident_samples WHERE phase='context' "
                      "AND uid=(SELECT uid FROM incidents WHERE signal='ping.loss') ORDER BY id").fetchall()
    assert rows == [(150, "ping.gateway_loss", "gw", 0), (150, "ping.loss", "working", 0),
                    (150, "ping.loss", "partial", 5), (150, "ping.loss", "peer", 0)]


def test_partial_timeout_preserves_valid_peer_results(db, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("fping", 3, stderr=b"::1 : 2.0 3.0\nother : invalid\n")

    monkeypatch.setattr(config, "TARGETS", ["::1", "other"])
    monkeypatch.setattr(ping.subprocess, "run", timeout)
    ping.collect(db)
    assert signals.ring("ping.loss", "::1").last()[-1] == 0
    assert signals.ring("ping.loss", "other") is None
    assert "other" in signals.probe_errors()["ping"]


def test_dynamic_threshold_survives_restart_before_first_flush(db):
    for t in range(10, 410, 10):
        feed(db, t, 10, "ping.rtt_med")
    for t in (410, 420, 430):
        feed(db, t, 100, "ping.rtt_med")
    detect.reset()
    baseline.reset()
    baseline.load(db)
    incidents.load_open(db, 440, 440)
    for t in range(450, 700, 10):
        feed(db, t, 100, "ping.rtt_med")
    assert history(db) == [("open", "warn", 100)]
    assert incidents.open_count(db) == 1


def test_recovery_gap_then_fresh_ping_cannot_close_prematurely(db, monkeypatch):
    monkeypatch.setattr(config, "TARGETS", ["test"])
    for t, samples in [(100, [None]), (120, [None]), (130, [2.0]), (180, []), (190, [2.0])]:
        monkeypatch.setattr(ping.time, "monotonic", lambda t=t: t)
        monkeypatch.setattr(ping.time, "time", lambda t=t: t)
        monkeypatch.setattr(ping, "_run_fping", lambda samples=samples: {"test": samples})
        ping.collect(db)
    assert incidents.open_count(db) == 2
    assert "ping" not in signals.probe_errors()
    monkeypatch.setattr(ping.time, "monotonic", lambda: 250)
    monkeypatch.setattr(ping.time, "time", lambda: 250)
    ping.collect(db)
    assert incidents.open_count(db) == 0
