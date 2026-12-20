"""Read-only checks on collection, storage and delivery. Never synthesize a heartbeat."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import urllib.request
from contextlib import closing
from urllib.parse import urlsplit

from . import config, hubapi, ping_path, query, ship


def _check(ok: bool, message: str) -> bool:
    print(f"[{'OK' if ok else 'FAIL'}] {message}")
    return ok


def _fleet(rows: list[dict], node: str | None) -> bool:
    selected = [r for r in rows if not node or r["node"] == node]
    if not selected:
        return _check(False, f"No reports for {node or 'any node'}. Check the agent and its hub destination.")
    ok = True
    for row in selected:
        hb = row.get("heartbeat") or {}
        age = row.get("age_s")
        age_text = "never" if age is None else f"{age:.0f}s ago"
        live = row["liveness"] == "live" and age is not None and age >= -60
        ok &= _check(live, f"{row['node']} · heartbeat {age_text} · {row['liveness']}"
                     + ("" if live else " · check agent, clock and uplink"))
        if hb:
            faults = hb.get("probe_faults")
            dropped = hb.get("signal_drops_interval")
            if dropped is None:
                dropped = hb.get("signal_drops")  # older agents only report their lifetime count
            signals = hb.get("signals")
            ok &= _check(bool(signals) and not faults and not dropped,
                         f"{signals or 0} signals · dropped {dropped or 0} · probe faults {faults or 'none'}"
                         + (" · inspect journalctl -u smokemon" if faults or not signals else "")
                         + (" · review SMOKEMON_SIGNAL_MAX" if dropped else ""))
    return ok


def _shipping(conn, env: dict) -> bool:
    urls = (env.get("SMOKEMON_HUB_URLS") or env.get("SMOKEMON_HUB_URL") or "").split(";")
    urls = [url.strip() for url in urls if url.strip()] or [url for url, _ in config.HUBS]
    active = {config.hub_dest(url): url for url in urls}
    has_state = conn.execute("SELECT 1 FROM sqlite_master WHERE name='ship_state'").fetchone()
    if not active and os.path.exists(config.ENV_FILE) and not os.access(config.ENV_FILE, os.R_OK):
        print("[WARN] Cannot read hub configuration. Run as the service user to check transport.")
        if has_state:
            active = {r[0]: "" for r in conn.execute("SELECT DISTINCT dest FROM ship_state")}
        if not active:
            return _check(False, "No delivery state. Cannot verify local-only mode.")
    if not active:
        return _check(True, "Local-only · no hub configured")
    if not has_state:
        return _check(False, "No shipper state yet. Check journalctl -u smokemon.")
    ok = True
    latest = conn.execute("SELECT MAX(id) FROM heartbeats").fetchone()[0] or 0
    for dest, url in active.items():
        name = urlsplit(url).hostname or dest
        if url:
            allowed, reason = ship.hub_url_ok(url)
            if not allowed and env.get("SMOKEMON_HUB_INSECURE") == "1":
                allowed, reason = True, "explicit plaintext override"
            ok &= _check(allowed, f"{name} · {reason}")
        ack = ship._last(conn, dest, "heartbeats")
        if not ack:
            ok &= _check(False, f"{name} · no heartbeat acknowledged yet. Check transport, secret and journal.")
            continue
        if ack >= latest:
            ok &= _check(True, f"{name} · latest heartbeat acknowledged (#{ack})")
            continue
        first = conn.execute("SELECT ts FROM heartbeats WHERE id>? ORDER BY id LIMIT 1", (ack,)).fetchone()
        delay = time.time() - first[0] if first else 0
        ok &= _check(delay <= float(env.get("SMOKEMON_SHIP_INTERVAL", config.SHIP_INTERVAL)) + 15,
                     f"{name} · last heartbeat acknowledged #{ack} · oldest pending {delay:.0f}s")
    return ok


def _local(path: str, node: str | None, env: dict) -> bool:
    if not os.path.isfile(path):
        return _check(False, f"No database at {path}. {query.COLLECT_HINT}")
    with closing(query.open_ro(path)) as conn:
        hub = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='ingest_log'").fetchone())
        page = conn.execute("PRAGMA page_size").fetchone()[0]
        size = conn.execute("PRAGMA page_count").fetchone()[0] * page
        free = conn.execute("PRAGMA freelist_count").fetchone()[0] * page
        wal = os.path.getsize(path + "-wal") if os.path.exists(path + "-wal") else 0
        print(f"[OK] {'Hub' if hub else 'Node'} DB · {size/1e6:.2f} MB · {free/1e6:.2f} MB reusable · WAL {wal/1e6:.2f} MB")
        rows = hubapi.fleet(conn)
        ok = _fleet(rows, node)
        if hub:
            return ok
        limit = env.get("SMOKEMON_SIGNAL_MAX", config.SIGNAL_MAX)
        route = ping_path.resolve(env)
        print(f"Signal capacity {limit} · ping targets {', '.join(route.targets) or 'none'}")
        if route.missing_gateway:
            ok &= _check(False, "Gateway target unavailable. Check the route or SMOKEMON_GATEWAY.")
        if route.targets:
            timeout = env.get("SMOKEMON_PING_TIMEOUT_MS", config.PING_TIMEOUT_MS)
            late = env.get("SMOKEMON_PING_LATE_MS", config.PING_LATE_MS)
            print(f"Ping interface {route.iface or 'unbound'} · gateway {route.gateway or 'none'} "
                  f"· late above {late} ms · timeout {timeout} ms")
            binary = env.get("SMOKEMON_FPING") or config.FPING
            available = bool(shutil.which(binary))
            ok &= _check(available, "fping available" if available else "Install fping")
        path_checks = env.get("SMOKEMON_APP_CHECKS_FILE", config.APP_CHECKS_FILE)
        if path_checks:
            from .probes import apps
            try:
                checks = apps.load(path_checks)
                ok &= _check(True, f"{len(checks)} application checks configured")
            except (OSError, ValueError, RecursionError) as err:
                reason = str(err) if type(err) is ValueError else type(err).__name__
                ok &= _check(False, f"Check SMOKEMON_APP_CHECKS_FILE · {reason}")
        return _shipping(conn, env) and ok


def _remote(url: str, node: str) -> bool:
    base = url.rstrip("/").removesuffix("/ingest")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None:
        return _check(False, "Expected HTTP(S) hub URL without credentials")
    with urllib.request.urlopen(base + "/api/fleet", timeout=5) as response:
        payload = json.loads(response.read(4 * 1024 * 1024))
    return _fleet(payload["fleet"], node)


def run(db: str | None = None, node: str | None = None, hub_url: str | None = None) -> int:
    """Only --hub-url permits an outbound read. No notification or ingest is sent."""
    env = config._read_env_file(config.ENV_FILE)
    try:
        ok = True
        if db or not hub_url:
            hub = env.get("SMOKEMON_HUB_DB", config.HUB_DB)
            path = db or (hub if os.path.exists(hub) else env.get("SMOKEMON_DB", config.DB_PATH))
            ok = _local(path, node, env)
        if hub_url:
            ok &= _remote(hub_url, node or env.get("SMOKEMON_NODE", config.NODE))
        return 0 if ok else 1
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
        _check(False, f"Unable to verify monitoring ({type(exc).__name__}). Check DB schema, permissions or hub URL.")
        return 1
