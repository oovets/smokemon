"""Offline band policy, virtual-clock trials, crash recovery and public status."""

import json
import os
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from smokemon import band, band_status, config, schema
from smokemon import band_policy as policy
from smokemon.band_wpa import RadioError

NOW = 1_800_000_000


def beat(index, *, freq=5300, loss=2, gw=2, late=1, ms=17, failed=75, sent=6000, **extra):
    wifi = dict(active=True, iface="wlan0", freq_mhz=freq, state="connected", samples=30,
                connected=30, failed=failed, tx_packets=sent, roams=0, disconnects=0, reconnects=0,
                ap="AP-0000000001")
    for key in list(extra):
        if key in wifi:
            wifi[key] = extra.pop(key)
    return dict(dict(ts=NOW + index * 300, agent_uptime_s=6000 + index * 300, interval_s=300,
                     ping_iface="wlan0", ping_gateway="192.0.2.1", ping_timeout_ms=500, ping_gateway_icmp="responsive",
                     ping_loss_pct=loss, ping_gateway_loss_pct=gw, ping_rtt_ms=ms, ping_gateway_late_pct=late,
                     signal_drops_interval=0, probe_faults=None, wifi_json=json.dumps(wifi)), **extra)


def history(**fields):
    return [beat(i, **fields) for i in range(-5, 1)]


def assess(rows):
    return policy.evidence(rows, NOW + 60, 300, 10)[0]


@pytest.mark.parametrize("change", [
    {"active": False}, {"ping_iface": "eth0"}, {"ping_gateway": "192.0.2.2"}, {"freq": 2437},
    {"ap": "AP-1111111111"}, {"freq": 6045}, {"failed": None}, {"failed": -1}, {"sent": 5},
    {"connected": 29}, {"samples": 5, "connected": 5}, {"disconnects": 1}, {"roams": 1},
    {"gw": None}, {"loss": float("nan")}, {"ms": None}, {"probe_faults": "ping"},
    {"ping_gateway_icmp": "learning"}, {"ping_gateway_icmp": "changed"}, {"signal_drops_interval": 2},
    {"agent_uptime_s": 4900}, {"ts": NOW - 200}, {"wifi_json": "{"}, {"wifi_json": "null"},
])
def test_bad_observation_breaks_entire_window(change):
    rows = history()
    rows[-2] = beat(-1, **change)
    assert assess(rows) == "insufficient"


def test_reject_incomplete_and_stale_windows():
    assert assess(history()[1:]) == "insufficient"
    assert policy.evidence(history(), NOW + 340, 300, 10)[0] == "insufficient"
    assert policy.evidence(history(), NOW - 1, 300, 10)[0] == "insufficient"


@pytest.mark.parametrize(("interval", "baseline", "trial"), [
    (10, 0, 0), (60, 30, 15), (240, 8, 4), (300, 6, 3), (600, 3, 3), (601, 0, 0),
])
def test_longer_baseline_keeps_short_trial(interval, baseline, trial):
    assert policy.baseline_size(interval) == baseline
    assert policy.window_size(interval) == trial


@pytest.mark.parametrize("index", range(6))
def test_one_good_heartbeat_breaks_degradation_streak(index):
    rows = history()
    rows[index] = history(loss=0, gw=0, failed=0)[index]
    assert assess(rows) == "healthy"


def test_individually_bad_samples_must_also_be_degraded_in_aggregate():
    rows = history(loss=1, gw=1, failed=0)[:3] + history(loss=0, gw=0, ms=95, late=20, failed=0)[3:]
    assert all(policy.sample(r, 300, 10).quality.degraded() for r in rows)
    assert assess(rows) == "healthy"


def test_local_evidence_must_persist_and_correlate():
    assert assess(history()) == "degraded"
    assert assess(history(freq=2412, failed=0, loss=3, gw=3)) == "degraded"
    assert assess(history(loss=20, gw=0, failed=0, ms=180)) == "healthy"
    assert assess(history(loss=0, gw=90, failed=0)) == "healthy"
    assert assess(history(loss=0, gw=10, failed=0, ms=95)) == "healthy"
    assert assess(history(ms=95, loss=0, gw=0, late=20, failed=0)) == "degraded"
    assert assess(history(gw=100, ping_gateway_icmp="filtered", failed=0)) == "healthy"
    assert assess(history(gw=100, ping_gateway_icmp="filtered", failed=50)) == "degraded"
    good = history(loss=0, gw=0, failed=0)
    assert assess([*good[:-1], beat(0, loss=80, gw=80)]) == "healthy"


