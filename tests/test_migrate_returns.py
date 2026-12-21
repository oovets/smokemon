"""Exercise the returning-host timer without SSH, Nomad, sudo or a live hub."""

import hashlib
import json
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import migrate_returns as timer

NOW = 1_800_000_000
HUB = "http://100.64.10.1:8765"
RELEASE = hashlib.sha256(b"release").hexdigest()


@pytest.fixture
def group(monkeypatch):
    rows = [dict(node=f"shop-{i:02}", device=f"id{i}", ip=f"100.64.10.{i + 10}", ssh_user="pi",
                 role="linux", legacy=True, test=False, wave="return", status="offline", site=f"Shop {i}")
            for i in range(54)]
    plan = dict(schema=timer.fleet.SCHEMA, hub=HUB, test_hub="http://100.64.10.2:8765", local="hub",
                rows=rows + [dict(rows[0], node="other", device="other", wave="", status="blocked")])
    raw = json.dumps(plan).encode()
    fingerprint = hashlib.sha256(raw).hexdigest()
    plan, selected = timer.roster(raw, fingerprint, 54)
    peers = {r["node"]: [dict(ID=r["device"], TailscaleIPs=[r["ip"]], Online=i == 0)]
             for i, r in enumerate(rows)}
    state = dict(plan=fingerprint, verified={}, retries={})
    archive = Mock()
    archive.stat.return_value = SimpleNamespace(st_uid=0, st_mode=0o100755)
    archive.is_file.return_value = True
    archive.read_bytes.return_value = b"release"
    claims = {}
    reports = {"/api/updates": dict(release=RELEASE, nodes=[]), "/api/fleet": dict(fleet=[])}

    def command(*args):
        if args == (*timer.INVITE, "--list"):
            return ("3 slots until later\n" + "".join(f"{n} {s}\n" for n, s in claims.items())).encode()
        assert args == (*timer.INVITE, "--uses", "1", "--minutes", "10")
        return b"x" * 22

    monkeypatch.setattr(timer.fleet, "identities", lambda _: ("hub", peers))
    monkeypatch.setattr(timer.fleet, "command", Mock(side_effect=command))
    monkeypatch.setattr(timer.fleet, "fetch", lambda hub, path: json.dumps(reports[path]).encode())
    monkeypatch.setattr(timer.fleet, "legacy_jobs", Mock(return_value=[]))
    monkeypatch.setattr(timer.fleet, "installer", Mock(return_value="fixture"))
    worker = Mock(side_effect=AssertionError("Unexpected node command"))
    monkeypatch.setattr(timer.fleet, "run_node", worker)

    def cycle(now=NOW, apply=True):
        timer.cycle(plan, selected, state, archive, apply, now)

    return SimpleNamespace(raw=raw, plan=plan, fingerprint=fingerprint, selected=selected, peers=peers, state=state,
                           archive=archive, claims=claims, reports=reports, worker=worker, cycle=cycle)


def test_original_54_only_and_pinned_plan(group):
    assert len(group.selected) == 54 and "other" not in group.selected
    with pytest.raises(ValueError, match="inventory changed"):
        timer.roster(group.raw + b" ", group.fingerprint, 54)
    with pytest.raises(ValueError, match="offline group"):
        timer.roster(group.raw, group.fingerprint, 53)
    group.plan["rows"][0]["status"] = "blocked"
    raw = json.dumps(group.plan).encode()
    with pytest.raises(ValueError, match="offline group"):
        timer.roster(raw, hashlib.sha256(raw).hexdigest(), 54)
    group.state["verified"]["other"] = {}
    with pytest.raises(ValueError, match="outside offline group"):
        group.cycle()


def test_missing_or_changed_peer_isolated_and_dry_run_read_only(group):
    del group.peers["shop-01"]
    group.peers["shop-02"][0].update(ID="replacement", Online=True)
    online, blocked = timer.select(group.plan, group.selected)
    assert [r["node"] for r in online] == ["shop-00"]
    assert set(blocked) == {"shop-01", "shop-02"}
    group.cycle(apply=False)
    timer.fleet.command.assert_not_called()
    group.worker.assert_not_called()
    assert not group.state["verified"] and not group.state["retries"]


def report(group, digest=RELEASE, age=300, online=True):
    group.claims["shop-00"] = "active"
    group.reports["/api/updates"]["nodes"] = [dict(node="shop-00", online=online, current=digest)]
    group.reports["/api/fleet"]["fleet"] = [dict(node="shop-00", liveness="live", heartbeat={"ts": NOW - age})]


