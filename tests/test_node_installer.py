"""Run the rendered bootstrap in an isolated filesystem without touching host services."""

import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from smokemon import config, enroll, schema, ship


@pytest.fixture
def installer(tmp_path, monkeypatch, hub_conn, request):
    archive = tmp_path / "hub.pyz"
    archive.write_bytes(b"test release")
    monkeypatch.setattr(config, "ENROLL_ARCHIVE", str(archive))
    monkeypatch.setattr(config, "PUBLIC_URL", "http://127.0.0.1:8765")
    monkeypatch.setattr(sys, "argv", ["-"])
    monkeypatch.setattr(config, "WEB_INVITE_ORIGINS", {config.PUBLIC_URL})
    monkeypatch.setattr(config, "UPDATE_ADMINS", {"127.0.0.1"} if getattr(request, "param", ()) else set())
    script = enroll.download(True).decode()
    source = script.split("<<'SMOKEMON_PY'\n", 1)[1].split("\nSMOKEMON_PY\n", 1)[0]
    app = {"__name__": "installer_fixture"}
    with patch("os.path.lexists", side_effect=lambda path: path in getattr(request, "param", ())):
        exec(compile(source, "install-node.sh", "exec"), app)
    app["UPDATE_FILES"] = {tmp_path / os.path.basename(path): data for path, data in app["UPDATE_FILES"].items()}
    for name in ("LOCK", "PENDING", "ENV", "CLI", "AGENT", "UNIT_PATH", "DB", "DATA"):
        app[name] = tmp_path / app[name].name

    # Request and registration use the real grant logic. No data leaves this process.
    def send(path, payload=None):
        if path == "/install/smokemon.pyz":
            return 200, archive.read_bytes()
        assert path == "/api/enroll"
        status, response = enroll.register(hub_conn, payload)
        return status, json.dumps(response).encode()

    def command(*cmd):
        if cmd[:2] == ("systemctl", "enable") and cmd[-1] == app["SERVICE"]:
            node = config._read_env_file(app["ENV"])["SMOKEMON_NODE"]
            with closing(sqlite3.connect(app["DB"])) as db:
                schema.init_node(db)
                ship.init_state(db)
                schema.insert_one(db, "heartbeats", {"ts": time.time(), "interval_s": 300}, node=node)
                ship._set_last(db, config.hub_dest(app["DEST"]), "heartbeats", 1)
                db.commit()

    account = SimpleNamespace(pw_uid=999, pw_gid=999, pw_shell="/usr/sbin/nologin")
    app.update(
        os=SimpleNamespace(fchown=Mock(), fchmod=os.fchmod, replace=os.replace, fsync=os.fsync,
                           setgroups=Mock(), setuid=Mock(), setgid=Mock()),
        pwd=SimpleNamespace(getpwnam=lambda _: account),
        grp=SimpleNamespace(getgrnam=lambda _: SimpleNamespace(gr_gid=999)),
        run=Mock(side_effect=command),
        subprocess=SimpleNamespace(call=lambda _: 0),
        socket=SimpleNamespace(gethostname=lambda: "workstation.example"),
        request=Mock(side_effect=send),
    )
    return app


def test_new_node_acknowledged_and_rerun_preserves_identity(installer, hub_conn, capsys):
    app = installer
    code = enroll.issue(hub_conn, uses=1, site="Home lab")
    prompt = Mock(return_value=code)
    app["getpass"] = SimpleNamespace(getpass=prompt, GetPassWarning=Warning)
    app["main"]()
    prompt.assert_called_once()
    settings = config._read_env_file(app["ENV"])
    key = settings["SMOKEMON_HUB_SECRET"]
    assert enroll.lookup(hub_conn, key) == "workstation"
    assert settings["SMOKEMON_SITE"] == "Home lab"
    assert settings["SMOKEMON_HUB_URL"] == "http://127.0.0.1:8765/ingest"
    assert app["ENV"].stat().st_mode & 0o777 == 0o640
    assert not app["PENDING"].exists()
    assert app["AGENT"].read_bytes() == b"test release"
    assert b"AmbientCapabilities=CAP_NET_RAW" in app["UNIT_PATH"].read_bytes()
    app["request"].reset_mock()
    app["run"].reset_mock()
    app["main"]()
    app["request"].assert_not_called()
    app["run"].assert_called_once_with("systemctl", "is-active", "--quiet", "smokemon-node")
    assert config._read_env_file(app["ENV"]) == settings
    output = capsys.readouterr().out
    assert "OK  workstation" in output
    public = output + app["CLI"].read_text() + app["UNIT_PATH"].read_text()
    assert code not in public and key not in public
    assert "desk" not in public
    assert app["CLI"].name == "smoke-node"
    assert app["UNIT_PATH"].name == "smokemon-node.service"
    assert app["ENV"].name == "smokemon-node.env"
    assert "User=smokemon-node" in public


