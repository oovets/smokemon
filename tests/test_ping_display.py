"""Run incident and heartbeat renderers without a browser or external API."""

from dashboard_js import run_module


def render(incident, heartbeat=None):
    return run_module("""
    import { alarmPeriods, incidentView, readings } from "@/js/incident.mjs";
    import { toHTML } from "@render";
    const [i, h] = input;
    console.log(JSON.stringify({periods: alarmPeriods(i, 600), readings: readings(i), html: toHTML(incidentView(i, 600, h))}));
    """, [incident, heartbeat])


def test_repeated_loss_keeps_the_gaps_and_separates_latest_measurement_from_peak():
    incident = {
        "signal": "ping.loss", "entity": "1.1.1.1", "unit": "%", "state": "closed",
        "opened_ts": 100, "ended_ts": 480, "worst_value": 30, "threshold": 10, "baseline": 0,
        "ping_iface": "eth0", "ping_timeout_ms": 500, "ping_late_ms": 50,
        "transitions": [
            {"transition": "open", "ts": 100, "value": 15, "ping_iface": "old0", "ping_timeout_ms": 250},
            {"transition": "update", "ts": 150, "value": 30},
            {"transition": "close", "ts": 200, "value": 0},
            {"transition": "reopen", "ts": 400, "value": 15, "detail": "<test>"},
            {"transition": "close", "ts": 480, "value": 0},
        ],
        "samples": [{"phase": "during", "ts": 100, "value": 15}],
        "context": [
            {"signal": "ping.gateway_late", "entity": "router", "ts": 100, "value": 10},
            {"signal": "ping.gateway_loss", "entity": "router", "ts": 100, "value": 0},
            {"signal": "ping.late", "entity": "1.1.1.1", "ts": 100, "value": 5},
        ],
    }
    result = render(incident, {
        "ping_iface": "<wlan>", "ping_timeout_ms": 350, "ping_late_ms": 70, "ts": 590,
        "ping_loss_pct": 1, "ping_late_pct": 5, "ping_gateway_loss_pct": 0, "ping_gateway_late_pct": 3,
    })
    assert result["periods"] == {"ranges": [[100, 200], [400, 480]], "active": 180, "span": 380, "reopens": 1}
    html = result["html"]
    assert html.count("<circle ") == 5 and html.count("<rect ") == 2
    assert "<polyline" not in html and "<path" not in html
    assert "Last recorded</span>0%" in html and "Worst overall</span>30%" in html
    assert "&lt;test&gt;" in html and "<wlan>" not in html
    assert "Via eth0" in html and "late &gt; 50 ms · timeout 500 ms" in html
    assert "Via old0 · timeout 250 ms" in html
    assert "Via &lt;wlan&gt;" in html and "late &gt; 70 ms · timeout 350 ms" in html
    assert "gateway · 10% late" in html and "gateway · 0% loss" in html and "same target · 5% late" in html
    assert "External</b> 1% lost · 5% late" in html and "Gateway</b> 0% lost · 3% late" in html


def test_filtered_gateway_trace_shows_external_peer_and_raw_loss():
    incident = {
        "signal": "ping.loss", "entity": "10.1.0.1", "unit": "%", "state": "closed", "path_issue": "filtered",
        "opened_ts": 100, "ended_ts": 300, "samples": [], "worst_value": 100,
        "transitions": [{"transition": "open", "ts": 100, "value": 100},
                        {"transition": "close", "ts": 300, "value": 100}],
        "context": [{"signal": "ping.gateway_loss", "entity": "10.1.0.1", "ts": 100, "value": 100},
                    {"signal": "ping.loss", "entity": "1.1.1.1", "ts": 100, "value": 0}],
    }
    html = render(incident, {"ts": 500, "ping_gateway_icmp": "filtered", "ping_gateway_loss_pct": 100,
                              "ping_loss_pct": 0, "ping_timeout_ms": 500})["html"]
    assert "ICMP filtered / unsupported" in html and "100% unanswered" in html
    assert "No echo" in html and "<b>1.1.1.1</b>" in html and "0% loss" in html


def test_legacy_and_persistent_transitions_do_not_invent_new_measurements_or_timeouts():
    incident = {
        "signal": "ping.loss", "entity": "peer", "unit": "%", "state": "ongoing", "opened_ts": 100,
        "transitions": [{"transition": "open", "ts": 100}, {"transition": "persistent", "ts": 450, "value": 100}],
        "samples": [{"phase": "during", "ts": 200, "value": 5}], "context": [],
    }
    result = render(incident, {"ts": 590, "ping_loss_pct": 4})
    assert result["periods"]["active"] == 500
    assert [r["ts"] for r in result["readings"]] == [200]
    assert "Ping</b> 4% lost" in result["html"]
    assert "timeout 500" not in result["html"] and "External" not in result["html"]
    incident.update(state="unknown", samples=[])
    partial = render(incident)
    assert partial["periods"]["active"] is None
    assert "No readings were retained" in partial["html"]
