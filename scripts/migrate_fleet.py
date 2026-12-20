"""Plan a clean fleet cutover from the hub. Only --apply can change remote nodes."""

import argparse
import collections
import concurrent.futures
import csv
import datetime
import hashlib
import http.client
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
NETWORK = ipaddress.ip_network("100.64.0.0/10")
SSH = ["ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no", "-oConnectTimeout=8"]
JOB = "smokemon-install"
WAVES = ("pilot", "second", "rest", "return")
SPECIAL = ("hub", "router")
SCHEMA = 1


def check_url(url):
    p = urlsplit(url)
    if not (re.fullmatch(r"http://[0-9.]+:[0-9]{1,5}", url) and p.port
            and ipaddress.IPv4Address(p.hostname) in NETWORK):
        raise ValueError("Use an explicit http://Tailscale-IPv4:port")
    return url


def fetch(url, path):
    p = urlsplit(check_url(url))
    conn = http.client.HTTPConnection(p.hostname, p.port, timeout=20)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status} for {path}")
        return response.read()
    finally:
        conn.close()


def command(*args):
    return subprocess.check_output(args, timeout=30, stderr=subprocess.DEVNULL)


def legacy_jobs():
    jobs = json.loads(command("nomad", "job", "status", "-json"))
    result = []
    for job in jobs:
        s = job["Summary"]
        name = s["JobID"]
        if name == JOB or name.startswith(JOB + "/"):
            children = s.get("Children") or {}
            live = any(task.get(state) for task in s["Summary"].values()
                       for state in ("Queued", "Starting", "Running"))
            if name == JOB or live or children.get("Running") or children.get("Pending"):
                result.append(name)
    return result


def identities(hub):
    status = json.loads(command("tailscale", "status", "--json"))
    local = status["Self"]
    if status["BackendState"] != "Running" or urlsplit(hub).hostname not in local["TailscaleIPs"]:
        raise RuntimeError("Run on the production hub, bound to its own Tailscale address")
    peers = collections.defaultdict(list)
    for peer in [*status["Peer"].values(), local]:
        # A renamed machine can still advertise its factory hostname.
        for alias in {peer["HostName"].lower(), peer.get("DNSName", "").split(".")[0].lower()} - {""}:
            peers[alias].append(peer)
    return local["HostName"], peers


def peer_info(peers, node):
    matches = peers.get(node.lower(), [])
    if len(matches) != 1:
        return None
    peer = matches[0]
    v4 = [x for x in peer["TailscaleIPs"] if ipaddress.ip_address(x) in NETWORK]
    if len(v4) != 1 or not peer.get("ID"):
        return None
    return dict(ip=v4[0], device=peer["ID"], online=bool(peer.get("Online")))


def keyed(items, key):
    result = {}
    for item in items:
        name = item[key]
        if not NAME.fullmatch(name) or name in result:
            raise ValueError(f"Invalid or duplicate inventory name in {key}")
        result[name] = item
    return result


def inventory(hub, test_hub, local, peers, legacy, test, nomad, sites, users):
    old = keyed(legacy, "node")
    lab = keyed(test, "node")
    clients = keyed(nomad, "Name")
    names = sorted(set(old) | set(lab) | set(clients))
    if not old or not lab or not clients or len({n.lower() for n in names}) != len(names):
        raise ValueError("Inventory source missing or node names disagree on case")
    rows = []
    for name in names:
        prev = old.get(name, {})
        hb = prev.get("heartbeat") or {}
        desk = lab.get(name, {})
        now = desk.get("heartbeat") or {}
        client = clients.get(name, {})
        kind = client.get("NodeClass") or ""
        role = "linux"
        if not (hb or now):
            role = "excluded"
        elif name == local:
            role = "hub"
        elif str(now.get("ver", hb.get("ver", ""))).startswith("openwrt/"):
            role = "router"
        site, source = sites.get(name, ("", "")) if role != "excluded" else ("", "")
        if desk.get("site"):
            site, source = desk["site"], "test hub"
        if not isinstance(site, str) or not site.isprintable() or site != site.strip() or len(site) > 80 or any(
                c in site for c in "'\"\\"):
            site, source = "", ""
        user = users.get(name, {"jetson-jp6": "aspace", "hailo-rpi5": "pi", "rpi4": "pi"}.get(kind, ""))
        if user and not USER.fullmatch(user):
            raise ValueError("Invalid SSH user")
        p = peer_info(peers, name)
        row = dict(node=name, role=role, legacy=bool(hb), test=bool(now), version=hb.get("ver", ""),
                   test_version=now.get("ver", ""), site=site, site_source=source, ssh_user=user,
                   platform=kind, nomad=client.get("Status", ""), eligibility=client.get("SchedulingEligibility", ""),
                   wifi=str(now.get("ping_iface") or hb.get("ping_iface") or "").startswith("wl"),
                   ip="", device="", online=False, status="unchecked", reason="", wave="")
        if p:
            row.update(p)
        if role == "excluded":
            row.update(status="excluded", reason="No heartbeat in either hub")
        elif role in SPECIAL:
            row.update(status="separate", reason="Hub and local collector" if role == "hub" else "OpenWrt bridge")
        elif not p:
            row.update(status="blocked", reason="Missing or ambiguous Tailscale identity")
        elif not p["online"]:
            row.update(status="offline", reason="Retry when online", wave="return")
        elif not user:
            row.update(status="blocked", reason="SSH user required")
        rows.append(row)
    counts = collections.Counter(r["device"] for r in rows if r["role"] != "excluded" and r["device"])
    for row in rows:
        if row["role"] == "linux" and counts[row["device"]] > 1:
            row.update(status="blocked", reason="Device shared by multiple reporting identities", wave="")
    return dict(schema=SCHEMA, created=datetime.datetime.now(datetime.timezone.utc).isoformat(),
                hub=hub, test_hub=test_hub, local=local, rows=rows)