@pytest.mark.parametrize("installer,service", [
    (["/etc/.smokemon-desk.pending"], "smokemon-desk"),
    (["/etc/.smokemon-node.pending"], "smokemon-node"),
], indirect=["installer"])
def test_resume_enrollment_and_bind_updater_to_same_service(installer, service, hub_conn, tmp_path):
    app = installer
    key = "smn1_" + "f" * 64
    app["PENDING"].write_text(json.dumps({"hub": app["HUB"], "key": key}))
    code = tmp_path / "grant"
    code.write_text(enroll.issue(hub_conn, uses=1))
    app["sys"].argv += ["--code-file", str(code)]
    app["main"]()
    assert app["SERVICE"] == service
    assert app["ENV"].name == service + ".env"
    assert config._read_env_file(app["ENV"])["SMOKEMON_HUB_SECRET"] == key
    assert f"User={service}" in app["UNIT_PATH"].read_text()
    assert f"/etc/{service}.env" in (tmp_path / "smokemon-update.service").read_text()
    ns = {"__name__": "updater_fixture"}
    exec((tmp_path / "smokemon-update.py").read_text(), ns)
    assert ns["SERVICE"] == service
    assert str(ns["DB"]) == f"/var/lib/{service}/node.db"
    for path in ("AGENT", "ENV", "LOCK"):
        assert ns[path].name == app[path].name


@pytest.mark.parametrize("installer", [["/etc/smokemon-desk.env"]], indirect=True)
def test_existing_desk_registration_cannot_be_overwritten(installer):
    app = installer
    assert app["ENV"].name == "smokemon-desk.env"
    original = "SMOKEMON_NODE=lab\nSMOKEMON_HUB_URL=http://127.0.0.1:8888/ingest\n"
    app["ENV"].write_text(original)
    with pytest.raises(SystemExit, match="Existing settings"):
        app["main"]()
    assert app["ENV"].read_text() == original
    app["request"].assert_not_called()
    app["run"].assert_not_called()
    assert all(not path.exists() for path in app["UPDATE_FILES"])


def test_conflicting_service_layouts_are_rejected(installer):
    with (patch.dict(installer, os=os), patch("os.path.lexists", return_value=True),
          pytest.raises(SystemExit, match="both node installations")):
        installer["service_name"]()


def test_lost_reply_resumes_with_private_key_and_no_remaining_uses(installer, hub_conn, tmp_path):
    app = installer
    code_file = tmp_path / "code"
    code_file.write_text(enroll.issue(hub_conn, uses=1, site="default"))
    app["sys"].argv += ["--code-file", str(code_file), "--node", "router2", "--site", "lab"]
    send = app["request"].side_effect

    def disconnect(path, data=None):
        status, body = send(path, data)
        if data and status == 200:
            raise ConnectionResetError
        return status, body

    app["request"].side_effect = disconnect
    with pytest.raises(ConnectionResetError):
        app["main"]()
    assert not app["ENV"].exists()
    assert app["PENDING"].stat().st_mode & 0o777 == 0o600
    key = json.loads(app["PENDING"].read_bytes())["key"]
    assert enroll.lookup(hub_conn, key) == "router2"
    code_file.unlink()
    app["request"].side_effect = send
    app["main"]()
    settings = config._read_env_file(app["ENV"])
    assert settings["SMOKEMON_HUB_SECRET"] == key
    assert settings["SMOKEMON_SITE"] == "lab"


def test_rejects_wrong_host_bad_download_and_existing_other_hub(installer, tmp_path):
    app = installer
    app["sys"].argv += ["--node", "bad\nnode"]
    with pytest.raises(SystemExit, match="Invalid hostname"):
        app["main"]()
    app["sys"].argv = ["-"]
    app["HUB"] = "http://100.64.10.11:8765"
    app["subprocess"].check_output = lambda *a, **k: b'[{"dev":"eth0"}]'
    with pytest.raises(SystemExit, match="Tailscale"):
        app["main"]()
    app["request"].assert_not_called()
    app["subprocess"].check_output = lambda *a, **k: b'[{"dev":"tailscale0"}]'
    (tmp_path / "hub.pyz").write_bytes(b"wrong release")
    with pytest.raises(SystemExit, match="checksum"):
        app["main"]()
    assert not app["ENV"].exists() and not app["PENDING"].exists()
    env = "SMOKEMON_NODE=other\nSMOKEMON_HUB_URL=http://127.0.0.1:8888/ingest\n"
    app["ENV"].write_text(env)
    with pytest.raises(SystemExit, match="Existing settings"):
        app["main"]()
    assert app["ENV"].read_text() == env
    app["run"].assert_not_called()


def test_refuses_stale_or_wrong_destination_ack(installer):
    app = installer
    with closing(sqlite3.connect(app["DB"])) as db:
        schema.init_node(db)
        ship.init_state(db)
        schema.insert_one(db, "heartbeats", {"ts": time.time(), "interval_s": 300}, node="box")
        ship._set_last(db, config.hub_dest("http://127.0.0.1:2222/ingest"), "heartbeats", 1)
        db.commit()
    app["time"] = SimpleNamespace(monotonic=Mock(side_effect=[0, 100]), time=time.time)
    with pytest.raises(SystemExit, match="No recent confirmation"):
        app["verify"]("box", 0)
    app["run"].assert_not_called()
