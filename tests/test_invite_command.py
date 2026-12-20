"""Run the exact web command without network access or real privileges."""

import secrets
import subprocess

import pytest

from smokemon import enroll

URL = "http://100.80.90.10:8765"


@pytest.fixture
def run_command(tmp_path):
    def tool(name, body):
        path = tmp_path / name
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o755)

    tool("id", 'test "$1" = -u\necho "$USER_ID"')
    tool("sudo", """
        echo "$@" >sudo.args
        test "$1" = -n
        shift
        test "$RESULT" != denied || exit 7
        exec "$@"
    """)
    tool("curl", """
        echo "$@" >curl.args
        test "$RESULT" != empty || exit 0
        cat <<'INSTALL'
set -eu
test "$#" = 2 && test "$1" = --code-file || exit 8
cat "$2" >received
test "$RESULT" != rejected || exit 9
INSTALL
        test "$RESULT" != partial || exit 22
    """)

    def run(user_id, result="ok", shell="sh"):
        code = secrets.token_urlsafe(16)
        command = enroll.unattended_command(URL, code)
        assert len(command.splitlines()) == 1
        proc = subprocess.run(
            [shell, "-s"], cwd=tmp_path, text=True, input=command + "\n", timeout=5, capture_output=True,
            env={"PATH": f"{tmp_path}:/bin:/usr/bin", "USER_ID": str(user_id), "RESULT": result},
        )
        assert code not in proc.stdout + proc.stderr
        sudo = tmp_path / "sudo.args"
        assert sudo.exists() == bool(user_id)
        if sudo.exists():
            assert code not in sudo.read_text()
        curl = tmp_path / "curl.args"
        assert curl.exists() == (result != "denied")
        if curl.exists():
            assert curl.read_text().strip() == f"-qfsS --noproxy * --interface tailscale0 {URL}/install"
        received = tmp_path / "received"
        if result in {"ok", "rejected"}:
            assert received.read_text().strip() == code
        else:
            assert not received.exists()
        return proc.returncode

    return run


@pytest.mark.parametrize("user_id", [0, 1000])
@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_one_line_without_terminal(run_command, user_id, shell):
    assert run_command(user_id, shell=shell) == 0


@pytest.mark.parametrize("result,exit_code", [("denied", 7), ("empty", 1), ("partial", 22), ("rejected", 9)])
def test_failures_propagate_without_a_prompt(run_command, result, exit_code):
    assert run_command(1000, result) == exit_code


def test_reject_invalid_grant():
    with pytest.raises(ValueError):
        enroll.unattended_command(URL, "bad'code")