def test_weighted_tx_and_regression_veto():
    rows = history(sent=1000, failed=10)[:3] + [
        beat(-2, sent=500, failed=10), beat(-1, sent=1500, failed=10), beat(0, sent=2000, failed=20)]
    q = policy.evidence(rows, NOW, 300, 10)[1]
    assert q.failures == 1
    assert policy.verdict(q, policy.Quality(1.9, 15, 0.9, 1, 0)) == "no_gain"
    assert policy.verdict(q, policy.Quality(0.5, 65, 0.1, 0, 0)) == "worse"
    assert policy.verdict(q, policy.Quality(0.2, 17, 1.6, 0, 0)) == "worse"
    assert policy.verdict(q, policy.Quality(0.3, 18, 0.2, 0, 0)) == "improved"
    assert policy.verdict(q, policy.Quality(2, 17, 0.2, 2, 1)) == "improved"
    assert policy.verdict(policy.Quality(0, 95, 1, 0, 20), policy.Quality(0, 30, 1, 0, 5)) == "improved"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    cfg = dict(DB_PATH=str(tmp_path / "node.db"), NODE="radio", WIFI_ENABLED=True,
               HEARTBEAT_INTERVAL=300, WIFI_INTERVAL=10)
    for k, v in cfg.items():
        monkeypatch.setattr(config, k, v)
    fake = SimpleNamespace(now=NOW + 20, rows=history(), link="5", target="2.4", calls=[],
                           trial=dict(loss=0.25, gw=0.33, failed=10, ms=18), online=True, blocked=False,
                           preferred=None, binding="pair", stuck=False,
                           pending=tmp_path / "pending.json", public=tmp_path / "status.json")
    fake.status = lambda: json.loads(fake.public.read_bytes())

    class Radio:
        def __init__(self, iface):
            assert iface == "wlan0"

        def prepare(self, source):
            fake.calls.append("prepare")
            assert source == fake.link
            if fake.blocked:
                raise RadioError
            return {"source": fake.preferred or source, "network": "private", "binding": fake.binding}

        def apply(self, ticket):
            assert json.loads(fake.pending.read_bytes())["ticket"] == ticket
            fake.link = "5" if ticket["source"] == "2.4" else "2.4"
            fake.calls.append("apply")

        def validate(self, ticket, *, restored=False):
            return True

        def at_ap(self, label):
            return label == "AP-0000000001"

        def current(self, ticket):
            return fake.link

        def restore(self, ticket):
            assert fake.pending.exists()
            fake.calls.append("restore")

        def rejoin(self, ticket):
            assert fake.pending.exists()
            fake.calls.append("rejoin")
            if not fake.stuck:
                fake.link = ticket["source"]

    def sleep(seconds):
        fake.now += seconds
        i = int((fake.now - NOW) // 300)
        if i >= 1 and fake.rows[-1]["ts"] == NOW + (i - 1) * 300 and fake.trial is not None:
            # First report after the trial contains an interrupted burst. It
            # must never improve or penalize the new band.
            params = dict(disconnects=1, loss=100) if i == 1 else fake.trial
            fake.rows.append(beat(i, freq=2412 if fake.target == "2.4" else 5300, **params))

    monkeypatch.setattr(band, "time", SimpleNamespace(time=lambda: fake.now,
                        monotonic=lambda: fake.now - NOW, sleep=sleep))
    monkeypatch.setattr(band, "STATE", tmp_path)
    monkeypatch.setattr(band_status, "STATUS", fake.public)
    monkeypatch.setattr(band, "Radio", Radio)
    monkeypatch.setattr(band, "_online", lambda iface, gateway: fake.online)
    monkeypatch.setattr(band, "_rows", lambda n: fake.rows[-n:])
    return fake


@pytest.mark.parametrize("start", ["2.4", "5"])
def test_full_decision_and_persistent_cooldown(rig, start):
    if start == "2.4":
        rig.rows = history(freq=2412)
        rig.link, rig.target = "2.4", "5"
    band.run("tick")
    report = rig.status()
    assert rig.link == rig.target and report["state"] == "kept" and report["reason"] == "improved"
    assert report["before"]["loss"] == 2 and report["after"]["loss"] == 0.25
    assert "private" not in repr(report)
    assert not rig.pending.exists() and NOW + 1200 <= rig.now < NOW + 1500
    rig.rows = history()
    band.run("recover")
    band.run("tick")
    assert rig.calls == ["prepare", "apply"]
    assert rig.status() == report and report["until"] == rig.now + band.COOLDOWN


@pytest.mark.parametrize(("trial", "reason"), [
    (dict(loss=2, failed=70), "no_gain"), (dict(loss=6), "worse"), (dict(gw=100, ms=None), "insufficient"),
    (dict(ping_iface="eth0"), "insufficient"), (dict(agent_uptime_s=30), "interrupted"), (None, "timeout"),
])
def test_failed_trial_restores_original(rig, trial, reason):
    rig.trial = trial
    band.run("tick")
    assert rig.status()["state"] == "restored" and rig.status()["reason"] == reason
    assert rig.calls == ["prepare", "apply", "restore", "rejoin"] and rig.link == "5"
    assert not rig.pending.exists()


def test_no_scan_on_healthy_disabled_or_dry_run(rig, capsys, monkeypatch):
    band.run("plan")
    assert json.loads(capsys.readouterr().out)["would_test"] == "2.4"
    assert not rig.calls and not rig.public.exists()
    rig.rows = history(loss=0, failed=1)
    band.run("tick")
    assert rig.status()["reason"] == "healthy"
    assert rig.status()["before"]["loss"] == 0 and rig.status()["source"] == "5"
    monkeypatch.setattr(config, "WIFI_ENABLED", False)
    band.run("tick")
    assert rig.status()["reason"] == "disabled" and not rig.calls


def test_no_trial_without_reachable_hub_or_candidate(rig):
    rig.online = False
    band.run("tick")
    assert not rig.calls and rig.status()["reason"] == "connectivity"
    rig.online, rig.blocked = True, True
    (band.STATE / "last.json").unlink()
    band.run("tick")
    assert rig.calls == ["prepare"] and rig.status()["reason"] == "radio"


@pytest.mark.parametrize("delay", [0, 100])
def test_loss_of_hub_restores_without_waiting_for_heartbeat(rig, monkeypatch, delay):
    monkeypatch.setattr(band, "_online", lambda iface, gateway: rig.link == "5" or rig.now < NOW + delay)
    band.run("tick")
    assert rig.link == "5" and rig.status()["reason"] == "connectivity"
    assert rig.now < NOW + 200


def test_roamed_since_last_beat(rig):
    rig.rows = history(ap="AP-0000000002")
    band.run("tick")
    assert not rig.calls and rig.status()["state"] == "blocked"


def test_acknowledged_reassociation_is_not_proof_of_recovery(rig):
    rig.trial = dict(loss=8)
    # Priorities reverted but the source is gone. Let the fallback continue.
    rig.stuck = True
    band.run("tick")
    band.run("recover")
    assert rig.link == "2.4" and rig.calls.count("rejoin") == 1
    assert rig.status()["state"] == "fallback" and not rig.pending.exists()
    assert rig.status()["reason"] == "worse" and "retry_binding" not in rig.status()
    assert rig.status()["until"] == rig.now + band.RETRY


@pytest.mark.parametrize("preferred", ["2.4", "5"])
def test_fallback_returns_without_reversing_priorities_or_starting_trial(rig, preferred):
    rig.preferred = preferred
    if preferred == "5":
        rig.rows, rig.link = history(freq=2412), "2.4"
    original = rig.link
    band.run("tick")
    assert rig.link == preferred and rig.calls == ["prepare", "rejoin"]
    assert rig.status()["state"] == "returned" and rig.status()["reason"] == "preferred"
    assert rig.status()["source"] == original and rig.status()["target"] == preferred
    assert rig.status()["until"] == rig.now + band.COOLDOWN and not rig.pending.exists()


@pytest.mark.parametrize("changed", [False, True])
def test_failed_return_retries_only_the_same_pair_after_cooldown(rig, changed):
    rig.preferred, rig.stuck = "2.4", True
    band.run("tick")
    assert rig.status()["state"] == "fallback" and rig.status()["reason"] == "preferred"
    rig.stuck = False
    band.run("tick")
    assert rig.calls == ["prepare", "rejoin"]
    rig.now = rig.status()["until"]
    rig.rows = [beat(i, loss=0, failed=0) for i in range(7, 13)]
    if changed:
        rig.binding = "different"
    band.run("tick")
    assert rig.link == ("5" if changed else "2.4")
    assert rig.calls.count("rejoin") == (1 if changed else 2) and "apply" not in rig.calls


def test_unreachable_preferred_recovers_working_fallback_once(rig, monkeypatch):
    rig.preferred = "2.4"
    monkeypatch.setattr(band.ping_path, "resolve", lambda: SimpleNamespace(iface="wlan0"))
    monkeypatch.setattr(band, "_online", lambda *args: rig.link == "5")
    band.run("tick")
    assert rig.link == "5" and rig.status()["state"] == "fallback"
    assert rig.calls == ["prepare", "rejoin", "prepare", "apply", "restore"]
    assert rig.now < NOW + 20 + 90 and not rig.pending.exists()


def test_rescue_interruption_restores_priorities_without_return_loop(rig, monkeypatch):
    rig.preferred = "2.4"
    monkeypatch.setattr(band.ping_path, "resolve", lambda: SimpleNamespace(iface=None))
    monkeypatch.setattr(band, "_online", lambda *args: rig.link == "5")
    with monkeypatch.context() as patch:
        patch.setattr(band.Radio, "restore", Mock(side_effect=RadioError))
        with pytest.raises(RadioError):
            band.run("tick")
    assert json.loads(rig.pending.read_bytes())["rescuing"] is True
    band.run("recover")
    assert rig.calls == ["prepare", "rejoin", "prepare", "apply", "restore"]
    assert rig.status()["state"] == "fallback" and not rig.pending.exists()


def test_return_does_not_attempt_rescue_on_wired_failover(rig, monkeypatch):
    rig.preferred = "2.4"
    monkeypatch.setattr(band.ping_path, "resolve", lambda: SimpleNamespace(iface="eth0"))
    monkeypatch.setattr(band, "_online", lambda *args: rig.link == "5")
    band.run("tick")
    assert rig.link == "2.4" and rig.status()["state"] == "blocked"
    assert rig.status()["reason"] == "connectivity" and rig.calls == ["prepare", "rejoin"]


def test_status_file_failure_does_not_prevent_rollback(rig, monkeypatch):
    monkeypatch.setattr(band_status, "STATUS", band.STATE / "missing" / "report")
    rig.trial = dict(loss=8)
    band.run("tick")
    assert rig.link == "5" and "restore" in rig.calls and not rig.pending.exists()
    assert json.loads((band.STATE / "last.json").read_bytes())["state"] == "restored"


def test_obsolete_retry_cannot_disrupt_later_healthy_fallback(rig):
    rig.preferred, rig.stuck = "2.4", True
    band.run("tick")
    rig.now = rig.status()["until"]
    rig.link, rig.stuck = "2.4", False
    rig.rows = [beat(i, freq=2412, loss=0, failed=0) for i in range(7, 13)]
    band.run("tick")
    rig.link = "5"
    rig.now += 1800
    rig.rows = [beat(i, loss=0, failed=0) for i in range(13, 19)]
    band.run("tick")
    assert rig.status()["state"] == "watching" and rig.calls == ["prepare", "rejoin"]


def test_crash_recovery_does_not_depend_on_collector(rig, monkeypatch):
    def interrupted(*args):
        raise RadioError()
    monkeypatch.setattr(band.Radio, "apply", interrupted)
    original = band.Radio.restore
    monkeypatch.setattr(band.Radio, "restore", interrupted)
    with pytest.raises(RadioError):
        band.run("tick")
    assert rig.pending.exists() and rig.status()["state"] == "recovering"
    monkeypatch.setattr(band.Radio, "restore", original)
    monkeypatch.setattr(band, "_rows", lambda n: pytest.fail("DB must not be required for rollback"))
    band.run("recover")
    assert not rig.pending.exists() and rig.status()["reason"] == "interrupted"
    band.run("recover")
    assert rig.calls == ["prepare", "restore"]


def test_reader_uses_only_local_node_in_insertion_order(tmp_path, monkeypatch):
    path = tmp_path / "node.db"
    monkeypatch.setattr(config, "DB_PATH", str(path))
    monkeypatch.setattr(config, "NODE", "test-node")
    with pytest.raises(sqlite3.Error):
        band._rows(6)
    assert not path.exists()
    db = sqlite3.connect(path)
    schema.init_node(db)
    schema.insert(db, "heartbeats", history(), node=config.NODE)
    db.execute("INSERT INTO heartbeats (node, ts) VALUES ('another', ?)", (NOW,))
    db.commit()
    assert assess(band._rows(6)) == "degraded"
    db.close()


def test_bounded_status(tmp_path, monkeypatch):
    status = tmp_path / "status.json"
    monkeypatch.setattr(band_status, "STATUS", status)
    assert band_status.current(NOW) is None
    status.write_text(json.dumps({"state": "trial", "reason": "degraded", "ts": NOW, "ticket": "sensitive"}))
    os.utime(status, (NOW, NOW))
    assert "ticket" not in band_status.current(NOW + 1)
    assert band_status.current(NOW + 301) is None
    status.unlink()
    status.symlink_to(tmp_path / "unknown")
    assert band_status.current(NOW) is None


def test_health_check_uses_only_hub_no_credentials(monkeypatch):
    connect = Mock()
    socket = connect.return_value
    response = socket.getresponse.return_value
    response.status, response.read.return_value = 200, b'{"ok":true}'
    monkeypatch.setattr(band.http.client, "HTTPConnection", connect)
    monkeypatch.setattr(config, "HUBS", [("http://100.64.0.1:8765/ingest", "must-never-send")])
    assert band._hub_up()
    connect.assert_called_once_with("100.64.0.1", 8765, timeout=3)
    socket.request.assert_called_once_with("GET", "/health")
    response.status = 302
    assert not band._hub_up()
    monkeypatch.setattr(config, "HUBS", [])
    assert not band._hub_up()
