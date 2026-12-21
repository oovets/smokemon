"""Run the SSH worker against an isolated tree with no external commands."""

import json
import os
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from scripts import migration_node as worker
from smokemon import config, enroll

HUB = "http://100.64.10.1:8765"
LAB = "http://100.64.10.2:8765"
REQ = dict(node="field-1", ip="100.64.10.3", legacy=True, test=False, site="Örebro", hub=HUB, test_hub=LAB)


def create(name, data=""):
    path = worker.ROOT / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data)
    return path


def env(url=HUB, service="smokemon"):
    return ("SMOKEMON_NODE=field-1\nSMOKEMON_HUB_URL=" + url + "/ingest\n"
            + "SMOKEMON_DB=/var/lib/" + service + "/node.db\nSMOKEMON_HUB_SECRET=private\n")


def archive(version):
    with zipfile.ZipFile(create("usr/local/lib/smokemon.pyz"), "w") as archive:
        archive.writestr("smokemon/__init__.py", f'__version__ = "{version}"\n')


def _ip(*args):
    if args[0] == "addr":
        return [{"addr_info": [{"local": REQ["ip"]}]}]
    return [{"dev": "wlp2s0" if args[-1] == "1.1.1.1" else "tailscale0"}]


@pytest.fixture
def machine(monkeypatch, tmp_path):
    monkeypatch.setattr(worker, "ROOT", tmp_path.resolve())
    monkeypatch.setattr(worker, "ROOT_UID", os.geteuid())
    (worker.ROOT / "run/systemd/system").mkdir(parents=True)
    create("run/smokemon-migration.lock")
    create(worker.OLD_ENV, env())
    create("etc/smokemon.sha", "marker")
    create(worker.UNIT + "smokemon.service")
    archive("0.18.0")
    for suffix in ("", "-wal", "-shm", "-journal"):
        create("var/lib/smokemon/node.db" + suffix)
        create("var/lib/smokemon/node.db.old-v0" + suffix)
    create("var/lib/smokemon/unrelated.db", "untouched")
    monkeypatch.setattr(worker, "_ip", _ip)
    ctl = Mock(side_effect=lambda *cmd: cmd[0] not in ("is-active", "is-enabled"))
    monkeypatch.setattr(worker, "_systemctl", ctl)
    sock = MagicMock()
    sock.gethostname.return_value = REQ["node"]
    tcp = sock.socket.return_value.__enter__.return_value
    tcp.connect_ex.return_value = 0
    monkeypatch.setattr(worker, "socket", sock)
    return SimpleNamespace(ctl=ctl, tcp=tcp)


def files():
    return {str(p.relative_to(worker.ROOT)): p.read_bytes() if p.is_file() else None
            for p in worker.ROOT.rglob("*")}


def test_read_only_probe(machine):
    before = files()
    reply = worker.run(REQ)
    assert reply["status"] == "ready" and reply["tcp"] and reply["wifi"] and reply["python"]
    machine.tcp.connect_ex.assert_called_once_with(("100.64.10.1", 8765))
    assert files() == before and all(c.args[0] in ("is-active", "is-enabled") for c in machine.ctl.call_args_list)
    machine.tcp.connect_ex.return_value = 111
    assert worker.run(REQ)["status"] == "blocked" and not worker.run(REQ)["tcp"]
    assert files() == before


@pytest.mark.parametrize("changes", [
    {"ip": "100.64.0.4"}, {"hub": "http://hostname:8765"}, {"hub": "http://100.64.0.4:8765"},
    {"node": "someone-else"}, {"test": True}, {"legacy": False}, {"phase": "typo"}, {"phase": "install"},
])
def test_bad_request_no_service_changes(machine, changes):
    before = files()
    assert worker.run(REQ | changes)["status"] == "blocked"
    assert all(c.args[0] in ("is-active", "is-enabled") for c in machine.ctl.call_args_list)
    assert files() == before


@pytest.mark.parametrize("kind", ["unit", "hub", "router", "fanout", "custom", "unrecognized", "symlink", "future"])
def test_protect_other_installations(machine, kind):
    if kind == "unit":
        create(worker.UNIT + "smokemon-hub.service")
    elif kind == "hub":
        create("var/lib/smokemon/hub.db")
    elif kind == "router":
        create("etc/openwrt_release")
    elif kind == "fanout":
        create(worker.OLD_ENV, env() + f"SMOKEMON_HUB_URLS={HUB};{LAB}\n")
    elif kind == "custom":
        create(worker.OLD_ENV, env().replace("node.db", "elsewhere.db"))
    elif kind == "unrecognized":
        create(worker.NEW_ENV, env(HUB, "smokemon-node"))
    elif kind == "symlink":
        (worker.ROOT / "var/lib/smokemon/node.db").unlink()
        (worker.ROOT / "var/lib/smokemon/node.db").symlink_to("unrelated.db")
    else:
        archive("0.25.0")
    reply = worker.run(REQ)
    assert reply["status"] == "blocked" and "private" not in repr(reply)


