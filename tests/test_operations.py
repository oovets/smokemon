"""Integration checks for opt-in applications, collector coverage, and the read-only doctor."""

import io
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from smokemon import baseline, collect, config, detect, doctor, events, heartbeat, incidents, schema, ship, signals
from smokemon.probes import apps


@pytest.fixture(autouse=True)
def reset(monkeypatch, tmp_path):
    signals.reset()
    detect.reset()
    baseline.reset()
    detect.reload_rules("")
    monkeypatch.setattr(events, "_active", set())
    monkeypatch.setattr(config, "ENV_FILE", str(tmp_path / "smoke.env"))
    yield
    signals.reset()
    detect.reset()
    baseline.reset()
    detect.reload_rules("")


def test_file_check_detects_and_recovers(node_db, tmp_path, monkeypatch):
    fp = tmp_path / "fps"
    fp.write_text("6.5")
    spec = tmp_path / "checks.json"
    spec.write_text(json.dumps([{"name": "fps", "type": "value", "path": str(fp), "direction": "-",
                                 "trip": 10, "clear": 15, "for_s": 0, "clear_for_s": 0}]))
    monkeypatch.setattr(config, "APP_CHECKS_FILE", str(spec))
    monitor = apps.configure(node_db)
    assert monitor is not None
    assert "apps" in [n for _, n, _ in collect._probes(monitor)]
    assert "apps" not in [n for _, n, _ in collect._probes()]

    def poll():
        monitor.due.clear()
        monitor.collect(node_db)
        deadline = time.monotonic() + 2
        while monitor.pending and time.monotonic() < deadline:
            time.sleep(0.005)
            monitor.collect(node_db)
        assert not monitor.pending

    poll()
    assert node_db.execute("SELECT transition,signal,entity,value,threshold FROM incidents").fetchone() == (
        "open", "app.fps", "value", 6.5, 10.0)
    fp.unlink()
    poll()
    assert "app.fps" in signals.probe_errors()
    assert incidents.open_count(node_db) == 1
    fp.write_text("18")
    poll()
    assert not signals.probe_errors()
    assert node_db.execute("SELECT transition FROM incidents ORDER BY id DESC").fetchone() == ("close",)


def test_age_and_stale_numeric_files(tmp_path):
    fp = tmp_path / "work"
    fp.write_text("55")
    old = time.time() - 150
    os.utime(fp, (old, old))
    item = {"name": "output", "type": "age", "path": str(fp), "trip": 120}
    assert 149 < apps.measure(apps._parse(item)) < 155
    value = apps._parse(dict(item, type="value", max_age_s=30))
    with pytest.raises(ValueError):
        apps.measure(value)
    for invalid in ("nan", "inf", "not a number", "1" * 129):
        fp.write_text(invalid)
        with pytest.raises(ValueError):
            apps.measure(value)


def test_invalid_checks_fail_visibly(node_db, tmp_path, monkeypatch):
    path = tmp_path / "bad.json"
    monkeypatch.setattr(config, "APP_CHECKS_FILE", str(path))
    item = {"name": "worker", "type": "service", "unit": "worker.service"}
    for invalid in ([item, item], [item] * 17, [dict(item, unit="--help")],
                    [dict(item, typo="ignored")], [dict(item, for_s=-1)],
                    [{"name": "http", "type": "http", "url": "https://u:secret@host/"}],
                    [{"name": "m", "type": "value", "path": "/x", "trip": 2, "clear": 3}]):
        path.write_text(json.dumps(invalid))
        assert not apps.configure(node_db)
    assert "apps-config" in signals.probe_errors()
    assert "secret" not in str(node_db.execute("SELECT detail FROM ext_events").fetchall())


def test_process_check_ignores_zombies_and_name_prefixes(tmp_path):
    p = tmp_path / "42"
    p.mkdir()
    (p / "comm").write_text("worker)1\n")
    (p / "stat").write_text("42 (worker)1) Z 0")
    assert apps._process_missing("worker)1", str(tmp_path)) == 1
    (p / "stat").write_text("42 (worker)1) S 0")
    assert apps._process_missing("worker", str(tmp_path)) == 1
    assert apps._process_missing("worker)1", str(tmp_path)) == 0


def test_configuration_rejects_non_regular_file(tmp_path):
    pipe = tmp_path / "pipe"
    os.mkfifo(pipe)
    with pytest.raises(ValueError, match="regular"):
        apps.load(str(pipe))


