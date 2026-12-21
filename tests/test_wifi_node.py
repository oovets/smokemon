"""Radio fixtures and an offline collector, with no network or elevated permissions."""

import json
import os
import re
import subprocess
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from smokemon import adapters, band_status, baseline, collect, config, detect, heartbeat, incidents, signals
from smokemon.adapters import linux
from smokemon.probes import ping, wifi

_ADDRESS = "02:00:00:00:00:02"
_LINK = f"""Connected to {_ADDRESS} (on wlp1s0)
    SSID: signal: -99 dBm
    freq: 5180
    signal: -53 dBm
    tx bitrate: 300.5 MBit/s MCS 10
"""
_STATIONS = f"""Station 02:00:00:00:00:07 (on wlp1s0)
    tx packets: 7000
Station {_ADDRESS} (on wlp1s0)
    tx packets: 200
    tx retries: 17
    tx failed: 1
"""


@pytest.fixture
def radio(monkeypatch):
    monkeypatch.setattr(linux, "_IW", "/sbin/iw")
    monkeypatch.setattr(linux, "_wifi_ifaces", lambda: ["wlan0", "wlp1s0"])
    monkeypatch.setattr(linux, "_machine_key", lambda: b"mock-machine")
    monkeypatch.setattr(linux, "_wireless_stats", lambda _: {"noise_dbm": -95, "retry_count": 800})
    mock = Mock()
    monkeypatch.setattr(linux.subprocess, "run", mock)
    return mock


def _ok(text):
    return subprocess.CompletedProcess([], 0, stdout=text, stderr="")


def test_select_routed_adapter_no_raw_identifiers(radio, monkeypatch):
    radio.side_effect = [_ok(_LINK), _ok(_STATIONS)]
    sample = linux.wifi_probe("wlp1s0")
    assert [call.args[0][2:] for call in radio.call_args_list] == [
        ["wlp1s0", "link"], ["wlp1s0", "station", "get", _ADDRESS]]
    assert sample["state"] == "connected" and sample["rssi"] == -53
    assert sample["freq_mhz"] == 5180 and sample["tx_mbps"] == 300.5 and sample["noise_dbm"] == -95
    assert (sample["tx_packets"], sample["retries"], sample["failed"]) == (200, 17, 1)
    assert re.fullmatch("AP-[A-F0-9]{10}", sample["ap"])
    assert _ADDRESS not in repr(sample) and "SSID" not in repr(sample)
    assert linux._ap_label(_ADDRESS) == sample["ap"]
    monkeypatch.setattr(config, "NODE", "another-node")
    assert linux._ap_label(_ADDRESS) != sample["ap"]


@pytest.mark.parametrize("response", [_ok(""), subprocess.CompletedProcess([], 1, stderr="unsupported")])
def test_decimal_frequency_and_counters_on_dump_only_driver(radio, response):
    radio.side_effect = [_ok(_LINK.replace("5180", "2437.0")), response, _ok(_STATIONS)]
    sample = linux.wifi_probe("wlp1s0")
    assert sample["freq_mhz"] == 2437 and sample["retries"] == 17
    assert radio.call_args.args[0][-2:] == ["station", "dump"]


def test_on_ethernet_find_connected_spare_and_ignore_mismatched_counters(radio):
    radio.side_effect = [_ok("Not connected.\n"), _ok(_LINK), _ok(_STATIONS.split("Station " + _ADDRESS)[0])]
    sample = linux.wifi_probe("eth0")
    assert sample["state"] == "connected" and sample["iface"] == "wlp1s0"
    assert sample["tx_packets"] is sample["retries"] is sample["failed"] is None


def test_unsupported_station_and_invalid_fields_are_unknown(radio):
    bad = _LINK.replace("-53 dBm", "-256 dBm").replace("5180", "not-known").replace("300.5 MBit", "broken")
    radio.side_effect = [_ok(bad), subprocess.CompletedProcess([], 1, stderr="Operation not permitted")]
    sample = linux.wifi_probe("wlp1s0")
    assert sample["state"] == "connected" and sample["reason"] == "permission"
    assert sample["tx_packets"] is sample["retries"] is sample["failed"] is None
    assert sample["tx_mbps"] is sample["freq_mhz"] is sample["rssi"] is None


def test_distinguish_absent_disconnected_and_failed_probes(radio, monkeypatch):
    radio.side_effect = [_ok("Not connected."), _ok(""), PermissionError(), subprocess.TimeoutExpired("iw", 1)]
    assert linux.wifi_probe("wlan0") == {"state": "disconnected", "iface": "wlan0"}
    assert linux.wifi_probe("wlan0")["state"] == "unavailable"
    assert linux.wifi_probe("wlan0")["reason"] == "permission"
    assert linux.wifi_probe("wlan0")["reason"] == "timeout"
    monkeypatch.setattr(linux, "_IW", None)
    assert linux.wifi_probe("wlan0")["reason"] == "no_iw"
    monkeypatch.setattr(linux, "_wifi_ifaces", list)
    assert linux.wifi_probe("wlan0") == {"state": "absent"}