def waves(rows):
    candidates = sorted((r for r in rows if r["role"] == "linux" and r["status"] in ("ready", "unchecked")),
                        key=lambda r: (r["platform"] not in ("jetson-jp6", "hailo-rpi5"), r["node"]))
    pilot = []
    for field, value in (("wifi", True), ("platform", "hailo-rpi5"), ("platform", "jetson-jp6"), ("test", True)):
        match = next((r for r in candidates if r[field] == value and r not in pilot), None)
        if match:
            pilot.append(match)
    for i, r in enumerate(pilot + [r for r in candidates if r not in pilot]):
        r["wave"] = "pilot" if i < 5 else "second" if i < 25 else "rest"


def node_request(row, plan, phase, **extra):
    return {k: row[k] for k in ("node", "ip", "legacy", "test", "site")} | dict(
        hub=plan["hub"], test_hub=plan["test_hub"], phase=phase, **extra)


def run_node(source, user, request):
    node = request["node"]
    if not USER.fullmatch(user) or not NAME.fullmatch(node) or ipaddress.IPv4Address(request["ip"]) not in NETWORK:
        raise ValueError("Invalid target")
    # Pin both the Tailscale address and the existing SSH key. Never send a code via argv.
    cmd = [*SSH, "-oHostKeyAlias=" + node, user + "@" + request["ip"], "sudo -n /usr/bin/python3 -IB -"]
    data = source + "\nimport json\nprint(json.dumps(run(" + repr(request) + ")))\n"
    try:
        result = subprocess.run(cmd, input=data.encode(), capture_output=True,
                                timeout=28 if request["phase"] == "probe" else 360)
    except subprocess.TimeoutExpired:
        return dict(status="blocked", reason="SSH or worker timed out")
    if result.returncode:
        # Never put untrusted output, installer text or secrets in a report.
        err = result.stderr.lower()
        reason = "SSH or worker failed"
        for pattern, label in ((b"host key", "SSH host key not verified"), (b"permission denied", "SSH access denied"),
                               (b"tailnet policy", "Tailscale SSH policy denied"),
                               (b"sudo:", "No non-interactive sudo"), (b"timed out", "SSH timeout"),
                               (b"syntaxerror", "Unsupported Python")):
            if pattern in err:
                reason = label
                break
        return dict(status="blocked", reason=reason)
    try:
        info = json.loads(result.stdout)
        if info["status"] in ("blocked", "ready", "retired", "installed", "current"):
            return {k: info[k] for k in ("status", "reason", "python", "wifi", "tcp", "legacy_found") if k in info}
    except (ValueError, KeyError, TypeError):
        pass
    return dict(status="blocked", reason="Invalid worker response")


def parallel(rows, fn, jobs):
    with concurrent.futures.ThreadPoolExecutor(max_workers=jobs) as pool:
        for row, result in zip(rows, pool.map(fn, rows)):
            row.update(result)


