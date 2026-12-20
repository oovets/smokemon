"""Router summaries share the standard heartbeat transport and roster."""

import json
import shutil
import sqlite3
import subprocess
from contextlib import closing

import pytest

from smokemon import hub, hubapi, query, schema


def test_router_on_an_existing_hub(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as db:
        # Keep the existing roster and triggers in place during the additive upgrade.
        with monkeypatch.context() as legacy:
            legacy.setitem(schema._BODY, "heartbeats", schema._BODY["heartbeats"].replace(", router_json TEXT", ""))
            schema.init_hub(db)
        old_columns = ["id", "ts", "interval_s", "cpu_pct"]
        hub._insert_std(db, "heartbeats", "pi", old_columns, [[1, 100, 60, 3]])
        db.commit()
        assert "router_json" not in hubapi.fleet(db, now=101)[0]["heartbeat"]
        schema.init_hub(db)
        schema.init_hub(db)
        hub._insert_std(db, "heartbeats", "pi", old_columns, [[2, 160, 60, 4]])
        sample = json.dumps({"wan_up": True, "radio_temp_c": 49, "wifi_clients": 0})
        hub._insert_std(db, "heartbeats", "openwrt", [*old_columns, "router_json"],
                        [[2, 160, 60, 11, sample], [1, 100, 60, 5, "{}"]])
        db.commit()
        fleet = hubapi.fleet(db, now=161)
        assert hubapi.overview(db, now=161)["fleet"] == fleet
        latest = {row["node"]: row["heartbeat"] for row in fleet}
        assert latest["openwrt"]["router_json"] == sample
        assert latest["openwrt"]["temp_c"] is None
        assert latest["pi"]["cpu_pct"] == 4 and latest["pi"]["router_json"] is None
        assert query.latest_heartbeat(db, "pi", until=101)["cpu_pct"] == 3


def test_router_card_escapes_text_and_handles_partial_reports(seed):
    node = shutil.which("node")
    if not node:
        pytest.skip("Rendering this dashboard regression requires Node.js")
    sample = {"model": "<img>", "os_release": "OpenWrt", "wan_up": False, "lan_up": True,
              "wan_rx_bps": 0, "lan_tx_bps": 2100000, "dns_ok": False, "wifi_clients": 0,
              "wifi_rssi_dbm": None, "radio_temp_c": 49, "conntrack_count": 32, "conntrack_max": 4096}
    seed.heartbeat("openwrt", 100, router_json=json.dumps(sample), cpu_pct=0)
    seed.heartbeat("pi", 100, temp_c=48)
    seed.heartbeat("partial", 100, router_json="{", temp_c=42)
    seed.heartbeat("empty", 100, router_json='{"model":" ", "wifi_clients":""}', temp_c=41)
    fleet = hubapi.fleet(seed.conn, now=101)
    script = hubapi.dashboard_html().split("<script>", 1)[1].split("function renderFleet()", 1)[0]
    script += """
    const rows = JSON.parse(require("fs").readFileSync(0, "utf8"));
    console.log(JSON.stringify(Object.fromEntries(rows.map(n => [n.node, nodeTile(n)]))));
    """
    cards = json.loads(subprocess.check_output([node, "-e", script], input=json.dumps(fleet), text=True, timeout=10))
    card = cards["openwrt"]
    for label in ("&lt;img&gt;", "WAN down", "LAN up", "RX 0 b/s", "TX 2.1 Mb/s", "DNS failed",
                  "Wi-Fi 0 clients", "Wi-Fi radio 49°C", "Conntrack 32 / 4096", "CPU 0%"):
        assert label in card
    for absent in ("<img>", "Temp 49", "RSSI", "undefined", "null", "NaN"):
        assert absent not in card
    for name, temperature in (("pi", 48), ("partial", 42), ("empty", 41)):
        assert f"Temp {temperature}°C" in cards[name]