@pytest.fixture
def node(node_db, monkeypatch):
    for module in (detect, signals, baseline):
        module.reset()
    t = SimpleNamespace(now=1000.0, iface="wlan0", data={}, db=node_db)
    clock = SimpleNamespace(monotonic=lambda: t.now, time=lambda: t.now + 1_700_000_000)
    for module in (wifi, heartbeat, signals):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(wifi, "_history", deque(maxlen=wifi._history.maxlen))
    monkeypatch.setattr(adapters, "wifi_probe", lambda route: t.data)
    monkeypatch.setattr(ping, "last_path", lambda: (t.iface, "192.0.2.1"))
    monkeypatch.setattr(config, "WIFI_ENABLED", True)
    monkeypatch.setattr(config, "WIFI_INTERVAL", 10.0)

    def sample(state="connected", *, seconds=10, **extra):
        t.now += seconds
        t.data = {"iface": "wlan0", "state": state}
        if state == "connected":
            t.data.update(ap="AP-0000000001", rssi=-50, freq_mhz=2412, tx_mbps=150)
        t.data.update(extra)
        wifi.collect(t.db)
        return wifi.summary(heartbeat._last_beat, t.now)

    def beat():
        heartbeat.collect(t.db)
        data = t.db.execute("SELECT wifi_json FROM heartbeats ORDER BY id DESC LIMIT 1").fetchone()[0]
        return json.loads(data) if data else None

    t.sample, t.beat = sample, beat
    yield t
    for module in (detect, signals, baseline):
        module.reset()


def test_heartbeat_includes_fresh_public_decision_only(node, tmp_path, monkeypatch):
    status = tmp_path / "status.json"
    monkeypatch.setattr(band_status, "STATUS", status)
    node.sample()
    now = heartbeat.time.time()
    public = dict(state="watching", ts=now - 3, source="2.4", reason="healthy")
    status.write_text(json.dumps(dict(public, network="private", ticket={"secret": "omit"})))
    os.utime(status, (now, now))
    assert node.beat()["adaptive"] == public
    node.sample(seconds=301)
    assert "adaptive" not in node.beat()


def test_rollup_writes_only_heartbeat_and_delta_across_windows(node):
    tasks = {name: interval for interval, name, _ in collect._probes()}
    assert tasks["wifi"] == 10 and tasks["sweep"] == config.PROBE_INTERVAL
    assert node.beat() is None
    node.sample(rssi=-75, tx_mbps=200, tx_packets=100, retries=2, failed=0)
    node.sample(rssi=-76, tx_mbps=100, tx_packets=110, retries=3, failed=1)
    node.sample(rssi=None, tx_mbps=None, tx_packets=150, retries=5, failed=1)
    assert node.db.execute("SELECT COUNT(*) FROM heartbeats").fetchone()[0] == 1
    assert node.db.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 0
    w = node.beat()
    assert w["samples"] == w["connected"] == 3 and w["rssi_samples"] == 2 and w["weak"] == 1
    assert (w["rssi_min"], w["rssi_med"], w["rssi_max"], w["rssi"]) == (-76, -75.5, -75, None)
    assert (w["tx_min"], w["tx_med"], w["tx_max"], w["tx_mbps"]) == (100, 150, 200, None)
    assert (w["tx_packets"], w["retries"], w["failed"]) == (50, 3, 1)
    node.sample(tx_packets=155, retries=5, failed=2)
    w = node.beat()
    assert (w["samples"], w["tx_packets"], w["retries"], w["failed"]) == (1, 5, 0, 1)


def test_event_times_observed_gap_and_same_route_context(node):
    node.sample()
    signals.feed("ping.loss", "192.0.2.1", 25, mono=node.now)
    w = node.sample(ap="AP-0000000002")
    assert w["roams"] == 1 and w["events"][0]["gateway_loss"] == 25
    assert w["events"][0]["gap_s"] is None
    node.iface = None
    node.sample("disconnected")
    w = node.beat()
    assert w["active"] and w["disconnects"] == 1 and w["events"][-1]["gateway_loss"] is None
    node.sample("disconnected")
    node.iface = "wlan0"
    node.sample()
    w = node.beat()
    assert w["reconnects"] == 1 and w["roams"] == w["disconnects"] == 0
    assert w["events"] == [{"kind": "reconnect", "ts": 1700001050.0, "active": True, "gap_s": 20.0,
                            "from": "AP-0000000002", "to": "AP-0000000001", "gateway_loss": None}]