def plan_fleet(args, worker, load_sites):
    local, peers = identities(args.hub)
    old = json.loads(fetch(args.hub, "/api/fleet"))["fleet"]
    lab = json.loads(fetch(args.test_hub, "/api/overview"))["fleet"]
    nomad = json.loads(command("nomad", "node", "status", "-json"))
    plan = inventory(args.hub, args.test_hub, local, peers, old, lab, nomad, load_sites(), args.users)
    plan["legacy_jobs"] = legacy_jobs()
    if args.probe:
        targets = [r for r in plan["rows"] if r["status"] == "unchecked"]
        parallel(targets, lambda row: run_node(worker, row["ssh_user"], node_request(row, plan, "probe")), args.jobs)
    waves(plan["rows"])
    return plan


def remote_plan(args):
    # Stream the read-only planner over stdin. No clone, temporary files or services on the hub.
    if not NAME.fullmatch(args.via):
        raise ValueError("Expected an SSH alias")
    root = Path(__file__).parent
    worker = (root / "migration_node.py").read_text()
    sites = (root / "migration_sites.py").read_text()
    code = Path(__file__).read_text().split("\nif __name__ ==")[0]
    params = {k: getattr(args, k) for k in ("hub", "test_hub", "jobs", "users", "probe")}
    payload = (code + "\n" + sites + "\nargs = argparse.Namespace(**" + repr(params)
               + ")\nprint(json.dumps(plan_fleet(args, " + repr(worker) + ", load_sites)))\n")
    proc = subprocess.run([*SSH, args.via, "python3 -IB -"], input=payload.encode(),
                          stdout=subprocess.PIPE, timeout=1200, check=True)
    return json.loads(proc.stdout)


