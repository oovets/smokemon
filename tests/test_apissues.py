"""Site-scoped radio evidence and cross-node incident correlation."""

import json
import re
import sqlite3
from collections import deque
from unittest.mock import MagicMock

import pytest

from smokemon import alerts, apissues, config, evidence, hub, hubapi, schema, ship
from smokemon.adapters import linux
from smokemon.probes import wifi

NOW = 100_000
START = NOW - 200
AP = "AP-" + "A" * 20
OTHER = "AP-" + "B" * 20
ADDRESS = "00:11:22:33:44:55"
URL = "http://100.64.0.5:8765/ingest"


def _ack(monkeypatch, key, status=200):
    response = MagicMock()
    response.__enter__.return_value = response
    response.status = status
    response.read.return_value = json.dumps(dict(ok=True, ap_group_key=key)).encode()
    request = MagicMock(return_value=response)
    monkeypatch.setattr(ship.urllib.request, "urlopen", request)
    assert ship._post_body(*config.HUBS[0], b"") == (status == 200)
    return {k.lower(): v for k, v in request.call_args.args[0].header_items()}


def test_per_site_key_keeps_radio_local_aliases_and_excludes_secrets(seed, monkeypatch):
    monkeypatch.setattr(config, "WIFI_ENABLED", True)
    monkeypatch.setattr(linux, "_group_key", None)
    monkeypatch.setattr(linux, "_machine_key", lambda: config.NODE.encode())
    monkeypatch.setattr(linux, "_wireless_stats", lambda _: {"noise_dbm": None})
    link = f"Connected to {ADDRESS} (on wlan0)\n\tSSID: Private cafe\n\tsignal: -84 dBm"
    monkeypatch.setattr(linux, "_iw", lambda *_args, **_kw: (link, None))
    samples = []
    for i, site in enumerate(("Shop", "Shop", "Elsewhere", "")):
        node = f"n{i}"
        seed.heartbeat(node, START, site=site)
        monkeypatch.setattr(config, "NODE", node)
        monkeypatch.setattr(config, "HUBS", [(URL, "smn1_" + str(i) * 64)])
        key = hub._ap_group_key(seed.conn, node, "private-hub-key")
        assert _ack(monkeypatch, key)["x-smokemon-ap-group"] == "1"
        sample = linux._link("wlan0", 0)
        samples.append(sample)
        assert ADDRESS not in repr(sample) and "Private cafe" not in repr(sample)
        if not site:
            assert sample["ap_group"] is None
            continue
        assert linux._ap_group(ADDRESS.upper()) == sample["ap_group"]
        assert linux._ap_group("00:11:22:33:44:77") != sample["ap_group"]
        assert re.fullmatch(r"AP-[A-F0-9]{20}", sample["ap_group"])
        monkeypatch.setattr(wifi, "_history", deque([wifi._Sample(START, sample, True)]))
        wireless = wifi.summary(START - 10, START)
        assert wireless["ap_group"] == sample["ap_group"] and key not in repr(wireless)
        raw = json.dumps({"network": {"iface": "wlan0", "wifi": wireless}})
        incident = evidence.normalize(evidence.incoming("diagnostics_json", raw))
        assert incident["network"]["wifi"]["ap_group"] == sample["ap_group"] and key not in repr(incident)
        wifi._history[-1].active = False
        assert "ap_group" not in wifi.summary(START - 10, START)
        wifi._history[-1].active = True
        wifi._history[-1].event = dict(kind="roam", active=True)
        assert "ap_group" not in wifi.summary(START - 10, START)
    assert samples[0]["ap"] != samples[1]["ap"]
    assert samples[0]["ap_group"] == samples[1]["ap_group"] != samples[2]["ap_group"]


def test_no_key_on_shared_credentials_fanout_or_invalid_ack(monkeypatch):
    monkeypatch.setattr(config, "WIFI_ENABLED", True)
    monkeypatch.setattr(linux, "_group_key", None)
    key = "a" * 64
    single = [(URL, "smn1_" + "b" * 64)]
    monkeypatch.setattr(config, "HUBS", single)
    _ack(monkeypatch, key, status=403)
    assert not linux._ap_group(ADDRESS)
    _ack(monkeypatch, key)
    assert linux._ap_group(ADDRESS)
    assert not linux._ap_group("00:00:00:00:00:00")
    for hubs in (single + [("https://example.net/ingest", "shared")], [(URL, "shared")]):
        monkeypatch.setattr(config, "HUBS", hubs)
        assert "x-smokemon-ap-group" not in _ack(monkeypatch, key)
        assert not linux._ap_group(ADDRESS)
    monkeypatch.setattr(config, "HUBS", single)
    for bad in (None, ADDRESS, "x" * 64, {}, key[:-1]):
        _ack(monkeypatch, bad)
        assert not linux._ap_group(ADDRESS)


