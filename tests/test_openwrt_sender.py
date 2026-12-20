"""Run the OpenWrt sender on simulated BusyBox output without network traffic."""

import json
import os
import subprocess
from pathlib import Path

import pytest

SENDER = Path(__file__).resolve().parents[1] / "deploy/openwrt/sender.sh"


def run_sender(tmp_path, scenario, iface="pppoe-wan", gateway="192.0.2.1"):
    # The ucode wrapper receives the timeout and the argv to execute. Keep all
    # probes in the test process and record the actual ping options.
    wrapper = tmp_path / "ucode"
    wrapper.write_text(r"""#!/bin/sh
shift 4
case "$1" in
    ucode) printf '%s\n' "$BODY"; exit 0 ;;
    nslookup) printf 'Name: sample\nAddress: sample\n'; exit 0 ;;
    ping) echo "$@" >> "$TRACE" ;;
    *) exit 127 ;;
esac
count=$(wc -l < "$TRACE" | tr -d ' ')
case "$SCENARIO:$count" in
    error:2) echo 'ping: bind: no device' >&2; exit 1 ;;
    timeout:1) exit 124 ;;
    partial:2|*:4|*:5|*:6)
        echo '1 packets transmitted, 0 packets received, 100% packet loss'
        exit 1 ;;
    *:1) ms=50.001 ;;
    *:2) ms=2.999 ;;
    *:3) ms=50.000 ;;
esac
echo "64 bytes from test: seq=0 ttl=64 time=$ms ms"
echo '1 packets transmitted, 1 packets received, 0% packet loss'
""")
    wrapper.chmod(0o755)
    jsonfilter = tmp_path / "jsonfilter"
    jsonfilter.write_text("""#!/usr/bin/env python3
import sys, json
print(json.load(sys.stdin)[sys.argv[2][2:]] or '')
""")
    jsonfilter.chmod(0o755)
    trace = tmp_path / "pings"
    trace.touch()
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}", SMOKEMON_DESK="192.0.2.2",
               SMOKEMON_TARGET="203.0.113.1", TRACE=str(trace), SCENARIO=scenario,
               BODY=json.dumps({"ping_iface": iface, "ping_gateway": gateway}))
    result = subprocess.run(["/bin/sh", str(SENDER), "--sample"], env=env, text=True, capture_output=True,
                            timeout=10, check=True)
    return json.loads(result.stdout), trace.read_text().splitlines()


def test_sender_uses_one_path_and_per_request_timeout(tmp_path):
    metrics, calls = run_sender(tmp_path, "ok")
    assert calls == [f"ping -4 -I pppoe-wan -c 1 -W 1 {ip}" for ip in ["203.0.113.1"] * 3 + ["192.0.2.1"] * 3]
    assert metrics["ping_timeout_ms"] == 1000 and metrics["ping_late_ms"] == 50
    assert metrics["ping_loss_pct"] == 0 and metrics["ping_late_pct"] == pytest.approx(100 / 3, abs=0.0001)
    assert metrics["ping_rtt_ms"] == 50 and metrics["ping_rtt_mean_ms"] == pytest.approx(103 / 3, abs=0.0001)
    assert metrics["ping_gateway_loss_pct"] == 100 and metrics["ping_gateway_late_pct"] == 0


def test_sender_denominator_is_sent(tmp_path):
    metrics, calls = run_sender(tmp_path, "partial", gateway=None)
    assert len(calls) == 3 and metrics["ping_gateway_loss_pct"] is None
    assert metrics["ping_loss_pct"] == metrics["ping_late_pct"] == pytest.approx(100 / 3, abs=0.0001)
    assert metrics["ping_rtt_ms"] == pytest.approx(50.0005)


@pytest.mark.parametrize("scenario", ["timeout", "error", "down"])
def test_sender_missing_probes_are_unknown(tmp_path, scenario):
    params = {"iface": None, "gateway": None} if scenario == "down" else {}
    metrics, calls = run_sender(tmp_path, scenario, **params)
    assert metrics["ping_loss_pct"] is None and metrics["ping_late_pct"] is None and metrics["ping_rtt_ms"] is None
    if scenario == "down":
        assert not calls and metrics["ping_gateway_loss_pct"] is None
