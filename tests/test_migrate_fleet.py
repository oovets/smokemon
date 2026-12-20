"""Controller tests. Never call SSH, systemd or a real hub."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import migrate_fleet as fleet

HUB = "http://100.64.1.1:8765"
TEST = "http://100.64.1.2:8765"


def peer(n, online=True):
    return [{"ID": f"dev{n}", "TailscaleIPs": [f"100.64.1.{n}"], "Online": online}]


def report(name, version="0.18.0", **kw):
    return dict(node=name, heartbeat=dict(ver=version), **kw)


@pytest.fixture
def sample():
    peers = {"old": peer(4), "test": peer(5), "both": peer(6), "offline": peer(7, False),
             "router": peer(8), "hub": peer(1), "no-login": peer(9)}
    legacy = [report(n) for n in ("hub", "old", "both", "offline", "no-login")] + [dict(node="ghost")]
    desk = [report("both", site="Test lab"), report("test"), report("router", "openwrt/0.22.0")]
    clients = [dict(Name=n, NodeClass="jetson-jp6", Status="down") for n in ("both", "old", "offline", "other")]
    plan = fleet.inventory(HUB, TEST, "hub", peers, legacy, desk, clients,
                           {"old": ("Shop 1", "registry"), "both": ("Shop 2", "registry")}, {"test": "user"})
    fleet.waves(plan["rows"])
    return plan, peers, {r["node"]: r for r in plan["rows"]}


def opts(**changes):
    values = dict(only=[], wave=None, hub=HUB, test_hub=TEST, users={})
    values.update(changes)
    return SimpleNamespace(**values)


def test_scope_and_explicit_site_override(sample):
    plan, _, rows = sample
    assert len(plan["rows"]) == 9
    assert rows["old"]["site"] == "Shop 1"
    assert rows["both"]["legacy"] and rows["both"]["test"]
    assert rows["both"]["site"] == "Test lab"
    assert rows["test"]["wave"] == "pilot"  # not in Nomad
    assert rows["router"]["role"] == "router" and rows["hub"]["role"] == "hub"
    assert rows["ghost"]["status"] == rows["other"]["status"] == "excluded"
    assert rows["offline"]["wave"] == "return"
    assert rows["no-login"]["status"] == "blocked"


def test_duplicate_identity_and_aliases(sample, monkeypatch):
    status = dict(BackendState="Running", Self=dict(HostName="hub", **peer(1)[0]), Peer={
        "n": dict(HostName="factory", DNSName="shop.net.", **peer(2)[0])})
    monkeypatch.setattr(fleet, "command", lambda *args: json.dumps(status))
    _, peers = fleet.identities(HUB)
    assert fleet.peer_info(peers, "shop")["device"] == "dev2"
    assert fleet.peer_info(peers, "factory")["device"] == "dev2"
    plan = fleet.inventory(HUB, TEST, "hub", peers, [report("factory")], [report("shop")],
                           [dict(Name="factory")], {}, {"factory": "a", "shop": "b"})
    assert all(r["status"] == "blocked" for r in plan["rows"])
    assert fleet.peer_info({"test": peer(1) + peer(2)}, "test") is None
    with pytest.raises(ValueError):
        fleet.keyed([report("a"), report("a")], "node")


def test_pilot_covers_radio_platform_and_desk():
    rows = [dict(node=f"n{i:02}", status="ready", role="linux", test=i == 28, wifi=i == 30,
                 platform="hailo-rpi5" if i == 29 else "jetson-jp6") for i in range(31)]
    fleet.waves(rows)
    assert [sum(r["wave"] == w for r in rows) for w in fleet.WAVES] == [5, 20, 6, 0]
    assert all(r["wave"] == "pilot" for r in rows[-3:])


def test_selection_rechecks_address_and_never_targets_unreviewed_host(sample):
    plan, peers, rows = sample
    rows["old"]["status"] = "ready"
    assert {r["node"] for r in fleet.selected(plan, opts(), "hub", peers)} == {"old", "offline"}
    for forbidden in ("ghost", "hub", "router", "other", "made-up"):
        with pytest.raises(ValueError):
            fleet.selected(plan, opts(only=[forbidden]), "hub", peers)
    peers["old"][0]["ID"] = "replacement"
    with pytest.raises(ValueError, match="identity"):
        fleet.selected(plan, opts(), "hub", peers)
    retry = opts(only=["no-login"], wave="return", users={"no-login": "user"})
    assert fleet.selected(plan, retry, "hub", peers)[0]["ssh_user"] == "user"


def test_dry_run_never_retires_or_issues_codes(sample, monkeypatch):
    plan, peers, _ = sample
    for func, value in [("identities", ("hub", peers)), ("legacy_jobs", ["smokemon-install"]),
                        ("command", "[]"), ("inventory", plan), ("fetch", '{"fleet":[]}')]:
        monkeypatch.setattr(fleet, func, Mock(return_value=value))
    probe = Mock(return_value={"status": "ready", "reason": ""})
    monkeypatch.setattr(fleet, "run_node", probe)
    fleet.plan_fleet(opts(probe=True, jobs=3), "worker", dict)
    assert probe.call_count == 3
    for call in probe.call_args_list:
        req = call.args[2]
        assert req["phase"] == "probe" and not {"installer", "code"}.intersection(req)
    assert fleet.command.call_args.args == ("nomad", "node", "status", "-json")


def test_report_and_default_cli(tmp_path, sample):
    plan, _, rows = sample
    plan["legacy_jobs"] = []
    rows["both"]["site"] = "=value"
    output = tmp_path / "out.json"
    fleet.save_report(plan, output)
    assert json.loads(output.read_text()) == plan
    assert "'=value" in output.with_suffix(".csv").read_text()
    with pytest.raises(ValueError):
        fleet.save_report(plan, output)
    argv = ["--hub", HUB, "--test-hub", TEST, "--output", str(output)]
    assert fleet.parser().parse_args(argv).apply is None
    with pytest.raises(SystemExit):
        fleet.parser().parse_args(argv + ["--dry-run", "--apply", "retire"])


def test_reject_automatic_reinstaller_before_any_changes(sample, monkeypatch, tmp_path):
    plan, peers, _ = sample
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    monkeypatch.setattr(fleet, "identities", lambda _: ("hub", peers))
    monkeypatch.setattr(fleet, "command", lambda *args: '[{"Summary":{"JobID":"smokemon-install","Summary":{}}}]')
    with pytest.raises(ValueError, match="periodic"):
        fleet.apply_plan(opts(plan=path, apply="retire"))


def test_install_resume_and_delivery_verification(sample, monkeypatch, tmp_path):
    plan, peers, rows = sample
    rows["old"]["status"] = "ready"
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    monkeypatch.setattr(fleet, "identities", lambda _: ("hub", peers))
    monkeypatch.setattr(fleet, "legacy_jobs", lambda: [])
    monkeypatch.setattr(fleet, "installer", lambda *args: "script")
    monkeypatch.setattr(fleet, "command", lambda *args: b"x" * 22)
    monkeypatch.setattr(fleet, "verified", lambda *args: {"old"})
    worker = Mock(side_effect=[dict(status="retired"), dict(status="installed")])
    monkeypatch.setattr(fleet, "run_node", worker)
    args = opts(plan=path, apply="install", jobs=1, release="sha", wave="pilot")
    assert fleet.apply_plan(args) == 0
    req = worker.call_args.args[2]
    assert req["site"] == "Shop 1" and req["code"] == "x" * 22 and req["phase"] == "install"
    worker.side_effect = [dict(status="current")]
    assert fleet.apply_plan(args) == 0
    assert worker.call_count == 3


def test_freshness_and_archive_must_both_match(monkeypatch):
    def fetch(url, path):
        if path == "/api/updates":
            return json.dumps(dict(release="abc", nodes=[dict(node=n, current="abc", online=True)
                                                        for n in ("ok", "stale")]))
        return json.dumps(dict(fleet=[dict(node=n, liveness="live", heartbeat={"ts": t}) for n, t in
                                      (("ok", 500), ("stale", 40), ("not-enrolled", 500))]))
    monkeypatch.setattr(fleet, "fetch", fetch)
    assert fleet.verified(HUB, "abc", 480) == {"ok"}
    with pytest.raises(ValueError):
        fleet.verified(HUB, "other", 480)
    monkeypatch.setattr(fleet, "fetch", lambda *args: b"wrong")
    with pytest.raises(ValueError, match="archive"):
        fleet.installer(HUB, hashlib.sha256(b"right").hexdigest())


def test_node_input_is_private(sample, monkeypatch):
    plan, _, rows = sample
    proc = Mock(return_value=SimpleNamespace(returncode=1, stderr=b"secret", stdout=b"secret"))
    monkeypatch.setattr(fleet.subprocess, "run", proc)
    request = fleet.node_request(rows["old"], plan, "install", code="secret")
    result = fleet.run_node("worker", "pi", request)
    assert b"secret" in proc.call_args.kwargs["input"]
    assert "secret" not in repr(proc.call_args.args) + repr(result)
    assert "-oStrictHostKeyChecking=yes" in proc.call_args.args[0]
