"""Radio quality, path attribution, offline delivery and coverage on the hub."""

import json
import sqlite3
from contextlib import closing

import pytest

from smokemon import hub, schema, wifiapi

NOW = 4_000_000


def link(**kwargs):
    return json.dumps(dict(
        state="connected", iface="wlan0", active=True, ap="AP-AABBCCDDEE", freq_mhz=5180,
        rssi=-56, rssi_min=-60, rssi_med=-55, rssi_max=-50, tx_mbps=700, tx_min=200,
        tx_med=400, tx_max=850, samples=30, connected=30, weak=0, rssi_samples=30,
        disconnects=0, reconnects=0, roams=0,
    ) | kwargs)


def test_wifi_additive_upgrade_and_replay(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as db:
        with monkeypatch.context() as legacy:
            legacy.setitem(schema._BODY, "heartbeats", schema._BODY["heartbeats"].replace(", wifi_json TEXT", ""))
            schema.init_hub(db)
        cols = ["id", "ts", "interval_s", "ping_iface"]
        hub._insert_std(db, "heartbeats", "old", cols, [[1, NOW - 10, 300, "wlan0"]])
        db.commit()
        assert wifiapi.overview(db, NOW)["nodes"][0]["quality"] == "unknown"
        assert wifiapi.history(db, "old", now=NOW)["totals"]["windows"] == 0
        schema.init_hub(db)
        schema.init_hub(db)
        # Backfilled after an outage, newest received first.
        batch = [[3, NOW, 300, "wlan0", link()], [2, NOW - 300, 300, None, link(
            active=True, state="disconnected", disconnects=1, rssi=None, rssi_med=None)]]
        for n in (2, 0):
            assert hub._insert_std(db, "heartbeats", "field", [*cols, "wifi_json"], batch) == n
        db.commit()
        data = wifiapi.overview(db, NOW)
        assert data["sites"][0]["bad_pct"] == 50
        assert data["nodes"][0]["node"] == "field" and data["nodes"][0]["quality"] == "good"
        assert wifiapi.history(db, "field", now=NOW)["totals"]["disconnects"] == 1
        assert wifiapi.history(db, "missing", now=NOW) is None


def test_rank_observed_active_wifi_only(seed, hub_conn):
    for i, raw in enumerate((link(weak=10, rssi_med=-81), link(unstable=True), link())):
        seed.heartbeat("till", NOW - 300 * i, site="South", ping_iface="wlan0", wifi_json=raw)
    seed.heartbeat("door", NOW - 22, site="South", ping_iface="wlan0", wifi_json=link(roams=1))
    seed.heartbeat("north", NOW, site="North", ping_iface="wlan0", wifi_json=link(disconnects=3))
    seed.heartbeat("backup", NOW, site="North", ping_iface="eth0", ping_gateway_loss_pct=88,
                   wifi_json=link(rssi=-90, active=False))
    seed.heartbeat("old", NOW - 86401, ping_iface="wlan0", wifi_json=link())
    seed.heartbeat("offline", NOW - 1800, ping_iface="wlan0", wifi_json=link(active=True, rssi_med=None))
    seed.heartbeat("unsupported", NOW, ping_iface="wlan0", wifi_json=link(state="unavailable", rssi_samples=0))
    seed.heartbeat("unmeasured", NOW, ping_iface="eth0", wifi_json='{"state":"absent"}')
    seed.heartbeat("future", NOW + 100, ping_iface="wlan0", wifi_json=link())
    fleet = wifiapi.overview(hub_conn, NOW)
    assert [s["site"] for s in fleet["sites"]] == ["North", "South"]
    assert fleet["sites"][0]["bad_pct"] == 100
    assert fleet["sites"][1] == dict(site="South", nodes=2, windows=4, weak_pct=8.3, bad_pct=50,
                                     disconnects=0, roams=1)
    rows = {r["node"]: r for r in fleet["nodes"]}
    assert rows["old"]["quality"] == rows["offline"]["quality"] == rows["future"]["quality"] == "unknown"
    assert rows["unsupported"]["quality"] == "unknown"
    assert rows["unmeasured"]["mode"] == "ethernet"
    assert rows["backup"]["mode"] == "standby" and rows["backup"]["rssi"] == -90
    assert rows["backup"]["gateway_loss"] is None
    assert rows["till"]["band"] == "5 GHz"


@pytest.mark.parametrize("changes,gw,external,quality,reason", [
    ({"rssi": -82}, 50, 50, "poor", "reception"),
    ({"rssi": -70}, 0, 0, "fair", "margin"),
    ({"unstable": True, "unstable_reasons": ["retries"]}, 0, 0, "poor", "retries"),
    ({"unstable": True, "unstable_reasons": ["swings"]}, 0, 0, "poor", "Unstable"),
    ({"state": "disconnected", "rssi": None}, None, None, "poor", "disconnected"),
    ({}, 12, 12, "poor", "local network"),
    ({}, 100, 0, "good", "limit ping"),
    ({}, 0, 15, "good", "upstream"),
    ({}, None, 15, "good", "unclear"),
    ({"state": "disabled"}, None, None, "unknown", "disabled"),
])
def test_diagnostics(seed, hub_conn, changes, gw, external, quality, reason):
    seed.heartbeat("shelf", NOW, ping_iface="wlan0", ping_gateway_loss_pct=gw,
                   ping_loss_pct=external, wifi_json=link(**changes))
    row, = wifiapi.overview(hub_conn, NOW)["nodes"]
    assert row["quality"] == quality
    assert reason in row["diagnosis"]


@pytest.mark.parametrize("state,reason", [
    ("restored", "worse"), ("returning", "preferred"), ("returned", "preferred"),
    ("fallback", "preferred"), ("fallback", "worse"),
])
def test_adaptive_decision_exposes_only_public_fields(seed, hub_conn, state, reason):
    decision = dict(state=state, reason=reason, ts=NOW - 30, source="2.4", target="5", until=NOW + 3600,
                    before=dict(loss=0, rtt=18, failures=0.1), after=dict(loss=2, rtt=17.5, failures=1.35))
    payload = dict(decision, ticket="secret", after=dict(decision["after"], ssid="secret"))
    seed.heartbeat("till", NOW, ping_iface="wlan0", wifi_json=link(adaptive=payload))
    row, = wifiapi.overview(hub_conn, NOW)["nodes"]
    assert row["adaptive"] == decision
    data = wifiapi.history(hub_conn, "till", now=NOW)
    assert data["row"]["adaptive"] == decision
    assert "secret" not in json.dumps(data)


@pytest.mark.parametrize("bad", [
    None, [], {}, {"state": ["kept"], "ts": NOW, "reason": "improved"},
    {"state": "blocked", "ts": NOW, "reason": "secret"},
    {"state": "trial", "ts": True, "reason": "degraded"},
])
def test_invalid_or_missing_adaptive_report_preserves_link(seed, hub_conn, bad):
    seed.heartbeat("door", NOW, ping_iface="wlan0", wifi_json=link(adaptive=bad))
    row, = wifiapi.overview(hub_conn, NOW)["nodes"]
    assert "adaptive" not in row and row["band"] == "5 GHz"


def test_adaptive_optional_values_are_individually_checked(seed, hub_conn):
    valid = dict(state="trial", ts=NOW, reason="degraded", source="5")
    malformed = dict(valid, until=NOW - 1, target="secret", before=dict(loss=110, rtt=-1, failures=True),
                     after=dict(loss=0, failures=float("inf"), rtt="secret"))
    seed.heartbeat("till", NOW, ping_iface="wlan0", wifi_json=link(adaptive=malformed))
    row, = wifiapi.overview(hub_conn, NOW)["nodes"]
    assert row["adaptive"] == dict(valid, after={"loss": 0})


def test_roaming_history_has_gaps_and_keeps_paths_separate(seed, hub_conn):
    events = [
        {"ts": NOW - 620, "kind": "roam", "from": "AP-123ABC4567", "to": "AP-123ABC4568", "gateway_loss": 20},
        {"ts": NOW - 615, "kind": "disconnect", "from": "AP-123ABC4568"},
        {"ts": NOW - 605, "kind": "reconnect", "to": "AP-123ABC4568", "gap_s": 10},
    ]
    seed.heartbeat("till", NOW - 601, ping_iface="wlan0", ping_gateway_loss_pct=0, ping_loss_pct=3,
                   wifi_json=link(roams=1, reconnects=1, disconnects=1, weak=10, events=events))
    seed.heartbeat("till", NOW - 2, ping_iface="eth0", ping_gateway_loss_pct=55, ping_loss_pct=80,
                   wifi_json=link(rssi_min=-90, rssi_med=-80, tx_med=60, weak=20, active=False))
    day = wifiapi.history(hub_conn, "till", now=NOW)
    assert len(day["points"]) == 288 and day["bucket_s"] == 300
    old, gap, last = day["points"][-3:]
    assert old["internet_loss"] == 3 and old["gateway_loss"] == 0
    assert gap["windows"] == 0 and gap["rssi_med"] is None and gap["tx_med"] is None
    assert last["internet_loss"] is None and last["gateway_loss"] is None and last["rssi_med"] == -80
    assert day["totals"] == dict(disconnects=1, reconnects=1, roams=1, weak_pct=50, windows=2)
    assert day["events"][0]["gap_s"] == 10 and day["events"][-1]["gateway_loss"] == 20
    assert day["events"][1]["gateway_loss"] is None
    for hours, size in ((168, 168), (720, 180)):
        data = wifiapi.history(hub_conn, "till", hours, NOW)
        assert len(data["points"]) == size
        p = data["points"][-1]
        assert p["rssi_min"] == -90 and p["rssi_med"] == -67.5 and p["rssi_max"] == -50
        assert p["tx_med"] == 230 and p["gateway_loss"] == 0 and p["internet_loss"] == 3


def test_router_signal_does_not_import_wan_loss_or_rank(seed, hub_conn):
    seed.heartbeat("ap", NOW, ping_iface="eth0", ping_loss_pct=100, router_json=json.dumps({
        "wifi_clients": 14, "wifi_measured": 11, "wifi_weak": 3,
        "wifi_rssi_dbm": -63, "wifi_rssi_min_dbm": -80}))
    row = wifiapi.overview(hub_conn, NOW)
    assert row["sites"] == []
    r, = row["nodes"]
    assert (r["mode"], r["rssi"], r["rssi_min"], r["measured"], r["weak"]) == ("router", -63, -80, 11, 3)
    data = wifiapi.history(hub_conn, "ap", now=NOW)
    last = data["points"][-1]
    assert last["rssi_med"] == -63 and last["tx_med"] is None and last["internet_loss"] is None
    assert data["totals"]["weak_pct"] == 27.3


def test_history_limits_events_and_ignores_malformed_values(seed, hub_conn):
    for i in range(120):
        seed.heartbeat("a", NOW - i, wifi_json=link(events=[{"ts": NOW - i, "from": "secret", "kind": "roam"}]))
    seed.heartbeat("b", NOW, wifi_json="{bad")
    seed.heartbeat("c", NOW, wifi_json=link(state=[], rssi={}, ap="secret", tx_med="fast", freq_mhz=-900))
    data = wifiapi.history(hub_conn, "a", now=NOW)
    assert len(data["events"]) == 100 and data["events"][-1]["ts"] == NOW - 99
    assert "secret" not in json.dumps(data)
    assert "secret" not in json.dumps(wifiapi.overview(hub_conn, NOW), allow_nan=False)


def test_changed_route_cannot_promote_old_samples_or_hide_observed_events(seed, hub_conn):
    seed.heartbeat("swap", NOW - 310, ping_iface="wlan0", ping_loss_pct=75,
                   wifi_json=link(active=False, rssi_med=-83))
    assert wifiapi.overview(hub_conn, NOW)["nodes"][0]["mode"] == "unknown"
    seed.heartbeat("swap", NOW, ping_iface="eth0", wifi_json=link(
        state="absent", active=None, events=[{"ts": NOW-30, "kind": "disconnect", "active": True}],
        event_totals={"disconnects": 2, "reconnects": 1, "roams": 0}))
    assert wifiapi.overview(hub_conn, NOW)["sites"] == []
    data = wifiapi.history(hub_conn, "swap", now=NOW)
    assert data["points"][-2]["internet_loss"] is None
    assert data["totals"]["disconnects"] == 2 and data["events"][0]["active"]


def test_rank_includes_joint_loss_and_valid_samples_before_a_timeout(seed, hub_conn):
    seed.heartbeat("a", NOW, ping_iface="wlan0", ping_gateway_loss_pct=20, ping_loss_pct=20,
                   wifi_json=link(rssi=-57))
    seed.heartbeat("b", NOW, ping_iface="wlan0", ping_gateway_loss_pct=0, ping_loss_pct=20,
                   wifi_json=link(rssi=-57))
    seed.heartbeat("c", NOW, ping_iface="wlan0", wifi_json=link(
        state="unavailable", reason="timeout", rssi=None, rssi_med=-82, rssi_samples=29, weak=26))
    a, c, b = wifiapi.overview(hub_conn, NOW)["sites"]
    assert a["site"] == "a" and c["site"] == "c" and a["bad_pct"] == c["bad_pct"] == 100
    assert b["site"] == "b" and b["bad_pct"] == 0
    history = wifiapi.history(hub_conn, "c", now=NOW)
    assert history["row"]["quality"] == "unknown" and history["totals"]["weak_pct"] == 89.7
    assert history["points"][-1]["rssi_med"] == -82