def test_http_headers_only_and_service(monkeypatch):
    from http import client

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "example.invalid" and port == 9090 and timeout <= 3

        def request(self, method, path):
            assert (method, path) == ("GET", "/health?ready=1")

        def getresponse(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def close(self):
            pass

    monkeypatch.setattr(client, "HTTPConnection", Connection)
    http = apps._parse({"name": "worker", "type": "http", "url": "http://example.invalid:9090/health?ready=1"})
    for status in (200, 204, 301, 500):
        Connection.status = status
        assert apps.measure(http) == float(status >= 300)

    def inactive(cmd, **kwargs):
        assert cmd == ["systemctl", "is-active", "--quiet", "worker.service"]
        assert "shell" not in kwargs and kwargs["timeout"] <= 3
        return SimpleNamespace(returncode=3)

    monkeypatch.setattr(apps.subprocess, "run", inactive)
    assert apps.measure(apps._parse({"name": "worker", "type": "service", "unit": "worker.service"})) == 1


def test_stalled_worker_is_bounded(node_db, monkeypatch):
    release = threading.Event()
    entered = threading.Event()
    calls = []

    def stalled(check):
        calls.append(check.name)
        entered.set()
        release.wait(5)
        return 0.0

    monkeypatch.setattr(apps, "measure", stalled)
    monitor = apps.Monitor([apps._parse({"name": "task", "type": "process", "comm": "task"})])
    try:
        monitor.collect(node_db)
        assert entered.wait(1)
        monitor.pending["task"] -= 10
        monitor.due.clear()
        monitor.collect(node_db)
        monitor.collect(node_db)
        assert calls == ["task"] and "app.task" in signals.probe_errors()
        assert node_db.execute("SELECT COUNT(*) FROM ext_events").fetchone()[0] == 1
    finally:
        release.set()


def test_heartbeat_summary_resets_without_replaying_old_counts(node_db, monkeypatch):
    monkeypatch.setattr(config, "SITE", "stockholm-01")
    # A newly started machine can have a smaller uptime than earlier simulated probes.
    monkeypatch.setattr(time, "monotonic", lambda: 5.0)
    signals.feed("ping.loss", "a", 0, mono=4)
    signals.feed("ping.loss", "b", 50, mono=4)
    signals.feed("ping.rtt_med", "a", 30, mono=4)
    signals.feed("ping.rtt_med", "b", 10, mono=4)
    monkeypatch.setattr(signals, "_drops", 2)
    signals.report_probe("ping", "missing one target")
    collect._guarded("ping", lambda c: None, node_db)()
    heartbeat.collect(node_db)
    signals.report_probe("ping", None)
    monkeypatch.setattr(time, "monotonic", lambda: 6.0)
    heartbeat.collect(node_db)
    rows = node_db.execute("SELECT site,signal_drops_interval,probe_faults,ping_loss_pct,ping_rtt_ms "
                           "FROM heartbeats ORDER BY id").fetchall()
    assert rows == [("stockholm-01", 2, "ping", 25, 20), ("stockholm-01", 0, None, None, None)]


def test_doctor_checks_delivery_and_db_without_network(node_db, tmp_db, monkeypatch, capsys):
    monkeypatch.setattr(config, "TARGETS", [])
    monkeypatch.setattr(config, "HUBS", [("https://example.invalid/ingest", "sample-secret")])
    ship.init_state(node_db)
    assert doctor.run(str(tmp_db)) == 1
    schema.insert(node_db, "heartbeats", [{"ts": time.time() - 1, "interval_s": 300, "signals": 5}])
    node_db.commit()
    assert doctor.run(str(tmp_db)) == 1
    ship._set_last(node_db, config.hub_dest(config.HUBS[0][0]), "heartbeats", 1)
    node_db.commit()
    assert doctor.run(str(tmp_db)) == 0
    assert doctor.run(str(tmp_db), "unknown") == 1
    text = capsys.readouterr().out
    assert "no heartbeat acknowledged" in text and "latest heartbeat acknowledged" in text
    assert "sample-secret" not in text and "reusable" in text
    assert node_db.execute("SELECT count(*) FROM heartbeats").fetchone()[0] == 1


def test_doctor_reports_gaps_and_remote_node(hub_db, seed, monkeypatch):
    seed.heartbeat("bad", time.time() - 2, signals=2, probe_faults="ping")
    seed.heartbeat("stale", time.time() - 9999, signals=2)
    seed.heartbeat("good", time.time() - 2, signals=5)
    assert doctor.run(str(hub_db)) == 1
    assert doctor.run(str(hub_db), "stale") == 1
    assert doctor.run(str(hub_db), "good") == 0

    def fake(url, timeout):
        assert url == "https://example.invalid/api/fleet" and timeout <= 5
        return io.BytesIO(json.dumps({"fleet": doctor.hubapi.fleet(seed.conn)}).encode())

    monkeypatch.setattr(doctor.urllib.request, "urlopen", fake)
    assert doctor.run(node="bad", hub_url="https://example.invalid") == 1
    assert doctor.run(node="good", hub_url="https://example.invalid/ingest") == 0
