"""Exercise late, lost and missing outcomes all the way to the hub."""

import sqlite3

import pytest

from smokemon import (
    baseline,
    config,
    detect,
    heartbeat,
    hub,
    hubapi,
    incidents,
    ping_path,
    query,
    schema,
    ship,
    signals,
)
from smokemon.probes import ping


@pytest.fixture
def agent(node_db, monkeypatch):
    signals.reset()
    detect.reset()
    baseline.reset()
    detect.reload_rules("")
    monkeypatch.setattr(heartbeat, "_last_beat", 0)
    monkeypatch.setattr(heartbeat, "_last_drops", 0)
    monkeypatch.setattr(ping, "_path", ping_path.Path(None, None, ()))
    monkeypatch.setattr(ping, "_path_since", 0)
    monkeypatch.setattr(incidents, "_ping_path", ())
    monkeypatch.setattr(config, "PING_TIMEOUT_MS", 500)
    monkeypatch.setattr(config, "PING_LATE_MS", 50)
    monkeypatch.setattr(config, "HEARTBEAT_INTERVAL", 300)
    incidents.ensure_table(node_db)
    ship.init_state(node_db)
    baseline.load(node_db)
    yield node_db
    signals.reset()
    detect.reset()
    baseline.reset()
    detect.reload_rules("")


def test_35_percent_late_no_loss_then_ethernet_recovery(agent, hub_conn, monkeypatch):
    target, gw = "1.1.1.1", "192.168.1.1"
    path = ping_path.Path("wlan0", gw, (target, gw))
    monkeypatch.setattr(ping_path, "resolve", lambda: path)
    _now = 1000
    monkeypatch.setattr(ping.time, "monotonic", lambda: _now)
    monkeypatch.setattr(ping.time, "time", lambda: _now)
    results = {target: [3] * 13 + [51, 65, 70, 80, 90, 150, 291], gw: [1] * 20}
    monkeypatch.setattr(ping, "_run_fping", lambda: results)
    for _now in (1000, 1010, 1020):
        ping.collect(agent)
    heartbeat.collect(agent)
    assert agent.execute("SELECT signal FROM incidents").fetchall() == [("ping.late",)]
    node, = agent.execute("SELECT node FROM heartbeats").fetchone()
    h = query.latest_heartbeat(agent, node)
    assert h["ping_loss_pct"] == h["ping_gateway_loss_pct"] == h["ping_gateway_late_pct"] == 0
    assert h["ping_late_pct"] == 35 and h["ping_rtt_ms"] == 3
    assert h["ping_iface"] == "wlan0" and h["ping_gateway"] == gw
    _now = 1030
    ping.collect(agent)
    path = path._replace(iface="eth0")
    results[target] = [50.0] * 20
    for _now in (1040, 1050, 1070, 1100):
        ping.collect(agent)
    heartbeat.collect(agent)
    h = query.latest_heartbeat(agent, node)
    assert h["ping_iface"] == "eth0" and h["ping_late_pct"] == 0 and h["ping_rtt_ms"] == 50
    assert h["open_incidents"] == 0 and h["ping_timeout_ms"] == 500 and h["ping_late_ms"] == 50

    tables, _ = ship.gather(agent, "test")
    for name, table in tables.items():
        hub._insert_std(hub_conn, name, node, table["columns"], table["rows"])
    uid = hub_conn.execute("SELECT uid FROM incidents LIMIT 1").fetchone()[0]
    detail = hubapi.incident_detail(hub_conn, uid, now=1101)
    assert detail["state"] == "closed" and detail["ping_iface"] == "wlan0"
    assert [(t["transition"], t["ping_iface"], t["value"]) for t in detail["transitions"]] == [
        ("open", "wlan0", 35), ("close", "eth0", 0)]
    assert "late" in detail["finding"].lower()
    assert any(p["signal"] == "ping.loss" and p["entity"] == target and p["value"] == 0
               for p in detail["context"])
    trends = hubapi.trends(hub_conn, node, hours=1, now=1101)
    assert trends["points"][-1]["late"] == 17.5 and trends["points"][-1]["loss"] == 0


def test_reopen_preserves_interface_on_each_transition(agent, monkeypatch):
    now = 1
    monkeypatch.setattr(signals.time, "monotonic", lambda: now)
    for now, value, iface in [(1, 25, "wlan0"), (22, 25, "wlan0"),
                              (32, 0, "wlan0"), (93, 0, "wlan0"), (103, 30, "eth0")]:
        incidents.set_ping_path(iface, "192.168.1.1", 500, 50)
        incidents.evaluate(agent, "ping.loss", "1.1.1.1", value, now)
    i, = query.load_incidents(agent, 0, 120)
    assert i["ping_iface"] == "eth0"
    assert [(x["ping_iface"], x["value"]) for x in i["transitions"]] == [
        ("wlan0", 25), ("wlan0", 0), ("eth0", 30)]


def test_legacy_rows_have_unknown_deadline_and_late_fields(monkeypatch):
    db = sqlite3.connect(":memory:")
    try:
        with monkeypatch.context() as legacy:
            for name in ("incidents", "heartbeats"):
                legacy.setitem(schema._BODY, name, schema._BODY[name].split(", ping_iface TEXT")[0]
                               .split(", ping_late_pct REAL")[0])
            schema.init_hub(db)
        hub._insert_std(db, "heartbeats", "old", ["id", "ts", "ping_loss_pct"], [[1, 100, 25]])
        hub._insert_std(db, "incidents", "old", ["id", "ts", "uid", "signal", "transition", "value"],
                        [[1, 100, "legacy", "ping.loss", "open", 25]])
        db.commit()
        for _ in range(2):
            assert hubapi.trends(db, "old", 1, now=101)["points"][0]["late"] is None
            detail = hubapi.incident_detail(db, "legacy", now=101)
            assert detail["ping_iface"] is None and detail["ping_timeout_ms"] is None
            assert detail["transitions"][0]["value"] == 25
            schema.init_hub(db)
    finally:
        db.close()
