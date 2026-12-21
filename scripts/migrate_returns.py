"""One pass over the original offline Linux nodes. Run as a module on the production hub."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from scripts import migrate_fleet as fleet

INVITE = ["sudo", "-n", "/usr/local/bin/smoke-invite"]


def roster(raw, fingerprint, count):
    if hashlib.sha256(raw).hexdigest() != fingerprint:
        raise ValueError("Migration inventory changed")
    plan = json.loads(raw)
    rows = [r for r in plan["rows"] if r["wave"] == "return"]
    if not rows or len(rows) != count or not all(
        r["role"] == "linux" and r["status"] == "offline" and r["legacy"] and not r["test"] for r in rows
    ):
        raise ValueError("Unexpected offline group")
    return plan, fleet.keyed(rows, "node")


def select(plan, names):
    local, peers = fleet.identities(plan["hub"])
    if local != plan["local"] or plan["schema"] != fleet.SCHEMA:
        raise ValueError("Wrong hub or inventory schema")
    online = []
    blocked = []
    for name in sorted(names):
        opts = SimpleNamespace(only=[name], wave="return", hub=plan["hub"], test_hub=plan["test_hub"], users={})
        try:
            row, = fleet.selected(plan, opts, local, peers)
        except ValueError:
            # Missing/renamed devices must not stall other stores.
            blocked.append(name)
            continue
        if row["online"]:
            online.append(row)
    return online, blocked


def credentials():
    result = {}
    for line in fleet.command(*INVITE, "--list").decode().splitlines():
        if re.fullmatch(r"[0-9]+ slots until .*", line):
            continue
        name, status = line.split()
        if status not in ("active", "revoked"):
            raise ValueError("Unexpected enrollment list")
        result[name] = status
    return result


def migrate(row, plan, worker, installer, reserved):
    def invoke(phase, **extra):
        return fleet.run_node(worker, row["ssh_user"], fleet.node_request(row, plan, phase, **extra))

    check = invoke("probe")
    if check["status"] not in ("ready", "retired"):
        return check
    if check["status"] == "ready" and reserved:
        return dict(status="blocked", reason="Name already reserved on hub")
    if reserved:
        # A retired node may have lost the enrollment response. The installer
        # first retries its saved key. Never authorize a second claim here.
        code = "resume"
    else:
        code = fleet.command(*INVITE, "--uses", "1", "--minutes", "10").decode().splitlines()[-1]
        if not re.fullmatch(r"[a-zA-Z0-9_-]{22}", code):
            return dict(status="blocked", reason="No valid installation code")
    if check["status"] == "ready":
        retired = invoke("retire")
        if retired["status"] != "retired":
            return retired
    return invoke("install", installer=installer, code=code)


def cycle(plan, group, state, archive, apply, now):
    done = state["verified"]
    retries = state["retries"]
    if not set(done) <= group.keys() or not set(retries) <= group.keys():
        raise ValueError("State outside offline group")
    online, blocked = select(plan, group.keys() - done.keys())
    if blocked:
        print("Check identity or SSH user:", *blocked)
    print(f"Verified {len(done)}/{len(group)}, pending online {len(online)}, identity checks failed {len(blocked)}")
    if not online:
        return
    for row in online:
        print("Online:", row["node"])
    if not apply:
        return
    hub = plan["hub"]
    st = archive.stat()
    if st.st_uid or st.st_mode & 0o022 or not archive.is_file():
        raise ValueError("Expected root-owned release archive")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    claims = credentials()
    # Accept a normal five-minute heartbeat even after a controller restart.
    verified = fleet.verified(hub, digest, now - 330)
    reserved = {n.lower() for n in claims}
    reserved.update(r["node"].lower() for r in json.loads(fleet.fetch(hub, "/api/fleet"))["fleet"])
    due = []
    for row in online:
        name = row["node"]
        if claims.get(name) == "active" and name in verified:
            done[name] = {"ts": now, "release": digest}
            retries.pop(name, None)
            print("Verified:", name)
        elif claims.get(name) == "revoked":
            print("Revoked:", name)
        elif retries.get(name, {}).get("after", 0) <= now:
            due.append(row)
    if not due:
        return
    if fleet.legacy_jobs():
        raise RuntimeError("Legacy installer still registered")
    installer = fleet.installer(hub, digest)
    worker = Path(__file__).with_name("migration_node.py").read_text()

    def attempt(row):
        try:
            return migrate(row, plan, worker, installer, row["node"].lower() in reserved)
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return dict(status="blocked", reason="Transport or invite failure")

    # Limit work per tick and let untouched machines pass failed ones.
    due.sort(key=lambda r: retries.get(r["node"], {}).get("after", 0))
    batch = due[:8]
    fleet.parallel(batch, attempt, 8)
    for row in batch:
        name = row["node"]
        status = row["status"]
        reason = row.get("reason", "")
        print(name, status, reason)
        failures = 0 if status in ("installed", "current") else retries.get(name, {}).get("failures", 0) + 1
        delay = 360 if not failures else min(900, 60 * 2 ** min(failures - 1, 4))
        retries[name] = dict(after=now + delay, failures=failures, status=status, reason=reason)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--archive", type=Path, default=Path("/usr/local/lib/smokemon.pyz"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    with Path(".return.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan, group = roster(Path("plan.json").read_bytes(), args.plan_sha256, args.count)
        path = Path("return-state.json")
        state = (json.loads(path.read_bytes()) if path.exists() else
                 dict(plan=args.plan_sha256, verified={}, retries={}))
        if state["plan"] != args.plan_sha256:
            raise ValueError("Different migration in progress")
        cycle(plan, group, state, args.archive, args.apply, int(time.time()))
        if args.apply:
            data = json.dumps(state, sort_keys=True, indent=2)
            if not path.exists() or path.read_text() != data:
                tmp = path.with_suffix(".tmp")
                tmp.write_text(data)
                tmp.replace(path)
            if len(state["verified"]) == len(group):
                Path("return-complete").touch()
                print("All returning nodes verified")


if __name__ == "__main__":
    main()
