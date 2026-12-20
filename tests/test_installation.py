"""Exercise the actual generated wrapper and archive, without root, systemd or network."""

import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from deploy.install_config import generate

ROOT = Path(__file__).resolve().parents[1]


def test_fresh_hub_uses_retention_but_existing_installations_opt_in(tmp_path):
    env, wrapper = tmp_path / "env", tmp_path / "smoke"
    generate("hub", env, tmp_path, "/agent", wrapper, "127.0.0.1", {})
    assert "SMOKEMON_HUB_RETENTION_DAYS=90" in env.read_text()
    assert "SMOKEMON_HUB_RETENTION_DAYS=90" in wrapper.read_text()
    assert "SMOKEMON_HUB_BIND=127.0.0.1" in env.read_text()
    assert "SECRET" not in wrapper.read_text()
    secret = env.read_text().split("SMOKEMON_HUB_SECRET=")[1].splitlines()[0]
    assert len(secret) >= 32 and secret not in wrapper.read_text()
    env.unlink()
    (tmp_path / "hub.db").touch()
    generate("hub", env, tmp_path, "/agent", wrapper, "127.0.0.1", {})
    assert "RETENTION" not in env.read_text()


def test_upgrades_keep_settings_and_secrets(tmp_path):
    env, wrapper = tmp_path / "env", tmp_path / "smoke"
    existing = ("# operator settings\nSMOKEMON_NODE=sensor\nSMOKEMON_HUB_SECRET=sampleSecretValue\n"
                "SMOKEMON_HUB_BIND=10.1.1.2\nSMOKEMON_SITE=site-1\nSMOKEMON_NOTIFY_URL=custom\n"
                "SMOKEMON_DB=/srv/data/node.db\nSMOKEMON_HUB_URLS=https://a/ingest;https://b/ingest\n")
    env.write_text(existing)
    generate("hub", env, tmp_path, "/agent", wrapper, "127.0.0.1", {})
    assert existing in env.read_text() and "RETENTION" not in env.read_text()
    generate("node", env, tmp_path, "/agent", wrapper, "127.0.0.1", {"SMOKEMON_SITE": "site-2"})
    text = env.read_text()
    assert "site-2" in text and "site-1" not in text and "SMOKEMON_HUB_SECRET=sampleSecretValue" in text
    assert "SMOKEMON_HUB_URLS=https://a/ingest;https://b/ingest" in text
    assert "/srv/data/node.db" in wrapper.read_text() and "sampleSecretValue" not in wrapper.read_text()
    assert "custom" not in wrapper.read_text() and "https://" not in wrapper.read_text()


def test_invalid_transport_before_config_replacement(tmp_path):
    env = tmp_path / "env"
    env.write_text("SMOKEMON_HUB_SECRET=existing\n")
    with pytest.raises(SystemExit, match="refusing to ship"):
        generate("node", env, tmp_path, "/agent", tmp_path / "smoke", "127.0.0.1",
                 {"SMOKEMON_HUB_URL": "http://example.invalid:8765/ingest"})
    assert env.read_text() == "SMOKEMON_HUB_SECRET=existing\n"


def test_installed_hub_command_is_cli_and_errors_propagate(tmp_path):
    env, wrapper = tmp_path / "env", tmp_path / "smoke"
    app = tmp_path / "smokemon.pyz"
    subprocess.run(["bash", ROOT / "scripts/build-pyz.sh", app], check=True)
    with zipfile.ZipFile(app) as archive:
        assert "smokemon/static/dashboard.html" in archive.namelist()
        assert "smokemon/probes/apps.py" in archive.namelist()
        assert not any(n.startswith(("tests/", "docs/")) for n in archive.namelist())
    generate("node", env, tmp_path, str(app), wrapper, "127.0.0.1", {})
    runtime = {k: v for k, v in os.environ.items() if not k.startswith("SMOKEMON_")}
    runtime.update(SMOKEMON_ENV_FILE=str(env), SMOKEMON_HUB_BIND="127.0.0.1", SMOKEMON_HUB_PORT="0")
    result = subprocess.run(["sh", wrapper, "hub"], cwd=tmp_path, env=runtime, text=True,
                            capture_output=True, timeout=5)
    assert result.returncode == 0 and "local-only" in result.stdout
    result = subprocess.run([sys.executable, app, "hub", "--help"], cwd=tmp_path, env=runtime, text=True,
                            capture_output=True, timeout=5)
    assert result.returncode == 0 and "smoke hub" in result.stdout
    result = subprocess.run(["sh", wrapper, "incident", "absent"], cwd=tmp_path, env=runtime, text=True,
                            capture_output=True, timeout=5)
    assert result.returncode == 1 and "no hub DB" in result.stderr


def test_fleet_plan_is_redacted_and_preserves_existing_data():
    result = subprocess.run(["bash", ROOT / "scripts/fleet-reprovision.sh", "--hub-url",
                             "https://example.invalid/ingest", "--secret", "TEST_SECRET", "test-node"],
                            text=True, capture_output=True, check=True, timeout=5)
    assert "DRY RUN" in result.stderr and "TEST_SECRET" not in result.stderr
    assert "purge=0" in result.stderr and "rm -rf" not in result.stderr
    assert "journalctl --vacuum" not in result.stderr