def test_confirm_active_before_backoff_and_never_reinstall(group):
    report(group)
    group.state["retries"]["shop-00"] = dict(after=NOW + 60)
    group.cycle()
    group.cycle(NOW + 100)
    assert group.state["verified"] == {"shop-00": {"release": RELEASE, "ts": NOW}}
    assert not group.state["retries"]
    group.worker.assert_not_called()
    timer.fleet.installer.assert_not_called()


@pytest.mark.parametrize("changes", [dict(digest="wrong"), dict(age=600), dict(online=False)])
def test_incomplete_evidence_never_marks_done_or_retires_existing_name(group, changes):
    report(group, **changes)
    group.worker.side_effect = [dict(status="ready")]
    group.cycle()
    assert not group.state["verified"]
    assert group.state["retries"]["shop-00"]["status"] == "blocked"
    assert [c.args[2]["phase"] for c in group.worker.call_args_list] == ["probe"]
    timer.fleet.command.assert_called_once_with(*timer.INVITE, "--list")


def test_case_insensitive_fleet_collision_and_revoked_account(group):
    group.reports["/api/fleet"]["fleet"] = [dict(node="SHOP-00")]
    group.peers["shop-01"][0]["Online"] = True
    group.claims["shop-01"] = "revoked"
    group.worker.side_effect = [dict(status="ready")]
    group.cycle()
    group.worker.assert_called_once()
    assert group.worker.call_args.args[2]["node"] == "shop-00"
    assert group.worker.call_args.args[2]["phase"] == "probe"
    timer.fleet.command.assert_called_once_with(*timer.INVITE, "--list")
    assert not group.state["verified"]


def test_lost_ssh_after_registration_resumes_without_second_claim(group, capsys):
    group.worker.side_effect = [dict(status="ready"), dict(status="retired"),
                                subprocess.TimeoutExpired("sensitive", 360),
                                dict(status="retired"), dict(status="installed")]
    group.cycle()
    assert group.state["retries"]["shop-00"]["after"] == NOW + 60
    # The hub has accepted the saved key even though SSH never returned.
    group.claims["shop-00"] = "active"
    group.cycle(NOW + 59)
    assert group.worker.call_count == 3
    group.cycle(NOW + 60)
    requests = [c.args[2] for c in group.worker.call_args_list]
    assert [r["phase"] for r in requests] == ["probe", "retire", "install", "probe", "install"]
    assert requests[2]["code"] == "x" * 22 and requests[4]["code"] == "resume"
    assert not group.state["verified"]
    assert group.state["retries"]["shop-00"]["after"] == NOW + 60 + 360
    report(group, age=0)
    group.cycle(NOW + 65)
    assert "shop-00" in group.state["verified"] and not group.state["retries"]
    logged = capsys.readouterr().out + json.dumps(group.state)
    assert "sensitive" not in logged and "x" * 22 not in logged


def test_backoff_capped_and_unaffected_hosts_get_priority(group):
    group.worker.side_effect = lambda *_: dict(status="blocked", reason="SSH timeout")
    now = NOW
    for delay in (60, 120, 240, 480, 900, 900):
        group.cycle(now)
        assert group.state["retries"]["shop-00"]["after"] == now + delay
        now += delay
    for i in range(1, 10):
        group.peers[f"shop-{i:02}"][0]["Online"] = True
    group.worker.reset_mock()
    group.cycle(now)
    assert group.worker.call_count == 8
    assert all(c.args[2]["node"] != "shop-00" for c in group.worker.call_args_list)


def test_one_last_report_completes_group_and_rejects_replaced_state(group, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(timer, "os", SimpleNamespace(umask=Mock()))
    monkeypatch.setattr(timer, "time", SimpleNamespace(time=lambda: NOW))
    monkeypatch.setattr(sys, "argv", ["worker", "--plan-sha256", group.fingerprint, "--count", "54", "--apply"])
    (tmp_path / "plan.json").write_bytes(group.raw)
    state_path = tmp_path / "return-state.json"
    complete = tmp_path / "return-complete"
    state_path.write_text(json.dumps(dict(group.state, plan="other")))
    with pytest.raises(ValueError, match="Different migration"):
        timer.main()
    assert not complete.exists()
    group.state["verified"] = {name: {"ts": NOW - 500, "release": RELEASE}
                               for name in group.selected if name != "shop-00"}
    state_path.write_text(json.dumps(group.state))
    original = timer.cycle
    monkeypatch.setattr(timer, "cycle", lambda plan, rows, state, path, apply, now:
                        original(plan, rows, state, group.archive, apply, now))
    report(group)
    timer.main()
    assert complete.is_file() and len(json.loads(state_path.read_bytes())["verified"]) == 54
    assert not (tmp_path / "return-state.tmp").exists()
    group.worker.assert_not_called()