def test_mixed_installation_resumable_cleanup(machine):
    create(worker.DESK_ENV, env(LAB, "smokemon-desk"))
    create("var/lib/smokemon-desk/node.db", "desk history")
    create("var/lib/smokemon-update/job.json", "old job")
    create(worker.UNIT + "smokemon-desk.service")
    create(worker.UNIT + "smokemon-update.timer")
    req = REQ | {"test": True, "phase": "retire"}
    assert worker.run(REQ)["status"] == "blocked"
    assert worker.run(req | {"phase": "probe"})["status"] == "ready"
    machine.ctl.side_effect = lambda *cmd: cmd[0] not in ("is-active", "is-enabled") and cmd[-1] != "smokemon.service"
    assert worker.run(req)["status"] == "blocked"
    assert (worker.ROOT / worker.OLD_ENV).exists()
    machine.ctl.side_effect = lambda *cmd: cmd[0] not in ("is-active", "is-enabled")
    machine.tcp.connect_ex.return_value = 111
    assert worker.run(req)["status"] == worker.run(req)["status"] == "retired"
    assert all(not (worker.ROOT / p).exists() for p in (*worker.LEGACY_FILES, *worker.DESK_FILES))
    assert (worker.ROOT / "var/lib/smokemon/unrelated.db").read_text() == "untouched"
    assert (worker.ROOT / worker.STATE / "desk/smokemon-desk/node.db").read_text() == "desk history"
    assert (worker.ROOT / worker.STATE).stat().st_mode & 0o077 == 0
    assert worker.run(req | {"test": False})["status"] == "blocked"


def test_dormant_test_hub_and_local_legacy_deployment(machine, monkeypatch):
    dest = "http://100.64.10.1:9111"
    req = REQ | {"legacy": False, "test": True, "hub": dest}
    old_db = create("var/lib/smokemon/hub.db", "dormant hub")
    old_unit = create(worker.UNIT + "smokemon-hub.service", "dormant unit")
    create(worker.OLD_ENV, env(dest) + f"SMOKEMON_HUB_URLS={dest};{dest}/ingest\n")
    create(worker.DESK_ENV, env(LAB, "smokemon-desk"))
    show = Mock(return_value="ActiveState=inactive\nUnitFileState=disabled\n")
    monkeypatch.setattr(worker.subprocess, "check_output", show)
    reply = worker.run(req)
    assert reply["status"] == "ready" and reply["legacy_found"]
    machine.tcp.connect_ex.assert_called_once_with(("100.64.10.1", 9111))
    for role in ("is-active", "is-enabled"):
        with monkeypatch.context() as patch:
            patch.setattr(worker, "_systemctl", lambda *args, role=role: args[0] == role)
            assert worker.run(req)["status"] == "blocked"
    create("etc/smokemon-hub.env")
    assert worker.run(req)["status"] == "blocked"
    (worker.ROOT / "etc/smokemon-hub.env").unlink()
    assert worker.run(req | {"phase": "retire"})["status"] == "retired"
    assert old_db.read_text() == "dormant hub" and old_unit.read_text() == "dormant unit"
    assert not (worker.ROOT / worker.OLD_ENV).exists()


def test_retries_install_with_private_pipe(machine, monkeypatch):
    legacy = env().replace("SMOKEMON_HUB_URL=", "SMOKEMON_HUB_URLS=").replace("/ingest", "")
    create(worker.OLD_ENV, legacy)
    assert worker.run(REQ | {"phase": "retire"})["status"] == "retired"
    monkeypatch.setattr(config, "ENROLL_ARCHIVE", str(create("release.pyz", "fixture")))
    monkeypatch.setattr(config, "PUBLIC_URL", HUB)
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {HUB})
    monkeypatch.setattr(config, "UPDATE_ADMINS", {"100.64.1.1"})
    request = REQ | {"phase": "install", "code": "some_secret", "installer": enroll.download(True).decode()}

    codes = []

    def install(args, **kw):
        assert request["code"] not in repr(args) and request["code"].encode() not in kw["input"]
        assert "--code-file" in args and REQ["site"] in args and REQ["node"] in args
        codes.append(os.read(kw["pass_fds"][0], 1024).decode())
        if len(codes) == 1:
            raise OSError("private some_secret")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(worker.subprocess, "run", install)
    reply = worker.run(request)
    assert reply["status"] == "blocked" and "some_secret" not in json.dumps(reply)
    assert worker.run(request)["status"] == "installed"
    assert codes == ["some_secret", "some_secret"]
    create(worker.NEW_ENV, env(HUB, "smokemon-node"))
    machine.ctl.side_effect = lambda *args: args[-1] in ("smokemon-node.service", "smokemon-update.timer")
    assert worker.run(request)["status"] == "current"
    assert worker.run(REQ | {"phase": "retire"})["status"] == "current"
    assert len(codes) == 2
