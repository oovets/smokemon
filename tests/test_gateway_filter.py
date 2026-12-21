"""Silent first hops, learned path changes and recovery across collector restarts."""

import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from smokemon import baseline, config, core, detect, events, heartbeat, incidents, ping_path, schema, signals
from smokemon.probes import gateway, ping

GW = "192.168.1.1"
WAN = "1.1.1.1"
RULES = {"ping.loss", "ping.loss_run"}


@pytest.fixture
def radio(node_db, monkeypatch):
    signals.reset()
    detect.reset()
    baseline.reset()
    detect.reload_rules("")
    incidents.ensure_table(node_db)
    monkeypatch.setattr(events, "_active", set())
    monkeypatch.setattr(config, "PING_COUNT", 20)
    monkeypatch.setattr(config, "PING_INTERVAL", 10)
    monkeypatch.setattr(config, "HARDWARE_ENABLED", False)
    monkeypatch.setattr(config, "INCIDENT_NETWORK", False)
    node = SimpleNamespace(db=node_db, t=1_000, iface="wlan0", gw=GW, target=WAN, route=("wlan0", GW))
    monkeypatch.setattr(time, "time", lambda: node.t)
    monkeypatch.setattr(time, "monotonic", lambda: node.t)
    monkeypatch.setattr(ping_path, "resolve", lambda: ping_path.Path(node.iface, node.gw, (node.target, node.gw)))
    monkeypatch.setattr(ping_path, "_route_get", lambda dst: node.route)
    monkeypatch.setattr(ping, "_run_fping", lambda: node.results)
    monkeypatch.setattr(ping, "_gateway", gateway.Gateway())
    monkeypatch.setattr(ping, "_icmp", None)

    def run(wan=0, gw=20, cycles=1, length=20):
        for _ in range(cycles):
            node.t += 10
            node.results = {}
            if gw is not None:
                node.results[node.gw] = [1] * (20 - gw) + [None] * gw
            if wan is not None:
                node.results[node.target] = [3] * (length - wan) + [None] * wan
            ping.collect(node.db)
        return ping.gateway_icmp()

    node.run = run
    yield node
    signals.reset()
    detect.reset()
    baseline.reset()
    detect.reload_rules("")


def openings(db):
    return set(db.execute("SELECT signal, entity FROM incidents WHERE transition IN ('open','reopen')"))


@pytest.mark.parametrize("wan", [0, 1, 2])
def test_silent_gateway_with_working_wan_keeps_raw_values(radio, wan):
    assert radio.run(wan, cycles=2) == "learning"
    assert radio.run(wan) == "filtered"
    before = radio.db.total_changes
    assert radio.run(wan, cycles=15) == "filtered"
    assert radio.db.total_changes == before
    assert not openings(radio.db)
    for rule in RULES:
        assert signals.ring(rule, GW).last()[-1] == 100
    heartbeat.collect(radio.db)
    assert radio.db.execute("""SELECT ping_gateway_loss_pct,ping_loss_pct,ping_gateway_icmp,open_incidents
                               FROM heartbeats""").fetchone() == (100, 5 * wan, "filtered", 0)
    assert "gateway_profile" not in schema.STD_TABLES


def test_partial_external_loss_is_independent_after_learning(radio):
    radio.run(cycles=3)
    assert radio.run(wan=8, cycles=3) == "filtered"
    assert openings(radio.db) == {("ping.loss", WAN)}
    assert radio.db.execute("SELECT signal,entity,value FROM incident_samples WHERE phase='context' ORDER BY id"
                            ).fetchall() == [("ping.late", WAN, 0), ("ping.gateway_loss", GW, 100),
                                             ("ping.gateway_filtered", GW, 1)]


def test_simultaneous_total_loss_preserves_both_alerts_and_prior_context(radio):
    radio.run(cycles=3)
    assert radio.run(wan=20, cycles=3) is None
    assert openings(radio.db) == {(s, t) for s in RULES for t in (GW, WAN)}
    assert radio.db.execute("""SELECT COUNT(*) FROM incident_samples WHERE signal='ping.gateway_filtered'
                               AND phase='context'""").fetchone() == (4,)


@pytest.mark.parametrize("second_gateway", [GW, "192.168.1.254"])
def test_second_public_target_only_counts_on_the_same_route(radio, monkeypatch, second_gateway):
    second = "8.8.8.8"
    monkeypatch.setattr(ping_path, "resolve", lambda: ping_path.Path("wlan0", GW, (WAN, GW, second)))
    monkeypatch.setattr(ping_path, "_route_get", lambda dst: ("wlan0", second_gateway if dst == second else GW))
    monkeypatch.setattr(ping, "_run_fping", lambda: {**radio.results, second: [3] * 20})
    mode = radio.run(wan=20, cycles=3)
    if second_gateway == GW:
        assert mode == "filtered"
        assert openings(radio.db) == {(s, WAN) for s in RULES}
    else:
        assert mode is None
        assert openings(radio.db) == {(s, t) for s in RULES for t in (GW, WAN)}
        assert radio.db.execute("""SELECT COUNT(*) FROM incident_samples WHERE signal='ping.gateway_unverified'
                                   AND phase='context'""").fetchone() == (4,)


