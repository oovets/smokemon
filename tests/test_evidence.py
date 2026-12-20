"""Exercise bounded telemetry from node capture to replay on an upgraded hub."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from smokemon import config, evidence, hub, hubapi, schema
from smokemon.probes import diagnostics, hardware


def test_heat_capture_is_optional_and_limited_to_transitions(monkeypatch):
    action = SimpleNamespace(signal="host.temp", entity="cpu", ping_path=None)
    sensors = Mock(return_value={"gpu_temp_c": 78, "fans": [{"name": "board", "rpm": 1900}]})
    procs = Mock(return_value={"processes": {"rows": [{"name": "app", "pid": 42, "cpu_pct": 121}]}})
    monkeypatch.setattr(config, "HARDWARE_ENABLED", True)
    monkeypatch.setattr(hardware, "snapshot", sensors)
    monkeypatch.setattr(diagnostics, "capture", procs)
    for event in ("open", "reopen", "close"):
        saved = evidence.normalize(evidence.capture(action, event))
        assert saved["hardware"]["fans"][0]["rpm"] == 1900
        assert saved["processes"]["rows"][0]["cpu_pct"] == 121
    for event in ("update", "stale", "persistent"):
        assert evidence.capture(action, event) is None
    assert procs.call_count == sensors.call_count == 3
    assert json.loads(evidence.heartbeat()) == {"gpu_temp_c": 78}
    sensors.side_effect = OSError()
    assert "processes" in json.loads(evidence.capture(action, "open"))
    monkeypatch.setattr(config, "HARDWARE_ENABLED", False)
    assert evidence.heartbeat() is None
    assert sensors.call_count == 5


def test_filter_before_storage_and_preserve_older_heartbeats(hub_conn):
    cols = ["id", "hardware_json", "ts", "interval_s"]
    rows = [[1, '{"gpu_pct":0,"env":"secret"}', 100, 300],
            [2, '{"cpu_mhz":1400,"bad":"' + "x" * 4100 + '"}', 200, 300],
            [3, "broken", 300, 300], [4, {"cpu_mhz": 42}, 400, 300]]
    assert hub._insert_std(hub_conn, "heartbeats", "a", cols, rows) == 4
    hub._insert_std(hub_conn, "heartbeats", "a", ["ts", "interval_s", "id"], [[500, 300, 5]])
    assert hub_conn.execute("SELECT hardware_json FROM heartbeats ORDER BY ts").fetchall() == [
        ('{"gpu_pct":0}',), (None,), (None,), (None,), (None,)]
    hub._insert_std(hub_conn, "incidents", "a", ["id", "ts", "signal", "transition", "uid", "opened_ts"],
                    [[1, 200, "host.mem", "open", "legacy", 200]])
    assert hubapi.incident_detail(hub_conn, "legacy", 501)["diagnostics"] == []


@pytest.mark.parametrize("reopen", [True, False])
def test_wifi_evidence_is_tied_to_its_own_onset(hub_conn, reopen):
    schema.insert(hub_conn, "heartbeats", [dict(ts=100, interval_s=300)], node="a")
    cols = ["id", "ts", "signal", "transition", "uid", "opened_ts", "entity", "severity", "diagnostics_json"]
    first = {"network": {"iface": "wlan0", "wifi": {"rssi": -83, "state": "connected", "secret": "secret"},
                         "retrans_delta": 8}, "argv": "secret"}
    rows = [[i, ts, "ping.loss", phase, "loss01", 100, "wan", "warn", json.dumps(data)]
            for i, ts, phase, data in [(1, 100, "open", first), (2, 200, "close", {"network": {"retrans_delta": 0}})]]
    if reopen:
        rows.append([3, 300, "ping.loss", "reopen", "loss01", 100, "wan", "warn", "{}"])
    assert hub._insert_std(hub_conn, "incidents", "a", cols, rows) == len(rows)
    assert hub._insert_std(hub_conn, "incidents", "a", cols, rows) == 0
    assert "secret" not in str(hub_conn.execute("SELECT diagnostics_json FROM incidents").fetchall())
    schema.insert(hub_conn, "incident_samples", [
        dict(ts=100, uid="loss01", signal="ping.gateway_loss", entity="gw", value=40, phase="context"),
        dict(ts=200, uid="loss01", signal="ping.loss", entity="wan", value=0, phase="post")], node="a")
    early = hubapi.incident_detail(hub_conn, "loss01", 150, replay=True)
    assert "Weak Wi-Fi" in early["finding"]
    assert [s["transition"] for s in early["diagnostics"]] == ["open"]
    assert early["phases"]["post"] == []
    final = hubapi.incident_detail(hub_conn, "loss01", 301)
    assert ("Weak Wi-Fi" in final["finding"]) == (not reopen)
    assert [s["network"]["retrans_delta"] for s in final["diagnostics"]] == [0, 8]
