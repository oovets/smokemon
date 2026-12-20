#!/usr/bin/env bash
# Linux integration check with real fping. Run as an ordinary user from the
# checkout, or pass a .pyz instead. No hub, database or external destination.
set -euo pipefail
source_path=${1:-"$(cd "$(dirname "$0")/.." && pwd)"}
outer=$(readlink /proc/self/ns/net)
exec unshare --user --map-root-user --net bash -eu -s -- "$outer" "$source_path" <<'ISOLATED'
test "$(readlink /proc/self/ns/net)" != "$1"
test "$(ip -o link show | wc -l)" = 1
ip link set lo up
tc qdisc add dev lo root netem delay 55ms
python3 -IB - "$2" <<'PY'
import os
import subprocess
import sys
import time

for name in list(os.environ):
    if name.startswith("SMOKEMON_"):
        del os.environ[name]
sys.path.insert(0, sys.argv[1])
from smokemon import config, ping_path
from smokemon.probes import ping

target = "127.0.0.1"
ping._path = ping_path.Path("lo", None, (target,))
assert config.PING_COUNT == 20 and config.PING_PERIOD == 50
assert config.PING_TIMEOUT_MS == 500 and config.PING_LATE_MS == 50

def check(label, late, lost):
    samples = ping._run_fping().get(target, [])
    run, _ = ping._build_run(time.time(), target, samples)
    print(label, {k: run[k] for k in ("sent", "recv", "rtt_median", "late_pct", "loss_pct")})
    assert run["sent"] == 20
    assert (run["late_pct"], run["loss_pct"]) == (late, lost)

# Loopback passes the queue twice, giving roughly 110 ms round trips.
check("500 ms deadline", 100, 0)
config.PING_TIMEOUT_MS = 50
check("50 ms deadline on the same path", 0, 100)
config.PING_TIMEOUT_MS = 500
for delay, label, loss in (("300ms", "deadline exceeded", 100), ("1ms", "recovered", 0)):
    subprocess.run(["tc", "qdisc", "change", "dev", "lo", "root", "netem", "delay", delay], check=True)
    check(label, 0, loss)
PY
ISOLATED
