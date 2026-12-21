"""Verify the same network verdict on incident, dashboard and notification paths."""

import json

import pytest

from smokemon import alerts, analyze, hubapi, schema, slack

GW = "10.1.0.1"
WAN = "1.1.1.1"
NOW = 100000


def _record(seed, node, gw, wan, *, target=GW, mark=None, start=NOW-30, ap=None):
    radio = dict(state="connected", iface="wlan0", active=True, ap_group=ap)
    seed.heartbeat(node, start, ping_iface="wlan0", ping_gateway=GW, site="Shop", wifi_json=json.dumps(radio))
    own = gw if target == GW else wan
    schema.insert(seed.conn, "incidents", [
        dict(uid=node, transition="open", ts=start, opened_ts=start, signal="ping.loss", entity=target,
             value=own, worst_value=own, severity="error", ping_iface="wlan0", ping_gateway=GW)
    ], node=node)
    points = [("ping.gateway_loss", GW, gw)]
    if target == GW:
        points.append(("ping.loss", WAN, wan))
    if mark:
        points.append((mark, GW, 1))
    schema.insert(seed.conn, "incident_samples", [
        dict(uid=node, ts=start, phase="context", signal=s, entity=e, value=v) for s, e, v in points
    ], node=node)
    seed.conn.commit()


@pytest.mark.parametrize(("gw","wan","target","marker","issue"), [
    (100, 0, GW, None, "filtered"),
    (100, 0, GW, "ping.gateway_changed", "changed"),
    (20, 15, GW, None, "local"),
    (20, 15, WAN, None, "local"),
    (0, 40, WAN, None, "upstream"),
    (100, 25, WAN, "ping.gateway_filtered", "external"),
    (100, 100, WAN, None, "outage"),
    (100, 100, GW, None, "outage"),
])
def test_same_burst_classification(seed, gw, wan, target, marker, issue):
    _record(seed, "a", gw, wan, target=target, mark=marker)
    detail = hubapi.incident_detail(seed.conn, "a", NOW)
    problem, = hubapi.overview(seed.conn, NOW)["problems"]
    assert detail["path_issue"] == problem["path_issue"] == issue
    assert detail["finding"] == problem["finding"] == analyze.PATH_FINDINGS[issue][0]
    assert not any(c["signal"] == marker for c in detail["context"])
    alert = alerts.evaluate(seed.conn, NOW, min_severity=1)["a"]
    assert alert["path_issue"] == issue and detail["finding"] in alert["detail"]
    assert slack._NETWORK[issue] in slack.render("firing", [alert])[0]


def test_missing_or_unrelated_evidence_is_not_a_verdict(seed):
    _record(seed, "a", 100, 0)
    inc = hubapi.incident_detail(seed.conn, "a", NOW)
    ctx = inc["context"]
    assert analyze.path_issue(inc, ctx[:1]) is None
    assert analyze.path_issue(inc, [ctx[0], dict(ctx[1], ts=NOW-10)]) is None
    assert analyze.path_issue(inc, [ctx[0], dict(ctx[1], entity="192.168.0.2")]) is None
    assert analyze.path_issue(inc, [*ctx, dict(ctx[0], signal="ping.gateway_unverified", value=1)]) is None
    assert analyze.path_issue(dict(inc, ping_gateway="10.1.0.2"), ctx) is None
    assert analyze.path_issue(dict(inc, ping_iface=None), ctx) is None
    assert analyze.path_issue(dict(inc, state="unknown"), ctx) is None
    assert analyze.path_issue(dict(inc, transitions=[{"transition": "reopen"}]), ctx) is None


def test_shared_ap_overrides_site_grouping_without_absorbing_other_radios(seed):
    ap = "AP-" + "A" * 20
    for name in ("left", "right", "other"):
        _record(seed, name, 30, 35, ap=ap if name != "other" else "AP-" + "B" * 20)
    problems = hubapi.overview(seed.conn, NOW)["problems"]
    assert len(problems) == 2
    radio, = [p for p in problems if p["path_issue"] == "ap"]
    assert radio["finding"] == "Access point issue" and radio["nodes"] == ["left", "right"]
    assert hubapi.incident_detail(seed.conn, "right", NOW)["ap_nodes"] == radio["nodes"]
    active = alerts.evaluate(seed.conn, NOW, min_severity=1)
    assert len(alerts.firing_groups(active.values())) == 2
    assert "gemensam accesspunkt" in slack.render("firing", [active["left"]])[0]
    assert "right" not in slack.render("firing", [active["left"]])[0]
