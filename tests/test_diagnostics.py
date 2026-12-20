"""Linux incident evidence, with simulated observations and no live interfaces."""

import json
import os
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from smokemon import adapters, baseline, config, detect, signals
from smokemon.probes import diagnostics as diag
from smokemon.probes import host, net, ping, wifi


@pytest.fixture
def clock(monkeypatch):
    state = SimpleNamespace(now=60.0, processes={}, counters={}, links={})
    state.monotonic = lambda: state.now
    monkeypatch.setattr(diag, "time", state)
    monkeypatch.setattr(diag, "_holds", {})
    monkeypatch.setattr(diag, "_recent", None)
    monkeypatch.setattr(diag, "_samples", deque(maxlen=2))
    monkeypatch.setattr(diag, "_ts_iface", None)
    monkeypatch.setattr(host, "_CLK", 100)
    monkeypatch.setattr(host, "_PAGE", 4096)
    monkeypatch.setattr(config, "INCIDENT_PROCESSES", True)
    monkeypatch.setattr(config, "INCIDENT_NETWORK", True)
    monkeypatch.setattr(config, "PING_INTERVAL", 10)
    monkeypatch.setattr(wifi, "_history", deque())
    monkeypatch.setattr(host, "_tcp_metrics_linux", lambda: state.counters)
    monkeypatch.setattr(adapters, "read_net_counters", lambda: [
        (name, rx, tx, 0, 0) for name, (rx, tx) in state.links.items()
    ])
    monkeypatch.setattr(ping, "last_path", lambda: ("wlan0", "192.0.2.1"))
    return state


def test_transport_deltas_only_for_selected_link_with_active_wifi(clock, monkeypatch):
    monkeypatch.setattr(net, "_tailscale_iface", lambda: "tailscale0")
    monkeypatch.setattr(adapters, "read_net_errors", lambda: [])
    clock.links = {"wlan0": (1000, 1000), "eth0": (800, 900), "tailscale0": (50, 100)}
    clock.counters = dict(retrans_segs=5, estab_resets=10, udp_in_errors=14)
    net.collect(None)
    clock.now += 10
    clock.links = {"wlan0": (1500, 1200), "eth0": (1000, 1000), "tailscale0": (150, 100)}
    clock.counters = dict(retrans_segs=12, estab_resets=12, udp_in_errors=17, conntrack_used=420, conntrack_max=500)
    wifi._history.append(wifi._Sample(clock.now, dict(iface="wlan0", state="connected", rssi=-81, ap="private"),
                                     active=True, delta=dict(tx_packets=100, retries=145, failed=2),
                                     event=dict(kind="roam", active=True)))
    network = diag.capture("ping.loss", "example", "open")["network"]
    assert network["interval_s"] == 10 and network["iface"] == "wlan0"
    assert (network["rx_bps"], network["tx_bps"]) == (400, 160)
    assert (network["retrans_delta"], network["resets_delta"], network["udp_errors_delta"]) == (7, 2, 3)
    assert network["conntrack_used"] == 420 and network["conntrack_max"] == 500
    w = network["wifi"]
    assert w["roams"] == 1 and w["rssi"] == -81 and w["retries_per_100"] == 145
    assert "private" not in repr(network)
    # A simultaneous fault on another link must not pick up Wi-Fi data.
    wired = diag.capture("ping.loss", "example", "reopen", iface="eth0")["network"]
    assert "wifi" not in wired and wired["rx_bps"] == 160
    ts = diag.capture("net.err_rate", "tailscale", "close")["network"]
    assert "wifi" not in ts and ts["iface"] == "tailscale0" and ts["rx_bps"] == 80
    wifi._history[-1].active = False
    assert "wifi" not in diag.capture("wifi.rssi", "", "open")["network"]


