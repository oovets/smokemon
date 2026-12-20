"""Hub-side site edits survive new reports and respect replay and routing."""

import json
from contextlib import closing

import pytest

from smokemon import alerts, core, delivery, hub, hubapi, integrations, routing, schema, sites, wifiapi

NOW = 1_800_000_000


def change(node, site, revision=0):
    return dict(node=node, site=site, revision=revision)


def save(seed, *changes, now=NOW):
    return sites.save(seed.conn, {"changes": list(changes)}, history_s=hub._MAX_HOURS * 3600, now=now)


def test_changes_survive_reports_and_upgrade_without_rewriting_history(seed, hub_db):
    seed.heartbeat("till", NOW - 200, site="Stockholm")
    seed.incident("till", "fault", opened_ts=NOW - 180)
    assert save(seed, change("till", "  Täby C  ")) == 1
    seed.heartbeat("till", NOW + 15, site="Lab")
    assert save(seed, change("till", "Täby C", 1), now=NOW + 20) == 0
    schema.init_hub(seed.conn)
    with closing(core.connect_ro(str(hub_db))) as db:
        node, = hubapi.fleet(db, NOW + 30)
        assert node["site"] == node["site_override"] == "Täby C"
        assert node["site_revision"] == 1
        assert node["heartbeat"]["site"] == node["reported_site"] == "Lab"
        assert hubapi.incidents_feed(db, now=NOW + 30)["incidents"][0]["site"] == "Täby C"
        assert hubapi.incidents_feed(db, now=NOW - 5, replay=True)["incidents"][0]["site"] == "Stockholm"
        assert hubapi.overview(db, NOW - 1, replay=True)["fleet"][0]["site_revision"] == 0
    assert save(seed, change("till", "", 1), now=NOW + 40) == 1
    assert save(seed, change("till", None, 2), now=NOW + 60) == 1
    for offset, site, revision in [(1, "Täby C", 1), (45, "", 2), (60, "Lab", 3)]:
        row, = hubapi.fleet(seed.conn, NOW + offset, replay=True)
        assert (row["site"], row["site_revision"]) == (site, revision)
    assert hubapi.fleet(seed.conn, NOW + 80)[0]["site_override"] is None
    with pytest.raises(sites.Conflict):
        save(seed, change("till", "stale"))


def test_bulk_edits_are_atomic_and_accept_offline_nodes(seed):
    seed.heartbeat("a", NOW - 25_000)
    seed.event("b", NOW - 10)
    assert save(seed, change("a", "North"), change("b", "South")) == 2
    for bad, error in [(change("b", "Old"), sites.Conflict), (change("unknown", "Old"), KeyError)]:
        with pytest.raises(error):
            save(seed, change("a", "New", 1), bad)
        assert sites.assignments(seed.conn) == {"a": ("North", 1), "b": ("South", 1)}
    assert save(seed, change("a", "New", 1), change("b", None, 1)) == 2


def test_history_keeps_start_of_replay_and_restored_revision(seed):
    seed.heartbeat("a", NOW - 100)
    for i, site in enumerate(("Old", "Baseline", None, "Current")):
        sites.save(seed.conn, {"changes": [change("a", site, i)]}, now=NOW + i * 10, history_s=15)
    assert seed.conn.execute("SELECT COUNT(*) FROM node_sites").fetchone()[0] == 3
    assert sites.assignments(seed.conn, NOW + 15)["a"] == ("Baseline", 2)
    assert sites.assignments(seed.conn, NOW + 23)["a"] == (None, 3)


def test_legacy_read_only_database(seed):
    seed.heartbeat("old", NOW, site="Legacy")
    seed.conn.execute("DROP TABLE node_sites")
    assert hubapi.fleet(seed.conn, NOW)[0]["site"] == "Legacy"


def test_wifi_groups_existing_windows_on_assignment_then_restores_reported_sites(seed):
    link = json.dumps(dict(state="connected", active=True, iface="wlan0", rssi_med=-60, rssi_samples=1, samples=1))
    for i, name in enumerate(("A", "B")):
        seed.heartbeat("till", NOW - 10 + i, site=name, wifi_json=link, ping_iface="wlan0")

    def ranking():
        return {r["site"]: r["windows"] for r in wifiapi.overview(seed.conn, NOW)["sites"]}

    assert ranking() == {"A": 1, "B": 1}
    save(seed, change("till", "North"))
    assert ranking() == {"North": 2}
    save(seed, change("till", "", 1))
    assert ranking() == {"till": 2}
    save(seed, change("till", None, 2))
    assert ranking() == {"A": 1, "B": 1}


def test_site_rules_and_preview_follow_hub_assignment(seed):
    for node in ("till", "door"):
        seed.heartbeat(node, NOW - 120, site="East" if node == "door" else "")
        seed.incident(node, "fault-" + node, severity="error", opened_ts=NOW - 100)
    target = integrations.change_target(seed.conn, dict(action="save", name="Test", kind="generic",
                                                        url="https://example.org/test"))
    integrations.change_rule(seed.conn, dict(action="save", name="Ops", site="East", kind="ping.*",
                                             min_nodes=2, targets=[target]))
    rule, = integrations.rules(seed.conn)

    def matches():
        jobs = delivery.plan(seed.conn, NOW)[4]
        return jobs.get((target, "firing"), [])

    assert not matches()
    save(seed, change("till", "East"))
    assert {a["node"] for a in matches()} == {"till", "door"}
    assert routing.preview(seed.conn, rule, NOW)["count"] == 2
    save(seed, change("door", ""))
    assert not matches()
    assert routing.preview(seed.conn, rule, NOW)["count"] == 0
    lost = alerts.evaluate(seed.conn, NOW + 2000, include_health=True, min_severity=1)
    assert lost["silent:till"]["label"] == "East"
    assert lost["silent:door"]["label"] == "-"


@pytest.mark.parametrize("changes", [
    [], [None], [change("a", "A")] * 2, [change("a", "A", True)], [change("a", "A", -1)],
    [change("a", "A", 0.1)], [change("a", "A" * 81)], [change("a", "bad\nname")],
    [change("a", "\ud800")], [change("a", {})], [change("", "A")], [change([], "A")],
    [{"node": "a", "site": "A"}], [{"node": "a", "revision": 0}], [change("a", "A") | {"extra": 0}],
])
def test_bad_changes_are_rejected(seed, changes):
    seed.heartbeat("a", NOW)
    with pytest.raises(ValueError):
        save(seed, *changes)
    assert sites.assignments(seed.conn) == {}