def _beat(seed, node, *, ts=START, site="Shop", ap=AP, active=True, route="wlan0", gateway="gw", state="connected"):
    link = dict(iface="wlan0", state=state, active=active, ap="AP-1234567890", ap_group=ap)
    seed.heartbeat(node, ts, site=site, ping_iface=route, ping_gateway=gateway, wifi_json=json.dumps(link))


def _open(seed, node, *, signal="wifi.unstable", start=START, end=None, other_loss=None, entity="wan",
          iface="wlan0", snapshot=None, uid=None, phase="open"):
    uid = uid or node
    path = dict(ping_iface=iface, ping_gateway="gw") if signal.startswith("ping.") else {}
    rows = [dict(uid=uid, ts=start, transition=phase, signal=signal, severity="warn", opened_ts=start,
                 value=20, entity=entity, diagnostics_json=snapshot, **path)]
    if end:
        rows.append(dict(uid=uid, ts=end, transition="close", signal=signal, opened_ts=start, severity="info"))
    schema.insert(seed.conn, "incidents", rows, node=node)
    if other_loss is not None:
        peer = ("ping.loss", "wan") if entity == "gw" else ("ping.gateway_loss", "gw")
        schema.insert(seed.conn, "incident_samples", [dict(uid=uid, ts=start, phase="context", signal=peer[0],
                                                           entity=peer[1], value=other_loss)], node=node)
    seed.conn.commit()


def _rows(seed, now=NOW):
    snapshot = hubapi._snapshot(seed.conn, now, replay=True)
    rows = [hubapi._decorate(i, snapshot) for i in hubapi._selected(seed.conn, 0, now)]
    apissues.annotate(seed.conn, rows, now)
    return {r["uid"]: r for r in rows}


def test_only_overlapping_local_faults_on_distinct_active_wifi_nodes(seed):
    for node in ("b", "c", "a", "healthy", "mem", "wan", "ignored", "wired", "unpaired", "stale"):
        _beat(seed, node)
    _open(seed, "a")
    _open(seed, "a", signal="wifi.rssi", uid="also-a")
    _open(seed, "b", signal="ping.loss", other_loss=10)
    _open(seed, "c", signal="ping.loss_run", entity="gw", other_loss=100)
    _open(seed, "wan", signal="ping.loss", other_loss=0)
    _open(seed, "ignored", signal="ping.loss", entity="gw", other_loss=0)
    _open(seed, "unpaired", signal="ping.loss")
    _open(seed, "wired", signal="ping.loss", iface="eth0", other_loss=10)
    _open(seed, "mem", signal="host.mem")
    _open(seed, "stale", start=START + 121)
    rows = _rows(seed)
    assert {uid for uid, r in rows.items() if "ap_issue" in r} == {"a", "b", "c", "also-a"}
    assert all(r["ap_nodes"] == ["a", "b", "c"] and r["ap_issue"] == AP
               for r in rows.values() if "ap_issue" in r)


@pytest.mark.parametrize("change", [
    {"active": False}, {"active": None}, {"route": "eth0"}, {"route": None}, {"state": "disconnected"},
    {"site": ""}, {"site": "Elsewhere"}, {"site": "unknown"}, {"ap": OTHER}, {"ap": ADDRESS},
    {"ap": "AP-1234567890"}, {"gateway": "other"}, {"ts": START - 400}, {"ts": START + 1},
])
def test_rejects_nonmatching_or_uncertain_observations(seed, change):
    _beat(seed, "a")
    _beat(seed, "b", **change)
    _open(seed, "a")
    _open(seed, "b")
    assert all("ap_issue" not in r and "ap_nodes" not in r for r in _rows(seed).values())


def test_two_weak_receivers_or_a_single_unstable_node_do_not_trigger(seed):
    for n in ("a", "b"):
        _beat(seed, n)
        _open(seed, n, signal="wifi.rssi")
    assert all("ap_issue" not in r for r in _rows(seed).values())
    _open(seed, "a", uid="a2")
    rows = _rows(seed)
    assert rows["b"]["ap_nodes"] == ["a", "b"]
    apissues.annotate(seed.conn, [rows["a"], rows["a2"]], NOW)
    assert "ap_issue" not in rows["a"]