def test_counter_reset_gap_and_missing_samples_have_no_invented_rates(clock):
    assert diag.capture("ping.loss", "", "open") == {}
    clock.now += 10
    clock.counters = dict(retrans_segs=5)
    clock.links = {"wlan0": (1000, 2000)}
    diag.sample_network()
    clock.now += 10
    clock.counters = dict(retrans_segs=1, conntrack_used=0)
    clock.links = {"wlan0": (0, 2000)}
    row = diag.capture("wifi.unstable", "", "close")["network"]
    assert row["conntrack_used"] == row["tx_bps"] == 0
    assert "retrans_delta" not in row and "rx_bps" not in row
    clock.now += 500
    row = diag.capture("wifi.unstable", "", "open")["network"]
    assert "interval_s" not in row and "tx_bps" not in row


def test_proc_stat_only_and_scan_budget(clock, monkeypatch, tmp_path):
    p = tmp_path / "42"
    p.mkdir()
    fields = ["S"] + ["0"] * 21
    fields[11], fields[12], fields[19], fields[21] = "45", "97", "600", "1024"
    (p / "stat").write_text("42 (my ) worker) " + " ".join(fields))
    (p / "cmdline").write_text("secret")
    (tmp_path / "100").mkdir()  # exited process
    monkeypatch.setattr(diag, "os", SimpleNamespace(scandir=lambda _: os.scandir(tmp_path)))
    first = diag._scan(clock.now)
    assert first.items == {(42, 600): ("my ) worker", 142, 1024)}
    assert not first.truncated
    assert diag._scan(clock.now - 1).truncated
    monkeypatch.setattr(diag, "_MAX_PIDS", 0)
    assert diag._scan(clock.now).truncated


@pytest.mark.parametrize(("state", "event"), [(detect.ARMED, "open"), (detect.CLOSING, "close")])
def test_one_scan_per_hold_and_transition_with_cpu_delta_and_memory_ranking(clock, monkeypatch, state, event):
    waiting = set()
    monkeypatch.setattr(detect, "state_of", lambda k: state if k in waiting else detect.OK)
    scan = Mock(side_effect=lambda now: diag._Processes(now, clock.processes, False))
    monkeypatch.setattr(diag, "_scan", scan)
    diag.prepare_processes()
    scan.assert_not_called()
    waiting.update(detect.incident_key(k, "") for k in ("host.temp", "host.mem"))
    clock.processes = {(n, 123): ("worker", 10, 256) for n in range(1, 8)}
    diag.prepare_processes()
    clock.now += 10
    diag.prepare_processes()
    assert scan.call_count == 1
    clock.now += 10
    clock.processes = {(n, 123): ("worker", 10 + n * 500, (10 - n) * 256) for n in range(1, 8)}
    cpu = diag.capture("host.temp", "", event)["processes"]
    mem = diag.capture("host.mem", "", event)["processes"]
    assert scan.call_count == 2
    assert cpu["rank_by"] == "cpu" and cpu["interval_s"] == 20
    assert [r["pid"] for r in cpu["rows"]] == [7, 6, 5, 4, 3]
    assert cpu["rows"][0]["cpu_pct"] == 175
    assert mem["rank_by"] == "rss" and mem["rows"][0]["rss_mb"] == 9
    waiting.clear()
    diag.prepare_processes()
    assert not diag._holds and diag._recent is None
    assert scan.call_count == 2


def test_pid_reuse_or_immediate_reopen_has_no_cpu_baseline(clock, monkeypatch):
    monkeypatch.setattr(diag, "_scan", lambda t: diag._Processes(t, {(99, 2): ("worker", 600, 256)}, False))
    diag._holds["host.mem", detect.ARMED] = diag._Processes(0, {(99, 1): ("gone", 0, 256)}, True)
    row = diag.capture("host.mem", "", "open")["processes"]
    assert row["truncated"] and "cpu_pct" not in row["rows"][0]
    row = diag.capture("host.psi_cpu", "", "reopen")["processes"]
    assert row["rank_by"] == "rss" and "cpu_pct" not in row["rows"][0]


