"""Alerts API, the richer problem members, and the dashboard's pure helpers (run under Node)."""

import re
import time
from pathlib import Path

from dashboard_js import run_module

from smokemon import alerts, config, hubapi, triage

# ---------- /api/alerts ----------


def _track(conn, now):
    active = alerts.evaluate(conn, now, include_health=True)
    alerts.persist(conn, active, [], set(), now)
    conn.commit()


def test_alerts_view_never_exposes_the_notify_url(hub_conn, seed, monkeypatch):
    now = time.time()
    seed.heartbeat("pi", now - 30, interval_s=60)
    seed.incident("pi", "uid-1", opened_ts=now - 600, severity="error")
    _track(hub_conn, now)
    secret = "https://ntfy.sh/very-secret-topic"
    monkeypatch.setattr(config, "NOTIFY_URL", secret)
    view = hubapi.alerts_view(hub_conn, now)
    assert view["destination"] == {"kind": "ntfy", "host": "ntfy.sh"}
    assert "very-secret-topic" not in repr(view)
    [row] = [r for r in view["alerts"] if r["key"] == "uid-1"]
    assert row["status"] == "unsent" and row["node"] == "pi"


def test_alert_status_without_destination_is_tracked_and_held_when_acknowledged(hub_conn, seed, monkeypatch):
    now = time.time()
    monkeypatch.setattr(config, "NOTIFY_URL", "")
    seed.heartbeat("pi", now - 30, interval_s=60)
    seed.incident("pi", "uid-1", opened_ts=now - 600, severity="error")
    _track(hub_conn, now)
    view = hubapi.alerts_view(hub_conn, now)
    assert view["destination"] == {"kind": None, "host": None}
    assert {r["key"]: r["status"] for r in view["alerts"]}["uid-1"] == "tracked"
    assert triage.enabled(hub_conn)
    triage.record(hub_conn, {"action": "ack", "uid": "uid-1", "note": ""}, now)
    hub_conn.commit()
    assert {r["key"]: r["status"] for r in hubapi.alerts_view(hub_conn, now)["alerts"]}["uid-1"] == "held"


def test_problem_members_carry_onset_and_worst(hub_conn, seed):
    now = time.time()
    seed.heartbeat("pi", now - 30, interval_s=60)
    seed.incident("pi", "a", signal="ping.rtt_med", opened_ts=now - 900, worst_value=27.6)
    seed.incident("pi", "b", signal="ping.loss", opened_ts=now - 300, severity="error", worst_value=50)
    members = [m for p in hubapi.overview(hub_conn, now)["problems"] for m in p["members"]]
    assert members
    for m in members:
        assert {"opened_ts", "severity", "state", "worst_value", "unit", "baseline"} <= set(m)


# ---------- pure helpers in the modules ----------


def test_palette_filters_on_every_word():
    out = run_module("""
    import { filterItems } from "@/js/palette.mjs";
    const items = [{group: "Nodes", label: "pi-a", hint: "Stockholm"}, {group: "Nodes", label: "pi-b", hint: "Lund"},
                   {group: "Tabs", label: "Overview", hint: "#overview"}];
    console.log(JSON.stringify([filterItems(items, "pi stock").map(i => i.label), filterItems(items, "").length,
                                filterItems(items, "tabs").map(i => i.label)]));
    """, None)
    assert out == [["pi-a"], 3, ["Overview"]]


def test_hub_trust_levels():
    out = run_module("""
    import { hubTrust } from "@/js/trust.mjs";
    const live = {node: "a", liveness: "live", coverage: "ok"};
    const o = {orphan_samples: 0};
    console.log(JSON.stringify([
      hubTrust(o, [live], ""), hubTrust({orphan_samples: 2}, [live], ""),
      hubTrust(o, [live, {node: "b", liveness: "stale", coverage: "ok", age_s: 1200}], ""),
      hubTrust(o, [{node: "b", liveness: "dead", age_s: 9000}], ""), hubTrust(o, [live], "Could not refresh"),
    ].map(t => [t.level, t.reasons.length])));
    """, None)
    assert out == [["complete", 0], ["partial", 1], ["partial", 1], ["blind", 1], ["blind", 1]]


def test_inventory_marks_recent_changes_first():
    out = run_module("""
    import { inventoryRows } from "@/js/node.mjs";
    const now = 100 * 86400;
    console.log(JSON.stringify(inventoryRows({os: {value: "Debian", ts: now - 30 * 86400},
      kernel: {value: "6.6.62", ts: now - 3600}}, now)));
    """, None)
    assert [(r["key"], r["recent"]) for r in out] == [("kernel", True), ("os", False)]


def test_summaries_escape_nothing_and_link_back():
    out = run_module("""
    globalThis.location = {origin: "http://hub:8765", pathname: "/"};
    import("@/js/share.mjs").then(({ problemSummary, incidentSummary }) => {
      const p = {uid: "u1", state: "ongoing", severity: "crit", finding: "Gateway <down>", step: "Check the line.",
        site: "Lab", nodes: ["pi"], start: 0, members: [{node: "pi", signal: "ping.loss", entity: "wan", worst_value: 50, unit: "%", acknowledged: true}]};
      const i = {uid: "u1", severity: "warn", signal: "ping.rtt_med", entity: "1.1.1.1", node: "pi", state: "ongoing",
        opened_ts: 0, worst_value: 27.6, unit: "ms", threshold: 20, baseline: 10, notes: []};
      console.log(JSON.stringify([problemSummary(p, true), problemSummary(p, false), incidentSummary(i, true)]));
    });
    """, None)
    md, text, inc = out
    assert "**CRIT · Gateway <down>**" in md and "`ping.loss`" in md and "acknowledged" in md
    assert "**" not in text and "Check first: Check the line." in text
    assert md.rstrip().endswith("http://hub:8765/#incident=u1")
    assert "Worst 27.6ms · trigger 20ms · baseline 10ms" in inc


