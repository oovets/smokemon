"""Run the rendered bootstrap in an isolated filesystem without touching host services."""

import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from smokemon import config, enroll, schema, ship


@pytest.fixture
def installer(tmp_path, monkeypatch, hub_conn):
    archive = tmp_path / "hub.pyz"
    archive.write_bytes(b"test release")
    monkeypatch.setattr(config, "ENROLL_ARCHIVE", str(archive))
    monkeypatch.setattr(config, "PUBLIC_URL", "http://127.0.0.1:8765")
    monkeypatch.setattr(sys, "argv", ["-"])
    script = enroll.download(True).decode()
    source = script.split("<<'SMOKEMON_PY'\n", 1)[1].split("\nSMOKEMON_PY\n", 1)[0]
    app = {"__name__": "installer_fixture"}
    exec(compile(source, "install-node.sh", "exec"), app)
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
        if cmd[:2] == ("systemctl", "enable"):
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
    app["run"].assert_called_once_with("systemctl", "is-active", "--quiet", "smokemon-desk")
    assert config._read_env_file(app["ENV"]) == settings
    output = capsys.readouterr().out
    assert "OK  workstation" in output
    public = output + app["CLI"].read_text() + app["UNIT_PATH"].read_text()
    assert code not in public and key not in public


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