def test_real_thermal_hold_persists_only_confirmed_process_snapshots(node_db, clock, monkeypatch):
    clock.time = lambda: clock.now
    monkeypatch.setattr(host, "time", clock)
    monkeypatch.setattr(signals, "time", clock)
    monkeypatch.setattr(host, "_LAST", {})
    monkeypatch.setattr(host, "_last", 0)
    monkeypatch.setattr(host, "_slow_last", 60)
    monkeypatch.setattr(host, "_pi_throttle_bits", lambda: None)
    monkeypatch.setattr(config, "HARDWARE_ENABLED", False)
    for fn in ("_oom_count_linux", "_cpu_throttle_linux", "_cpu_linux"):
        monkeypatch.setattr(host, fn, lambda: None)
    monkeypatch.setattr(host, "_meminfo", dict)
    monkeypatch.setattr(host, "_psi_linux", lambda: (None, None, None))
    monkeypatch.setattr(host, "_disks", list)
    monkeypatch.setattr(host, "_self_proc", lambda dt: None)
    monkeypatch.setattr(host, "_thermal_zones_linux", lambda: {"CPU": 105 if clock.now < 150 else 30})
    scans = Mock(side_effect=lambda t: diag._Processes(t, {(123, 1): ("app", int(t * 134), 256)}, False))
    monkeypatch.setattr(diag, "_scan", scans)
    for module in detect, signals, baseline:
        module.reset()
    try:
        for clock.now in range(60, 361, 30):
            host.collect(node_db)
        rows = node_db.execute("SELECT transition,diagnostics_json FROM incidents WHERE diagnostics_json IS NOT NULL")
        captures = [(event, json.loads(data)["processes"]["rows"][0]["cpu_pct"]) for event, data in rows]
        assert captures == [("open", 134), ("close", 134)]
        assert scans.call_count == 4
    finally:
        for module in detect, signals, baseline:
            module.reset()


def test_opt_out_and_non_transition_do_no_work(clock, monkeypatch):
    forbidden = Mock(side_effect=AssertionError)
    monkeypatch.setattr(diag, "_scan", forbidden)
    monkeypatch.setattr(diag, "_network_sample", forbidden)
    monkeypatch.setattr(detect, "state_of", lambda _: detect.ARMED)
    assert not diag.capture("host.mem", "", "update")
    assert not diag.capture("ping.loss", "", "stale")
    assert not diag.capture("disk.used_pct", "/", "open")
    monkeypatch.setattr(config, "INCIDENT_PROCESSES", False)
    monkeypatch.setattr(config, "INCIDENT_NETWORK", False)
    assert not diag.capture("host.mem", "", "open")
    assert not diag.capture("ping.loss", "", "open")
    diag.prepare_processes()
    diag.sample_network()
    forbidden.assert_not_called()


def test_bounded_untrusted_snapshots():
    row = dict(pid=1, name="n" * 1000, cpu_pct=float("nan"), rss_mb=1.5, args="private")
    raw = {"processes": {"rows": [row] * 100, "truncated": []},
           "network": {"iface": "bad\nname", "rx_bps": -1, "tx_bps": True, "retrans_delta": [],
                       "wifi": dict(state="connected", rssi=-999, retries=5, tx_packets=1e-310, ap="private")}}
    data = diag.sanitize(raw)
    assert data["network"] == {"wifi": {"state": "connected", "retries": 5}}
    assert len(data["processes"]["rows"]) == 5
    assert data["processes"]["rows"][0] == dict(pid=1, name="n" * 64, rss_mb=1.5)
    assert "private" not in json.dumps(data, allow_nan=False)
    assert diag.sanitize(data) == data
    for value in (None, [], {"network": [], "processes": {"rows": [None, []]}}):
        assert diag.sanitize(value) == {}