def test_standby_does_not_trigger_alert_or_distort_active_link(node):
    node.iface = "eth0"
    for i in range(18):
        node.sample(rssi=-90, tx_packets=i * 100, retries=i * 300, failed=i * 20)
    node.sample("disconnected")
    node.sample(rssi=-80)
    node.sample("disconnected")
    w = node.sample(rssi=-90, tx_packets=1, retries=1, failed=0)
    assert w["active"] is False and not w["unstable"] and w["disconnects"] == 2
    node.iface = "wlan0"
    node.sample(tx_packets=9999, retries=9999, failed=500)
    w = node.beat()
    assert w["active"] and not w["unstable"] and w["samples"] == 1 and w["rssi_med"] == -50
    assert w["disconnects"] == 0 and w["tx_packets"] is w["retries"] is w["failed"] is None
    assert len(w["events"]) == 4 and not any(e["active"] for e in w["events"])
    assert w["event_totals"] == {"roams": 0, "disconnects": 2, "reconnects": 2}
    assert incidents.open_count(node.db) == 0


@pytest.mark.parametrize("state", ["absent", "unavailable"])
def test_unavailable_adapter_does_not_erase_this_intervals_events(node, state):
    node.sample()
    node.sample("disconnected")
    node.sample(state, iface=None)
    w = node.beat()
    assert w["state"] == state and w["events"][0]["kind"] == "disconnect"
    assert w["event_totals"] == {"roams": 0, "disconnects": 1, "reconnects": 0}
    assert w["disconnects"] == 0


def test_weak_signal_alert_and_missing_measurement_breaks_candidate(node):
    for _ in range(12):
        node.sample(rssi=-81)
    node.sample("unavailable", reason="permission")
    assert signals.probe_errors()["wifi"] == "permission"
    for _ in range(12):
        node.sample(rssi=-81)
    assert incidents.open_count(node.db) == 0 and not signals.probe_errors()
    node.sample(rssi=-81)
    assert incidents.open_count(node.db) == 1


@pytest.mark.parametrize("reason", ["swings", "disconnects", "retries", "failures"])
def test_unstable_link_despite_strong_signal_and_eventual_recovery(node, reason):
    node.sample(tx_packets=500, retries=0, failed=0)
    if reason == "swings":
        for rssi in (-65, -50, -65):
            node.sample(rssi=rssi)
    elif reason == "disconnects":
        for _ in range(2):
            node.sample("disconnected")
            node.sample()
    else:
        node.sample(tx_packets=599, retries=30 if reason == "retries" else 0, failed=5 if reason == "failures" else 0)
        assert not incidents.open_count(node.db)
        node.sample(tx_packets=600, retries=30 if reason == "retries" else 0, failed=5 if reason == "failures" else 0)
    w = node.beat()
    assert w["unstable"] and w["unstable_reasons"] == [reason]
    assert node.db.execute("SELECT signal FROM incidents WHERE transition='open'").fetchall() == [("wifi.unstable",)]
    for _ in range(40):
        node.sample()
    assert not node.beat()["unstable"] and not incidents.open_count(node.db)


def test_counter_reset_unmeasured_gap_and_roam_never_counted(node):
    node.sample(tx_packets=300, retries=60, failed=0)
    node.sample(tx_packets=400, retries=0, failed=30)
    node.sample(ap="AP-0000000002", tx_packets=2000, retries=2000, failed=100)
    node.sample(ap="AP-0000000002", seconds=60, tx_packets=4000, retries=4000, failed=200)
    w = node.beat()
    assert not w["unstable"] and w["retries"] is w["failed"] is w["tx_packets"] is None


def test_disabled_and_stale_are_not_healthy_zeroes(node, monkeypatch):
    node.sample()
    node.now += 60
    w = node.beat()
    assert w["state"] == "unavailable" and w["reason"] == "stale" and w["rssi"] is None
    monkeypatch.setattr(config, "WIFI_ENABLED", False)
    monkeypatch.setattr(adapters, "wifi_probe", Mock(side_effect=AssertionError))
    node.sample()
    assert node.beat() == {"state": "disabled"}


def test_memory_and_timeline_are_bounded(node):
    for i in range(450):
        node.sample(ap=f"AP-{i:010X}")
    w = node.beat()
    assert len(wifi._history) == wifi._history.maxlen
    assert w["roams"] > 12 and len(w["events"]) == 12
    assert w["events"][-1]["to"] == w["ap"]
    assert len(json.dumps(w)) < 4096
