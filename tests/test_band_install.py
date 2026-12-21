"""Exercise the local opt-in installer without root, a radio or host systemd."""

import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "scripts/install-band.sh"
UNITS = ROOT / "deploy/systemd"


def test_band_privileges_and_recovery_are_isolated():
    unit = (UNITS / "smokemon-band.service").read_text()
    timer = (UNITS / "smokemon-band.timer").read_text()
    cmd = "/usr/bin/python3 -IB /usr/local/lib/smokemon-band.pyz band"
    assert f"ExecStart={cmd} tick" in unit and f"ExecStopPost={cmd} recover" in unit
    for line in ("Type=oneshot", "User=smokemon-node", "SupplementaryGroups=netdev", "CapabilityBoundingSet=",
                 "NoNewPrivileges=true", "ProtectSystem=strict", "StateDirectoryMode=0700",
                 "RuntimeDirectoryMode=0700", "RuntimeDirectoryPreserve=yes"):
        assert line in unit.splitlines()
    assert "network-online.target" not in unit and "Restart=" not in unit
    assert "OnActiveSec=1min" in timer and "OnUnitInactiveSec=2min" in timer
    assert "netdev" not in (ROOT / "smokemon/static/node.service").read_text()
    assert "smokemon-band" not in (ROOT / "smokemon/static/update-node.py").read_text()


@pytest.fixture
def install(tmp_path):
    for directory in ("run/systemd/system", "etc/systemd/system", "var/lib/smokemon-node",
                      "var/lib/smokemon-band", "usr/local/lib"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "etc/smokemon-node.env").touch()
    (tmp_path / "var/lib/smokemon-node/node.db").touch()
    archive = tmp_path / "reviewed.pyz"
    with zipfile.ZipFile(archive, "w") as app:
        app.writestr("__main__.py", "raise SystemExit(51)")
        for module in ("__main__", "band", "band_wpa", "band_status", "band_policy"):
            app.writestr(f"smokemon/{module}.py", "")

    script = INSTALL.read_text().replace("$EUID", "0").replace("/usr/bin/python3", '"$PYTHON"')
    for prefix in ("/run/", "/etc/", "/var/lib/", "/usr/local/"):
        script = script.replace(prefix, '"$SANDBOX"' + prefix)
    stubs = """
id() { echo 999; }
getent() { test "$*" = "group netdev"; }
wpa_cli() { exit 53; }
ip() { exit 54; }
flock() { :; }
systemctl() {
    echo "$*" >> "$SANDBOX/actions"
    case "$1 ${2:-}" in
        "is-active --quiet") [[ $3 == smokemon-node.service || -f "$SANDBOX/etc/systemd/system/$3" ]];;
        "show -p") echo "$STATE";;
    esac
}
install() {
    [[ $1 == -o && $2 == root && $3 == -g && $4 == root && $5 == -m ]] || exit 52
    shift 6
    if [[ $1 == -- ]]; then shift; fi
    cp "$@"
}
mv() { command mv "$3" "$4"; }
"""

    def run(state="inactive"):
        env = dict(os.environ, PYTHON=sys.executable, STATE=state, SANDBOX=str(tmp_path))
        return subprocess.run(["bash", "-c", stubs + script, INSTALL, archive], text=True, capture_output=True,
                              env=env, timeout=10)

    return run


def test_installs_pinned_copy_and_only_starts_timer(install, tmp_path):
    for _ in range(2):
        install().check_returncode()
    actions = (tmp_path / "actions").read_text().splitlines()
    assert actions.count("enable --now smokemon-band.timer") == 2
    assert all("smokemon-node" not in cmd for cmd in actions if not cmd.startswith("is-active"))
    assert (tmp_path / "usr/local/lib/smokemon-band.pyz").read_bytes() == (tmp_path / "reviewed.pyz").read_bytes()
    assert not (tmp_path / "usr/local/lib/smokemon-node.pyz").exists()
    for suffix in ("service", "timer"):
        name = f"smokemon-band.{suffix}"
        assert (tmp_path / "etc/systemd/system" / name).read_bytes() == (UNITS / name).read_bytes()


@pytest.mark.parametrize("reason", ["active", "activating", "deactivating", "pending", "old"])
def test_does_not_replace_worker_during_recovery_or_with_old_archive(install, tmp_path, reason):
    install().check_returncode()
    deployed = tmp_path / "usr/local/lib/smokemon-band.pyz"
    deployed.write_bytes(b"previous")
    (tmp_path / "actions").unlink()
    if reason == "pending":
        (tmp_path / "var/lib/smokemon-band/pending.json").touch()
    if reason == "old":
        with zipfile.ZipFile(tmp_path / "reviewed.pyz", "w") as app:
            app.writestr("__main__.py", "")
    assert install("inactive" if reason in ("pending", "old") else reason).returncode != 0
    assert deployed.read_bytes() == b"previous"
    actions = (tmp_path / "actions").read_text().splitlines()
    assert "stop smokemon-band.service" not in actions
    if reason != "old":
        assert actions[-1] == "start smokemon-band.timer"
