"""Rule matching, calendars and the read-only, rolling seven-day preview."""

from datetime import datetime

import pytest

from smokemon import routing, schema

NOW = 1_800_000_000


def rule(**kwargs):
    return routing.validate(dict(name="Ops", targets=[1], **kwargs), {1})


def alert(node="pi-1", **changes):
    return {**dict(node=node, site="North", kind="wifi.rssi", label="wlan0", since=NOW - 600,
                   severity=3, worst_value=-82), **changes}


@pytest.mark.parametrize("changes", [
    {"days": []}, {"days": [True]}, {"days": [7]}, {"duration_s": -1},
    {"timezone": "no/such"}, {"timezone": "../../UTC"}, {"start": "24:00"}, {"end": "9:30"},
    {"enabled": "false"}, {"min_severity": 5}, {"min_nodes": 0}, {"site": []},
    {"comparison": "=="}, {"comparison": ">", "value": float("nan")}, {"unexpected": True},
    {"targets": [0]}, {"targets": [2]}, {"targets": []}, {"targets": [True]}, {"node": "bad\nname"},
])
def test_invalid_rules(changes):
    with pytest.raises(routing.Invalid):
        routing.validate({"name": "Rule", "targets": [1], **changes}, {1})


def test_filters_and_distinct_nodes_per_site():
    r = rule(site="N*", node="pi-?", kind="wifi.*", label="wlan0", comparison="<", value=-80,
             min_severity=3, duration_s=600, min_nodes=2)
    a, b = alert(), alert("pi-2")
    for excluded in [alert(), alert("pi-2", site="Northwest"), alert("pi-2", site="South"),
                     alert("pi-2", kind="ping.loss"), alert("pi-2", label="wlan1"),
                     alert("pi-2", worst_value=None), alert("pi-2", worst_value=-80), alert("pi-2", severity=2),
                     alert("pi-2", since=NOW - 599), alert("pi-22")]:
        assert routing.select(r, [a, excluded], NOW) == []
    assert routing.select(r, [a, b], NOW) == [a, b]
    assert routing.select(rule(min_nodes=2), [alert(site=""), alert("pi-2", site="")], NOW) == []


def test_overnight_windows_and_dst():
    def at(date):
        return datetime.fromisoformat(date + "+00:00").timestamp()

    nights = rule(timezone="Europe/Stockholm", start="22:00", end="05:00", days=[0])
    assert not routing.scheduled(nights, at("2026-01-05T20:59"))
    assert routing.scheduled(nights, at("2026-01-05T21:00"))
    assert routing.scheduled(nights, at("2026-01-06T03:59"))
    assert not routing.scheduled(nights, at("2026-01-06T04:00"))
    assert not routing.scheduled(nights, at("2026-01-06T21:00"))
    assert routing.scheduled(nights, at("2026-07-06T20:00"))
    sunday = rule(timezone="Europe/Stockholm", days=[6])
    start = at("2026-03-28T22:00")
    [(left, right)] = routing._windows(sunday, start, start + 90000)
    assert right - left == 23 * 3600


def test_preview_filters_before_counting_concurrency_and_never_writes(seed):
    for node in ("pi-1", "pi-2", "pi-3"):
        seed.heartbeat(node, NOW - 10, site="North")
    for node, uid, start, end in [("pi-1", "first", -700, -100), ("pi-1", "same", -690, -300),
                                  ("pi-2", "second", -400, -10), ("pi-3", "short", -80, -10),
                                  ("pi-3", "past", -800000, -799000)]:
        seed.incident(node, uid, opened_ts=NOW + start, closed_ts=NOW + end, worst_value=30)
    before = seed.conn.total_changes
    r = rule(kind="ping.*", duration_s=100, min_nodes=2, comparison=">=", value=30)
    result = routing.preview(seed.conn, r, NOW)
    assert {a["key"] for a in result["matches"]} == {"first", "second"}
    assert all(a["matched_ts"] == NOW - 300 for a in result["matches"])
    assert result["count"] == 2 and not result["truncated"]
    assert routing.preview(seed.conn, rule(kind="ping.*", min_nodes=3), NOW)["count"] == 0
    assert seed.conn.total_changes == before


def test_preview_handles_stale_periods_and_health_gaps(seed):
    for t, faults in [(-3000, ""), (-2900, "ping"), (-2800, "ping"), (-2700, ""), (-10, "")]:
        seed.heartbeat("pi-1", NOW + t, interval_s=100, site="North", probe_faults=faults)
    seed.incident("pi-1", "warning", opened_ts=NOW - 2900)
    schema.insert(seed.conn, "incidents", [dict(uid="warning", ts=NOW - 2890, transition="stale",
                  signal="ping.loss", opened_ts=NOW - 2900)], node="pi-1")
    seed.conn.commit()
    assert routing.preview(seed.conn, rule(kind="ping.loss", duration_s=11), NOW)["count"] == 0
    for kind, expected in [("contact", -2400), ("coverage", -2900)]:
        result = routing.preview(seed.conn, rule(kind=kind, duration_s=120), NOW)
        assert result["count"] == 1
        assert result["matches"][0]["matched_ts"] == NOW + expected + 120
    assert routing.preview(seed.conn, rule(kind="contact", days=[0], start="12:00", end="13:00"), NOW)["count"] == 0


def test_preview_limits(seed, monkeypatch):
    seed.heartbeat("pi-1", NOW - 10)
    for i in range(55):
        seed.incident("pi-1", str(i), opened_ts=NOW - 900 + i)
    r = rule(kind="ping.loss")
    preview = routing.preview(seed.conn, r, NOW)
    assert preview["count"] == 55 and len(preview["matches"]) == 50 and not preview["truncated"]
    monkeypatch.setattr(routing, "MAX_INCIDENTS", 30)
    assert routing.preview(seed.conn, r, NOW)["truncated"]
