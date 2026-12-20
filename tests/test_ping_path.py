"""Path selection, failover and same-cycle evidence without sending traffic."""

import io
import json
import subprocess
import sys
import time

import pytest

from smokemon import baseline, config, detect, doctor, events, heartbeat, incidents, ping_path, schema, signals
from smokemon.probes import ping


def test_route_get_uses_first_public_address_and_expands_aliases(monkeypatch):
    def run(cmd, **kwargs):
        assert cmd == ["ip", "-j", "route", "get", "9.9.9.9"]
        return subprocess.CompletedProcess(cmd, 0, '[{"dev":"wlan0","gateway":"192.168.10.1"}]')

    monkeypatch.setattr(subprocess, "run", run)
    env = {"SMOKEMON_TARGETS": "gw,192.168.20.2,example.test,9.9.9.9,8.8.8.8,auto", "SMOKEMON_GATEWAY": ""}
    route = ping_path.resolve(env)
    assert route == ping_path.Path("wlan0", "192.168.10.1", (
        "192.168.10.1", "192.168.20.2", "example.test", "9.9.9.9", "8.8.8.8"))
    env["SMOKEMON_GATEWAY"] = "192.168.10.2"
    route = ping_path.resolve(env)
    assert route.gateway == route.targets[0] == "192.168.10.2"
    assert "192.168.10.1" not in route.targets


def test_proc_fallback_uses_lowest_active_metric(monkeypatch):
    routes = """Iface Destination Gateway Flags RefCnt Use Metric Mask
eth0 00000000 0100000A 0003 0 0 500 00000000
eth1 00000000 0200000A 0002 0 0 5 00000000
eth2 00000000 0300000A 0203 0 0 1 00000000
eth3 00000000 0400000A 0003 0 0 20 00000000
eth4 00000000 0500000A 0003 0 0 30 00000000
bad 00000000 ???????? 0003 0 0 0 00000000
"""
    monkeypatch.setattr("builtins.open", lambda path: io.StringIO(routes))

    def unavailable(*a, **kw):
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", unavailable)
    route = ping_path.resolve({"SMOKEMON_TARGETS": "1.1.1.1,gateway", "SMOKEMON_GATEWAY": ""})
    assert route == ping_path.Path("eth3", "10.0.0.4", ("1.1.1.1", "10.0.0.4"))


def test_direct_route_does_not_invent_gateway(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, '[{"dev":"tun0"}]'))
    monkeypatch.setattr(ping_path, "_proc_default", lambda: ("unrelated", "192.168.1.1"))
    route = ping_path.resolve({"SMOKEMON_TARGETS": "1.1.1.1,gw", "SMOKEMON_GATEWAY": ""})
    assert route == ping_path.Path("tun0", None, ("1.1.1.1",), True)


@pytest.fixture
def db(node_db, monkeypatch):
    signals.reset()
    detect.reset()
    baseline.reset()
    detect.reload_rules("")
    monkeypatch.setattr(events, "_active", set())
    monkeypatch.setattr(incidents, "_ping_path", ())
    monkeypatch.setattr(ping, "_path", ping_path.Path(None, None, ()))
    monkeypatch.setattr(ping, "_path_since", 0.0)
    monkeypatch.setattr(config, "TARGET_SPECS", ["1.1.1.1", "gw"])
    monkeypatch.setattr(config, "PING_COUNT", 4)
    monkeypatch.delenv("SMOKEMON_GATEWAY", raising=False)
    incidents.ensure_table(node_db)
    yield node_db
    signals.reset()
    detect.reset()
    baseline.reset()


def test_gateway_only_recovers_after_missing_at_boot(db, monkeypatch):
    monkeypatch.setattr(config, "TARGET_SPECS", ["gw"])
    monkeypatch.setattr(config, "TARGETS_DEFAULT", ())
    monkeypatch.setattr(config, "TARGETS", [])
    monkeypatch.setattr(ping_path, "_proc_default", lambda: (None, None))
    replies = iter([None, ("eth0", "192.168.1.1")])
    monkeypatch.setattr(ping_path, "_route_get", lambda dst: next(replies))
    monkeypatch.setattr(ping, "_run_fping", lambda: {"192.168.1.1": [2.0] * 4})
    ping.collect(db)
    assert "gateway" in signals.probe_errors()["ping"]
    assert not signals.keys()
    ping.collect(db)
    assert not signals.probe_errors()
    assert ping.last_targets() == ("192.168.1.1",)
    assert signals.ring("ping.loss", "192.168.1.1").last()[-1] == 0


