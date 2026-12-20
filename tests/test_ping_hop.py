"""The opt-in hop past the gateway: discovery, measurement for context only, and the diagnosis."""

import subprocess
import time

import pytest

from smokemon import analyze, baseline, config, detect, events, heartbeat, incidents, ping_path, signals
from smokemon.probes import ping

GW, HOP, TARGET = "192.168.1.1", "100.64.0.1", "1.1.1.1"


@pytest.fixture
def db(node_db, monkeypatch):
    signals.reset()
    detect.reset()
    baseline.reset()
    detect.reload_rules("")
    ping_path._hop_cache.clear()
    ping._hop_runs.clear()
    monkeypatch.setattr(events, "_active", set())
    monkeypatch.setattr(config, "TARGET_SPECS", [TARGET, "gw", "hop"])
    monkeypatch.setattr(config, "PING_COUNT", 4)
    monkeypatch.delenv("SMOKEMON_GATEWAY", raising=False)
    monkeypatch.setattr(ping_path, "_route_get", lambda dst: ("eth0", GW))
    incidents.ensure_table(node_db)
    yield node_db
    signals.reset()
    detect.reset()
    baseline.reset()
    ping_path._hop_cache.clear()
    ping._hop_runs.clear()


def _ping_reply(stdout):
    def run(cmd, **kwargs):
        assert cmd[:7] == ["ping", "-n", "-c", "1", "-W", "1", "-t"] and cmd[7] == "2"
        assert cmd[8:10] == ["-I", "eth0"] and cmd[-1] == TARGET
        return subprocess.CompletedProcess(cmd, 1, stdout, "")
    return run


@pytest.mark.parametrize(("stdout", "found"), [
    (f"PING {TARGET} 56(84) bytes of data.\nFrom {HOP} icmp_seq=1 Time to live exceeded\n", HOP),
    (f"From {GW} icmp_seq=1 Time to live exceeded\n", None),        # still the gateway
    ("", None),                                                      # the router stays silent
    (f"64 bytes from {TARGET}: icmp_seq=1 ttl=58 time=9.8 ms\n", None),
    ("From not-an-address icmp_seq=1 Time to live exceeded\n", None),
])
def test_discover_hop_reads_the_ttl_exceeded_reply(monkeypatch, stdout, found):
    monkeypatch.setattr(subprocess, "run", _ping_reply(stdout))
    assert ping_path.discover_hop(TARGET, "eth0", GW) == found


def test_hop_alias_adds_the_discovered_router_once_per_ttl(db, monkeypatch):
    calls = []
    monkeypatch.setattr(ping_path, "discover_hop", lambda dst, iface, gw: calls.append(dst) or HOP)
    first = ping_path.resolve()
    assert first.targets == (TARGET, GW, HOP) and first.hop == HOP and not first.missing_gateway
    assert ping_path.resolve().targets == first.targets and calls == [TARGET]


def test_silent_hop_is_dropped_without_a_coverage_gap(db, monkeypatch):
    monkeypatch.setattr(ping_path, "discover_hop", lambda *a: None)
    path = ping_path.resolve()
    assert path.targets == (TARGET, GW) and path.hop is None and not path.missing_gateway


def test_without_the_alias_nothing_is_discovered(db, monkeypatch):
    monkeypatch.setattr(config, "TARGET_SPECS", [TARGET, "gw"])
    monkeypatch.setattr(ping_path, "discover_hop", lambda *a: pytest.fail("probed a router nobody asked for"))
    assert ping_path.resolve().targets == (TARGET, GW)
    assert config._resolve_targets(["1.1.1.1", "hop"]) == ["1.1.1.1"]


def test_hop_is_context_only_and_summarised(db, monkeypatch):
    monkeypatch.setattr(ping_path, "discover_hop", lambda *a: HOP)
    monkeypatch.setattr(ping, "_run_fping", lambda: {TARGET: [None, None, None, 20.0], GW: [1.0] * 4,
                                                     HOP: [5.0, 6.0, 7.0, 8.0]})
    for now in (100, 110, 120):
        monkeypatch.setattr(time, "time", lambda t=now: t)
        monkeypatch.setattr(time, "monotonic", lambda t=now: t)
        ping.collect(db)
    entities = {e for (e,) in db.execute("SELECT DISTINCT entity FROM incidents")}
    assert entities == {TARGET}, "the hop opened incidents of its own"
    context = db.execute(
        "SELECT s.signal, s.entity, s.value FROM incident_samples s JOIN incidents i USING(uid) "
        "WHERE i.signal='ping.loss' AND phase='context' ORDER BY s.id").fetchall()
    assert ("ping.gateway_loss", GW, 0) in context and ("ping.hop_loss", HOP, 0) in context
    summary = ping.hop_summary(0)
    assert summary == {"ping_hop": HOP, "ping_hop_loss_pct": 0.0, "ping_hop_rtt_ms": 6.5}
    assert heartbeat._ping_summary(0)["ping_hop_rtt_ms"] == 6.5


def test_silent_hop_does_not_mark_the_cycle_unmeasured(db, monkeypatch):
    monkeypatch.setattr(ping_path, "discover_hop", lambda *a: HOP)
    monkeypatch.setattr(ping, "_run_fping", lambda: {TARGET: [9.0] * 4, GW: [1.0] * 4})
    reasons = []
    monkeypatch.setattr(signals, "report_probe", lambda name, reason: reasons.append(reason))
    ping.collect(db)
    assert reasons == [None]
    assert ping.hop_summary(0)["ping_hop_loss_pct"] is None


@pytest.mark.parametrize(("hop", "finding"), [
    (0, "Gateway and ISP edge responded"),
    (40, "Loss also at the ISP edge"),
    (None, "Gateway responded at onset"),
])
def test_diagnosis_uses_the_hop(hop, finding):
    inc = {"signal": "ping.loss", "state": "ongoing", "entity": TARGET, "worst_value": 50,
           "transitions": [{"transition": "open"}], "ping_iface": "eth0"}
    context = [{"signal": "ping.gateway_loss", "entity": GW, "value": 0}]
    if hop is not None:
        context.append({"signal": "ping.hop_loss", "entity": HOP, "value": hop})
    assert analyze.diagnosis(inc, context)[0] == finding