def save_report(plan, output):
    csv_path = output.with_suffix(".csv")
    if output.suffix != ".json" or output.exists() or csv_path.exists():
        raise ValueError("Choose a new .json filename for the private plan and matching CSV")
    fields = ("node", "role", "wave", "status", "reason", "legacy", "legacy_found", "version", "test", "test_version", "site",
              "site_source", "online", "platform", "nomad", "eligibility", "wifi", "tcp", "python", "ssh_user", "ip")
    with output.open("x", encoding="utf-8") as fh:
        json.dump(plan, fh, ensure_ascii=False, indent=2)
    with csv_path.open("x", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in plan["rows"]:
            values = {k: str(row.get(k, "")) for k in fields}
            writer.writerow({k: "'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for k, v in values.items()})
    print(output, csv_path)
    for k in ("status", "wave", "site_source", "reason"):
        print(k, dict(collections.Counter(r[k] for r in plan["rows"] if r[k])))
    if plan["legacy_jobs"]:
        print("Cutover blocked until Nomad retires", *plan["legacy_jobs"])


def selected(plan, args, local, peers):
    if (plan["schema"] != SCHEMA or plan["hub"] != args.hub or plan["test_hub"] != args.test_hub
            or plan["local"] != local):
        raise ValueError("This plan belongs to a different migration")
    rows = keyed(plan["rows"], "node")
    counts = collections.Counter(r["device"] for r in rows.values() if r["role"] != "excluded")
    targets = []
    for name, row in rows.items():
        if args.only and name not in args.only:
            continue
        if row["role"] != "linux" or name == local or not (row["legacy"] or row["test"]):
            continue
        if not row.get("device") or counts[row["device"]] != 1:
            continue
        retry = args.only and args.wave == "return" and row["status"] == "blocked"
        if args.wave and row["wave"] != args.wave and not retry:
            continue
        # Hosts that failed checks are opt-in retries only. Always re-probe them.
        if not args.only and (row["wave"] not in WAVES or row["status"] in ("blocked", "unchecked")):
            continue
        user = args.users.get(name, row["ssh_user"])
        if not USER.fullmatch(user):
            raise ValueError(f"{name} needs an SSH user")
        p = peer_info(peers, name)
        if not p or (p["ip"], p["device"]) != (row["ip"], row["device"]):
            raise ValueError(f"{name} changed Tailscale identity since the plan")
        if p["ip"] in {urlsplit(args.hub).hostname, urlsplit(args.test_hub).hostname}:
            raise ValueError("A hub must never enter a node wave")
        targets.append(dict(row, **p, ssh_user=user))
    if not targets or set(args.only) - {r["node"] for r in targets}:
        raise ValueError("Selection is empty or includes a host outside the selected wave")
    return targets


def installer(hub, digest):
    if hashlib.sha256(fetch(hub, "/install/smokemon.pyz")).hexdigest() != digest:
        raise ValueError("Hub archive differs from the requested release")
    script = fetch(hub, "/install").decode()
    if (f"\nDIGEST = '{digest}'\n" not in script or f"\nHUB = '{hub}'\n" not in script
            or "'/usr/local/lib/smokemon-update.py':" not in script):
        raise ValueError("Deployment requires the matching hub installer with automatic updates enabled")
    return script


def verified(hub, digest, since):
    updated = json.loads(fetch(hub, "/api/updates"))
    if updated.get("release") != digest:
        raise ValueError("Hub changed releases")
    current = {r["node"] for r in updated["nodes"] if r.get("online") and r["current"] == digest}
    latest = json.loads(fetch(hub, "/api/fleet"))["fleet"]
    return {r["node"] for r in latest if r["node"] in current and r.get("liveness") == "live"
            and (r.get("heartbeat") or {}).get("ts", 0) >= since - 60}


def apply_plan(args):
    # Never rediscover the roster from an empty replacement database.
    plan = json.loads(args.plan.read_text())
    local, peers = identities(args.hub)
    if legacy_jobs():
        raise ValueError("Retire the periodic smokemon-install job and let any children finish first")
    rows = selected(plan, args, local, peers)
    worker = Path(__file__).with_name("migration_node.py").read_text()
    script = installer(args.hub, args.release) if args.apply == "install" else None
    since = time.time()

    def migrate(row):
        if not row["online"]:
            return dict(status="offline", reason="Retry when online")
        try:
            def invoke(phase, **extra):
                return run_node(worker, row["ssh_user"], node_request(row, plan, phase, **extra))

            check = invoke("probe")
            if check["status"] in ("blocked", "current"):
                return check
            if args.apply == "retire":
                return check if check["status"] == "retired" else invoke("retire")
            if check["status"] != "retired":
                return dict(status="blocked", reason="Retirement required")
            # A per-device grant also works for fleets larger than 100 nodes.
            code = command("sudo", "-n", "/usr/local/bin/smoke-invite", "--uses", "1",
                           "--minutes", "10").decode().splitlines()[-1]
            if not re.fullmatch(r"[a-zA-Z0-9_-]{22}", code):
                return dict(status="blocked", reason="No valid installation code")
            return invoke("install", installer=script, code=code)
        except (OSError, ValueError, IndexError, subprocess.SubprocessError):
            return dict(status="blocked", reason="Transport or invite failure")

    parallel(rows, migrate, args.jobs)
    if script:
        pending = {r["node"] for r in rows if r["status"] in ("current", "installed")}
        deadline = time.monotonic() + 210
        while pending:
            pending -= verified(args.hub, args.release, since)
            if not pending or time.monotonic() >= deadline:
                break
            time.sleep(10)
        for row in rows:
            if row["node"] in pending:
                row.update(status="unconfirmed", reason="Waiting for heartbeat or updater")
    for row in rows:
        print(row["node"], row["status"], row["reason"])
    return int(any(row["status"] in ("blocked", "offline", "unconfirmed") for row in rows))


def parser():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="default, inventory only")
    mode.add_argument("--apply", choices=("retire", "install"))
    p.add_argument("--hub", type=check_url, required=True)
    p.add_argument("--test-hub", type=check_url, required=True)
    p.add_argument("--via", help="stream a read-only plan through this SSH alias")
    p.add_argument("--users", type=Path, help="JSON object of exact node names to SSH users")
    p.add_argument("--probe", action="store_true", help="read-only preflight on online Linux nodes")
    p.add_argument("--output", type=Path, help="new .json plan plus .csv")
    p.add_argument("--plan", type=Path, help="original plan to keep using after the database reset")
    p.add_argument("--wave", choices=WAVES)
    p.add_argument("--only", action="append", default=[], metavar="NODE")
    p.add_argument("--jobs", type=int, default=5, choices=range(1, 13))
    p.add_argument("--release", help="SHA-256 of the approved archive for installation")
    return p


def main():
    os.umask(0o077)
    p = parser()
    args = p.parse_args()
    if args.hub == args.test_hub:
        p.error("Production and test hubs must be different")
    args.users = json.loads(args.users.read_text()) if args.users else {}
    if args.apply:
        if not args.plan or args.via or args.probe or args.output:
            p.error("Apply runs on the hub and requires an existing --plan")
        if args.apply == "install" and not (args.wave and re.fullmatch("[0-9a-f]{64}", args.release or "")):
            p.error("Install requires --wave and --release")
        return apply_plan(args)
    if not args.output or args.plan or args.wave or args.only or args.release:
        p.error("Provide a new --output path for the full dry-run inventory")
    if args.via:
        plan = remote_plan(args)
    else:
        from migration_sites import load_sites
        plan = plan_fleet(args, Path(__file__).with_name("migration_node.py").read_text(), load_sites)
    save_report(plan, args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
