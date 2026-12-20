"""Plan, queue and acknowledge deliveries per (source alert, integration).

Only the hub's single alert worker drains the queue. A restart rechecks pending work
against current observations, rules, maintenance and acknowledgements before sending.
"""

from __future__ import annotations

import json
from collections import defaultdict

from . import alerts, config, integrations, outbound, routing, slack


def _routes(active, targets, rules, now):
    eligible = [a for a in active.values() if not (a.get("suppressed") or alerts._muted(a["key"]))]
    routes = defaultdict(list)
    if 0 in targets:
        for a in eligible:
            if a["severity"] >= config.NOTIFY_MIN_SEVERITY:
                routes[a["key"], 0].append(0)
    for rule in rules.values():
        for a in routing.select(rule, eligible, now):
            for target in rule["targets"]:
                if target in targets:
                    routes[a["key"], target].append(rule["id"])
    return routes


def plan(conn, now):
    targets = {i: t for i, t in integrations.directory(conn).items() if t["enabled"]}
    rules = {r["id"]: r for r in integrations.rules(conn) if r["enabled"] and targets.keys() & set(r["targets"])}
    minimum = min([config.NOTIFY_MIN_SEVERITY, *(r["min_severity"] for r in rules.values())])
    if not (config.ALERT_TRACK or 0 in targets or rules):
        return None
    state = alerts.load_state(conn, now)
    active = alerts.evaluate(conn, now, include_health=True, min_severity=minimum)
    for k, a in active.items():
        previous = state.get(k, {})
        first = previous.get("first_ts", now) if previous.get("recovered_ts") is None else now
        a["since"] = a.get("opened_ts", min(a.get("since", now), first))

    receipts = {(k, i): (sent, pending, failures, retry, json.loads(ids))
                for k, i, sent, pending, failures, retry, ids in
                conn.execute("SELECT key,target,sent,pending,failures,retry_at,rules FROM alert_delivery")}
    routes = _routes(active, targets, rules, now)
    remove, cancel, queue = [], [], []
    jobs = defaultdict(list)
    held = set()
    for k, i in sorted(receipts.keys() | routes.keys()):
        sent, pending, failures, retry, ids = receipts.get((k, i), (None, None, 0, None, []))
        prev = state.get(k, {})
        if (k, i) in routes:
            if sent is not None and now - sent < config.ALERT_RENOTIFY_S:
                if pending:
                    cancel.append((k, i))
                continue
            # A failed reminder through a new rule must not replace the rule that
            # successfully delivered the opening.
            event, a = "firing", dict(active[k], route_ids=routes[k, i], duration_s=max(0, now - active[k]["since"]))
        elif (prev.get("confirmed_closed") and k not in active and sent is not None and i in targets
              and config.ALERT_NOTIFY_RESOLVED and not prev["suppressed"] and not alerts._muted(k)):
            # Use only the routes that actually sent the opening, even if the site count
            # or the severity filter no longer matches. Respect their delivery hours.
            back = [rules[j] for j in ids if j in rules and i in rules[j]["targets"]]
            if i and not back:
                cancel.append((k, i))
                continue
            held.add(k)
            if i and not any(routing.scheduled(r, now) for r in back):
                if pending != "scheduled":
                    queue.append((k, i, "scheduled", 0, json.dumps(ids)))
                continue
            event, a = "resolved", dict(prev, key=k)
        else:
            if pending:
                cancel.append((k, i))
            continue
        if pending == event and retry and retry > now:
            continue
        if pending != event:
            failures = 0
        queue.append((k, i, event, failures, json.dumps(ids)))
        jobs[i, event].append(a)
    for k, row in state.items():
        if row["retired"] or (row["confirmed_closed"] and k not in held and k not in active):
            remove.append({"key": k})
    return active, remove, cancel, queue, jobs, targets