def test_opening_snapshot_beats_previous_association_and_never_uses_future_data(seed):
    snapshot = json.dumps(dict(network=dict(iface="wlan0", wifi=dict(state="connected", ap_group=OTHER))))
    for n in ("a", "b", "c"):
        _beat(seed, n)
    _open(seed, "a", snapshot=snapshot)
    _open(seed, "b")
    _open(seed, "c", snapshot="{}")
    _beat(seed, "b", ts=START + 10, ap=OTHER)
    assert all("ap_issue" not in r for r in _rows(seed).values())
    _open(seed, "b", uid="b2", start=START + 20)
    assert _rows(seed)["a"]["ap_nodes"] == ["a", "b"]
    assert "ap_issue" not in _rows(seed, START + 5)["a"]


def test_closed_intervals_must_overlap(seed):
    for n in ("a", "b", "c"):
        _beat(seed, n)
    _open(seed, "a", end=START + 20)
    _open(seed, "b", start=START + 10, end=START + 90)
    _open(seed, "c", start=START + 40, end=START + 100)
    rows = _rows(seed)
    assert rows["a"]["ap_nodes"] == ["a", "b"]
    assert "ap_issue" not in rows["c"]


@pytest.mark.parametrize("marker", ["ping.gateway_filtered", "ping.gateway_unverified"])
def test_filtered_gateway_and_old_generation_cannot_establish_radio_faults(seed, marker):
    for node in ("a", "ignored", "replaced"):
        _beat(seed, node)
    _open(seed, "a")
    _open(seed, "ignored", signal="ping.loss", other_loss=100)
    _open(seed, "replaced")
    schema.insert(seed.conn, "incident_samples", [dict(uid="ignored", ts=START, phase="context",
                                                        signal=marker, entity="gw", value=1)],
                  node="ignored")
    seed.conn.execute("UPDATE heartbeats SET generation='other' WHERE node='replaced'")
    rows = _rows(seed)
    assert "ap_issue" not in rows["a"]
    # Verify the generation test independent of the dashboard's unknown-state check.
    rows["replaced"]["state"] = "ongoing"
    apissues.annotate(seed.conn, rows.values(), NOW)
    assert all("ap_issue" not in r for r in rows.values())


@pytest.mark.parametrize("extra", ["generation TEXT", "diagnostics_json TEXT"])
def test_legacy_read_only_database(extra):
    db = sqlite3.connect(":memory:")
    try:
        db.execute(f"CREATE TABLE incidents (ping_iface TEXT, ping_gateway TEXT, {extra})")
        db.execute("PRAGMA query_only=ON")
        rows = [dict(node=n, signal="wifi.unstable", state="ongoing", site="Shop", opened_ts=START)
                for n in ("a", "b")]
        apissues.annotate(db, rows, NOW)
        assert not any("ap_issue" in r for r in rows)
    finally:
        db.close()


def test_reopen_uses_its_own_radio_and_onset_in_dashboard_and_alerts(seed):
    _beat(seed, "a", ap=OTHER)
    _open(seed, "a", end=START + 15)
    _beat(seed, "a", ts=START + 140, ap=AP)
    _open(seed, "a", start=START + 150, phase="reopen")
    _beat(seed, "b", ts=START + 145)
    _open(seed, "b", start=START + 165, signal="ping.loss", other_loss=20)
    problems = hubapi.overview(seed.conn, NOW)["problems"]
    assert len(problems) == 1 and problems[0]["ap_issue"] == AP
    assert problems[0]["nodes"] == ["a", "b"]
    firing = hubapi.open_incident_alerts(seed.conn, NOW)
    assert firing["a"]["ap_since"] == START + 150
    groups = alerts.firing_groups(list(firing.values()))
    assert len(groups) == 1 and groups[0]["nodes"] == ["a", "b"]


def test_bulk_query_count_does_not_scale_per_incident(seed):
    for i in range(250):
        _beat(seed, f"node-{i}")
        _open(seed, f"node-{i}")
    rows = list(_rows(seed).values())
    queries = []
    seed.conn.set_trace_callback(queries.append)
    try:
        apissues.annotate(seed.conn, rows, NOW)
    finally:
        seed.conn.set_trace_callback(None)
    assert len(queries) <= 4 and len(rows[0]["ap_nodes"]) == 250