def test_plot_draws_the_typical_range_only_when_the_spread_is_known():
    base = {"signal": "ping.rtt_med", "entity": "1.1.1.1", "unit": "ms", "state": "ongoing", "opened_ts": 100,
            "worst_value": 27, "threshold": 20, "baseline": 10, "context": [],
            "transitions": [{"transition": "open", "ts": 100, "value": 22}], "samples": [{"phase": "during", "ts": 200, "value": 27}]}
    code = """
    import { incidentView } from "@/js/incident.mjs";
    import { toHTML } from "@render";
    console.log(JSON.stringify(input.map(i => toHTML(incidentView(i, 600, null)))));
    """
    without, with_band = run_module(code, [base, {**base, "baseline_mad": 1.5}])
    assert 'class="band"' not in without
    assert with_band.count('class="band"') == 1 and "Typical range 8.5ms – 11.5ms" in with_band


def test_both_dark_theme_blocks_define_the_same_tokens():
    """The dark palette is written twice (system preference and explicit toggle); keep them equal."""
    css = (Path(hubapi.__file__).with_name("static") / "dashboard.css").read_text()
    media = re.search(r":root:not\(\[data-theme=light\]\)\{(.*?)\}\}", css, re.S).group(1)
    explicit = re.search(r":root\[data-theme=dark\]\{(.*?)\}", css, re.S).group(1)
    assert " ".join(media.split()) == " ".join(explicit.split())


def test_replay_route_and_marks():
    out = run_module("""
    import { replayMarks, replayRoute } from "@/js/replay.mjs";
    const now = 100000;
    console.log(JSON.stringify([replayRoute(null, now), replayRoute(now - 30, now), replayRoute(now - 3600.4, now),
      replayMarks([{opened_ts: now - 43200, severity_rank: 3, node: "pi", signal: "ping.loss"},
                   {opened_ts: now - 90000, severity_rank: 2, node: "pi", signal: "old"}], now)]));
    """, None)
    live, near, past, marks = out
    assert live == "overview" and near == "overview" and past == "overview=96400"
    assert [(m["left"], m["rank"]) for m in marks] == [(50, 3)]


def test_route_trace_shows_measured_hops_only():
    base = {"signal": "ping.loss", "entity": "1.1.1.1", "node": "pi", "worst_value": 50,
            "transitions": [{"transition": "open", "ts": 1, "value": 40}],
            "context": [{"signal": "ping.gateway_loss", "entity": "192.168.1.1", "value": 0}]}
    code = """
    import { routeTrace } from "@/js/incident.mjs";
    import { toHTML } from "@render";
    console.log(JSON.stringify(input.map(i => toHTML(routeTrace(i)))));
    """
    hop = {**base, "context": [*base["context"], {"signal": "ping.hop_loss", "entity": "100.64.0.1", "value": 0}]}
    rtt = {**base, "signal": "ping.rtt_med"}
    no_gateway = {**base, "context": []}
    without, with_hop, other, none = run_module(code, [base, hop, rtt, no_gateway])
    assert "not measured" in without and "hop" in without and 'class="stop bad"' in without
    assert "100.64.0.1" in with_hop and "not measured" not in with_hop and "40% loss" in with_hop
    assert other == "" and none == ""


def test_wifi_shortcut_and_palette_find_nodes_with_or_without_hyphen():
    result = run_module("""
    import { SHORTCUTS, filterItems } from "@/js/palette.mjs";
    const items = [{group: "Wi-Fi", label: "till-01 Wi-Fi", hint: "South"}];
    console.log(JSON.stringify([SHORTCUTS.find(([keys]) => keys === "g w"),
      ...["wifi south", "wi-fi till"].map(q => filterItems(items, q).length)]));
    """, None)
    assert result == [["g w", "Wi-Fi"], 1, 1]


def test_wifi_incident_shows_retries_as_counts_and_links_to_history():
    incident = {"signal": "wifi.unstable", "entity": "", "unit": "", "node": "lab&kiosk",
                "state": "ongoing", "opened_ts": 100, "threshold": 0.5,
                "context": [{"ts": 100, "signal": "wifi.retries", "value": 112},
                            {"ts": 100, "signal": "wifi.disconnects", "value": 2}],
                "transitions": [{"transition": "open", "ts": 100, "value": 1}], "samples": []}
    html = run_module("""
    import { incidentView } from "@/js/incident.mjs";
    import { toHTML } from "@render";
    console.log(JSON.stringify(toHTML(incidentView(input, 600, null))));
    """, incident)
    assert "#wifi=lab%26kiosk" in html and "112 per 100 TX packets" in html
    assert "Disconnects · 2" in html and "1 = unstable" in html and "% loss" not in html