def enqueue(conn, plan, now):
    active, remove, cancel, queue, jobs, targets = plan
    alerts.persist(conn, active, remove, set(), now, commit=False)
    # Health keys have no incident close timestamp. Freeze their duration on
    # first confirmation, even when delivery is scheduled or needs a retry.
    conn.executemany("""UPDATE alert_state SET recovered_ts=? WHERE key=? AND recovered_ts IS NULL
                        AND kind IN ('contact','coverage')""",
                     ((now, k) for k, _, event, _, _ in queue if event in ("scheduled", "resolved")))
    conn.executemany("UPDATE alert_delivery SET pending=NULL,failures=0,retry_at=NULL WHERE key=? AND target=?", cancel)
    conn.executemany("""
        INSERT INTO alert_delivery(key,target,pending,failures,rules) VALUES(?,?,?,?,?)
        ON CONFLICT(key,target) DO UPDATE SET pending=excluded.pending,failures=excluded.failures,
            retry_at=NULL""", queue)
    # Serialize batches to the same webhook, and let unrelated destinations run in parallel.
    destinations = defaultdict(list)
    for (i, event), group in jobs.items():
        destinations[i].append((event, group))
    return [(targets[i], tasks) for i, tasks in destinations.items()]


def batches(target, event, group):
    if target["kind"] == "slack":
        yield from slack.batches(group)
        return
    # Keep a site outage together even if dozens of nodes disappeared. PagerDuty
    # follows one stable identity per source through both trigger and resolve.
    if target["kind"] == "pagerduty":
        for a in group:
            yield [a]
        return
    if event == "firing":
        parts = (g["members"] for g in alerts.firing_groups(group))
    else:
        parts = ([a] for a in group)
    batch, size, lines = [], 0, 0
    for part in parts:
        _, body = alerts.render(part, []) if event == "firing" else alerts.render([], part)
        if batch and (lines >= 20 or size + len(body) > 1600):
            yield batch
            batch, size, lines = [], 0, 0
        batch.extend(part)
        size += len(body) + 1
        lines += 1
    if batch:
        yield batch


def send(target, event, group):
    if target["kind"] == "slack":
        title, payload = slack.render(event, group)
        return title, outbound.deliver(target, title, payload["text"], event, slack_payload=payload)
    if event == "test":
        title, body = "Smokemon delivery test", "Test from the Smokemon hub. No incident was created."
    elif event == "firing":
        title, body = alerts.render(group, [])
    else:
        title, body = alerts.render([], group)
    error = outbound.deliver(target, title, body, event, group[0] if group else None)
    return title, error


def finish(conn, target, event, group, title, error, now):
    i = target["id"]
    integrations.record(conn, target, event, title, len(group), error, now)
    if event == "test":
        return
    for a in group:
        key = a["key"]
        if error:
            # Preserve the legacy route's next-pass retry. Dashboard routes back off
            # independently up to 30 minutes. A recovery gets its own fresh attempt.
            conn.execute("""UPDATE alert_delivery SET failures=failures+1,
                         retry_at=? + CASE WHEN target=0 THEN 0 ELSE min(1800,30*(1<<min(failures,6))) END
                         WHERE key=? AND target=? AND pending=?""", (now, key, i, event))
        elif event == "firing":
            if conn.execute("""UPDATE alert_delivery SET sent=?,pending=NULL,failures=0,retry_at=NULL,rules=?
                               WHERE key=? AND target=? AND pending='firing'""",
                            (now, json.dumps(a["route_ids"]), key, i)).rowcount:
                conn.execute("UPDATE alert_state SET notified_ts=? WHERE key=?", (now, key))
        else:
            conn.execute("DELETE FROM alert_delivery WHERE key=? AND target=?", (key, i))
            if not conn.execute("SELECT 1 FROM alert_delivery WHERE key=? AND sent IS NOT NULL", (key,)).fetchone():
                conn.execute("DELETE FROM alert_state WHERE key=?", (key,))