def test_route_switch_binds_both_targets_and_restarts_hold(db, monkeypatch):
    def run(cmd, **kwargs):
        if cmd[0] == "ip":
            return subprocess.CompletedProcess(cmd, 0, json.dumps([{"dev": iface, "gateway": gateway}]))
        assert cmd[cmd.index("-I") + 1] == iface
        assert cmd[cmd.index("--") + 1:] == ["1.1.1.1", gateway]
        wan = "- - - -" if now < 130 else "1 5 - 100"
        return subprocess.CompletedProcess(cmd, 1, "", f"{gateway} : 1 2 3 4\n1.1.1.1 : {wan}\n")

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(time, "monotonic", lambda: now)
    for now in (100, 110, 120, 130, 140):
        iface, gateway = ("wlan0", "192.168.1.1") if now < 120 else ("eth0", "192.168.2.1")
        ping.collect(db)
        assert ping.last_path() == (iface, gateway)
        if now == 120:
            assert db.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0
    assert ping.path_since() == 120
    summary = heartbeat._ping_summary(0)
    assert summary["ping_gateway"] == "192.168.2.1"
    assert summary["ping_loss_pct"] == 50
    assert summary["ping_late_pct"] == 16.67
    assert summary["ping_gateway_loss_pct"] == 0
    assert db.execute("SELECT signal FROM incidents").fetchall() == [("ping.loss",)]


def test_gateway_lateness_and_target_loss_share_evidence(db, monkeypatch):
    monkeypatch.setattr(ping_path, "_route_get", lambda dst: ("eth1", "192.168.1.1"))
    monkeypatch.setattr(ping, "_run_fping", lambda: {"1.1.1.1": [1.0, 60.0, None, 2.5],
                                                   "192.168.1.1": [60.0, 75.0, 1.0, 1.5]})
    for now in (100, 110, 120):
        monkeypatch.setattr(time, "time", lambda t=now: t)
        monkeypatch.setattr(time, "monotonic", lambda t=now: t)
        ping.collect(db)
    assert db.execute(
        "SELECT DISTINCT ping_iface, ping_gateway, ping_timeout_ms, ping_late_ms FROM incidents"
    ).fetchall() == [("eth1", "192.168.1.1", 500, 50)]

    def context(signal):
        return db.execute(
            "SELECT s.signal, s.entity, s.value FROM incident_samples s JOIN incidents i USING(uid) "
            "WHERE i.signal = ? AND i.entity = '1.1.1.1' AND phase = 'context' ORDER BY s.id", (signal,)
        ).fetchall()
    assert context("ping.late") == [
        ("ping.gateway_late", "192.168.1.1", 50), ("ping.loss", "1.1.1.1", 25),
        ("ping.gateway_loss", "192.168.1.1", 0)]
    assert context("ping.loss") == [
        ("ping.late", "1.1.1.1", 25), ("ping.gateway_loss", "192.168.1.1", 0)]


def test_doctor_only_looks_up_route_and_never_probes(db, tmp_db, monkeypatch, capsys):
    schema.insert(db, "heartbeats", [{"ts": time.time() - 1, "interval_s": 300, "signals": 5}])
    db.commit()
    monkeypatch.setattr(config, "HUBS", [])

    def lookup(cmd, **kwargs):
        assert cmd == ["ip", "-j", "route", "get", "1.1.1.1"]
        return subprocess.CompletedProcess(cmd, 0, '[{"dev":"test0","gateway":"192.168.1.1"}]')

    monkeypatch.setattr(subprocess, "run", lookup)
    env = {"SMOKEMON_TARGETS": "gw,1.1.1.1", "SMOKEMON_FPING": sys.executable,
           "SMOKEMON_GATEWAY": "192.168.1.2", "SMOKEMON_PING_TIMEOUT_MS": "750"}
    assert doctor._local(str(tmp_db), None, env)
    output = capsys.readouterr().out
    assert "test0" in output and "192.168.1.2" in output and "750 ms" in output