@pytest.mark.parametrize("target", [WAN, "192.168.1.2", "100.64.10.3", "::1", "2606:4700:4700::1111", "example.org"])
def test_ambiguous_path_never_suppresses_alerts(radio, target):
    radio.target = target
    if target == WAN:
        radio.route = ("wlan0", "192.168.1.254")
    assert radio.run(cycles=4) is None
    assert openings(radio.db) == {(s, GW) for s in RULES}
    if target == WAN:
        assert radio.db.execute("""SELECT COUNT(*) FROM incident_samples WHERE signal='ping.gateway_unverified'
                                   AND phase='context'""").fetchone() == (2,)


@pytest.mark.parametrize("changes", [dict(wan=None), dict(length=2)])
def test_absent_or_incomplete_wan_defeats_even_learned_profile(radio, changes):
    radio.run(cycles=3)
    assert radio.run(**changes, cycles=4) is None
    assert openings(radio.db) == {(s, GW) for s in RULES}


def test_sudden_change_after_restart_is_a_fault_until_persistent(radio, monkeypatch):
    assert radio.run(gw=0) == "responsive"
    monkeypatch.setattr(ping, "_gateway", gateway.Gateway())
    assert radio.run(cycles=3) == "changed"
    assert openings(radio.db) == {(s, GW) for s in RULES}
    assert radio.db.execute("""SELECT COUNT(*) FROM incident_samples WHERE signal='ping.gateway_changed'
                               AND phase='context'""").fetchone() == (2,)
    assert radio.run(cycles=177) == "changed"
    assert radio.run() == "filtered"
    assert radio.run(gw=0) == "responsive"
    assert radio.run() == "changed"


def test_upgrade_honors_previous_gateway_replies(radio):
    schema.insert_one(radio.db, "heartbeats", dict(ts=radio.t, ping_iface="wlan0", ping_gateway=GW,
                                                    ping_gateway_loss_pct=0, ping_loss_pct=0), node=config.NODE)
    radio.db.commit()
    assert radio.run(cycles=4) == "changed"
    assert openings(radio.db) == {(s, GW) for s in RULES}


def test_path_isolation_persistence_and_bounded_storage(radio):
    assert radio.run(cycles=3) == "filtered"
    radio.iface, radio.route = "eth0", ("eth0", GW)
    assert radio.run(gw=0) == "responsive"
    radio.iface, radio.route = "wlan0", ("wlan0", GW)
    assert radio.run(wan=7) == "filtered"
    for n in range(20):
        radio.iface = f"eth{n}"
        assert radio.run(gw=0) == "responsive"
    assert radio.db.execute("SELECT COUNT(*) FROM gateway_profile").fetchone() == (gateway.MAX_PATHS,)
    assert not radio.db.execute("SELECT 1 FROM gateway_profile WHERE iface='wlan0'").fetchone()


def test_upgrade_restores_previous_alarms_and_closes_with_actual_loss(radio, tmp_db):
    incidents.set_ping_path("wlan0", GW, 500, 50)
    for radio.t in (1000, 1010, 1020):
        for rule in RULES:
            incidents.evaluate(radio.db, rule, GW, 100, radio.t)
    original = dict(radio.db.execute("SELECT signal,uid FROM incidents"))
    assert set(original) == RULES
    detect.reset()
    signals.reset()
    with closing(core.connect(str(tmp_db))) as db:
        radio.db = db
        assert incidents.load_open(db) == 2
        assert radio.run(cycles=8) == "filtered"
        assert incidents.open_count(db) == 2
        # A missing WAN observation cancels the entire recovery hold.
        assert radio.run(wan=None) is None
        assert radio.run(cycles=6) == "filtered"
        assert incidents.open_count(db) == 2
        assert radio.run() == "filtered"
        assert incidents.open_count(db) == 0
        rows = db.execute("SELECT signal,uid,value,threshold,detail FROM incidents WHERE transition='close'").fetchall()
        assert len(rows) == 2
        for signal, uid, value, threshold, detail in rows:
            assert uid == original[signal] and value == 100 and threshold is None
            assert detail.startswith("Gateway ICMP filtered:")
        assert db.execute("SELECT DISTINCT value FROM incident_samples WHERE phase='post'").fetchall() == [(100,)]
        # A new outage still needs a complete confirmation period and has a fresh UID.
        radio.run(wan=20)
        assert incidents.open_count(db) == 0
        radio.run(wan=20, cycles=2)
        assert incidents.open_count(db) == 4
        assert db.execute("SELECT COUNT(DISTINCT uid) FROM incidents").fetchone() == (6,)
