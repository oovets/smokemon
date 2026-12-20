"""Exercise the administrator CLI without writing live keys to test output."""

import secrets
import sys

import pytest

from smokemon import config, enroll


@pytest.fixture
def admin(hub_db, hub_conn, monkeypatch, tmp_path, capsys):
    bundle = tmp_path / "hub.pyz"
    bundle.write_bytes(b"fixture")
    settings = tmp_path / "hub.env"
    master = secrets.token_hex(32)
    settings.write_text(f"SMOKEMON_ENROLL_ARCHIVE={bundle}\nSMOKEMON_PUBLIC_URL=http://100.80.90.10:8765\n"
                        f"SMOKEMON_HUB_DB={hub_db}\nSMOKEMON_HUB_SECRET={master}\n")
    monkeypatch.setattr(config, "ENV_FILE", str(settings))

    def command(*args):
        monkeypatch.setattr(sys, "argv", ["smoke-invite", *args])
        assert enroll.main() == 0
        out = capsys.readouterr().out
        assert master not in out
        return out
    return command


def test_grant_lifecycle(admin, hub_conn):
    output = admin("--site", "North", "--uses", "3", "--minutes", "45")
    assert "--interface tailscale0 http://100.80.90.10:8765/install | sudo bash" in output
    code = output.splitlines()[-1]
    key = "smn1_" + secrets.token_hex(32)
    status, reply = enroll.register(hub_conn, {"node": "lab01", "key": key, "code": code})
    assert status == 200 and reply["site"] == "North"
    rows = admin("--list")
    assert "lab01 active" in rows and "2 slots" in rows
    assert code not in rows and key not in rows
    assert code not in repr(hub_conn.execute("SELECT * FROM node_invites").fetchall())
    assert key not in repr(hub_conn.execute("SELECT * FROM node_credentials").fetchall())
    admin("--close")
    assert "slots" not in admin("--list")
    assert enroll.lookup(hub_conn, key) == "lab01"
    admin("--revoke", "lab01")
    assert enroll.lookup(hub_conn, key) is None
    assert "lab01 revoked" in admin("--list")


@pytest.mark.parametrize("arg,bad", [("--minutes", "0"), ("--uses", "101"), ("--site", "test\ninvalid")])
def test_bad_flags_issue_no_grant(admin, hub_conn, arg, bad):
    with pytest.raises(SystemExit):
        admin(arg, bad)
    assert not hub_conn.execute("SELECT 1 FROM node_invites").fetchall()


@pytest.mark.parametrize("url", ["http://example.org", "http://192.168.1.1:8765", "http://100.80.90.10:8765/'",
                                 "http://100.80.90.10:99999", "http://user@100.80.90.10"])
def test_untrusted_or_invalid_origin_disabled(tmp_path, url):
    archive = tmp_path / "ok.pyz"
    archive.touch()
    assert not enroll.enabled(url, str(archive))
    with pytest.raises(ValueError):
        enroll.unattended_command(url, secrets.token_urlsafe(16))
