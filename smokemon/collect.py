"""One node service schedules collection, detection, shipping and retention.

The scheduler owns the detector and its SQLite connection. Application workers
return measurements to that thread. The shipper uses its own connection so a
slow hub cannot block local sampling.
"""

import signal
import sqlite3
import sys
import time

from . import baseline, config, core, detect, events, governor, heartbeat, incidents, prune, schema, ship, signals
from .probes import host, inventory, logexcerpt, net, ping, wifi

# How often to consider shipping -- not how often we ship. ship.tick() sends when an elevated
# event is waiting or SHIP_INTERVAL has elapsed, so this only bounds how quickly an incident
# can leave the node.
SHIP_TICK = 10.0


def _probes(app_monitor=None) -> list[tuple[float, str, object]]:
    """(interval, name, collect_fn). The name lets the governor identify which probes to shed."""
    tasks = [
        (config.PING_INTERVAL, "ping", ping.collect),
        (config.PING_INTERVAL, "net", net.collect),
        (config.PROBE_INTERVAL, "wifi", wifi.collect),
        (config.HOST_INTERVAL, "host", host.collect),
        # Liveness and slow trends distinguish healthy, silent and unobserved nodes.
        (config.HEARTBEAT_INTERVAL, "heartbeat", heartbeat.collect),
        # Mark silent signals and checkpoint persistent incidents.
        (config.PROBE_INTERVAL, "sweep", _sweep),
        (config.BASELINE_FLUSH_S, "baseline-flush", _flush_baseline),
        # Ship is always scheduled. It is a no-op when no hub is configured, but SIGHUP can add
        # one later without restarting the daemon.
        (SHIP_TICK, "ship", ship.tick),
    ]
    if app_monitor is not None:
        # Workers own the I/O. The scheduler only starts them and drains completed results.
        tasks.insert(0, (2.0, "apps", app_monitor.collect))
    if config.INVENTORY_ENABLED:  # delta-coded device/environment facts (vslow, cheap)
        tasks.append((config.INVENTORY_INTERVAL, "inventory", inventory.collect))
    if config.LOGEXCERPT_ENABLED and config.LOGEXCERPT_PATHS:  # event-driven capped log tails
        tasks.append((config.LOGEXCERPT_INTERVAL, "logexcerpt", logexcerpt.collect))
    tasks.append((config.PRUNE_INTERVAL, "prune", _prune))
    return tasks


def _sweep(conn) -> None:
    incidents.apply(conn, detect.sweep(time.monotonic(), time.time()))


def _flush_baseline(conn) -> None:
    baseline.maybe_flush(conn, time.time())


def _prune(conn) -> None:
    """Run node retention on the collector schedule, daily by default."""
    if config.RETENTION_DAYS <= 0:
        return
    deleted = prune.prune(conn)
    total = sum(deleted.values())
    if not total:
        return
    # Try to truncate the WAL after the delete. SQLite can reuse freed
    # database pages even when the main file stays the same size.
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError as e:
        core.log(f"prune: wal_checkpoint failed: {e!r}")
    detail = ", ".join(f"{t}={n}" for t, n in sorted(deleted.items(), key=lambda kv: -kv[1]))
    core.log(f"prune: deleted {total} rows ({detail}) older than {config.RETENTION_DAYS}d")


def _guarded(name: str, fn, conn):
    """Wrap a probe so the governor can shed it when over budget, and so a crash is recorded as an
    event rather than taking the daemon down."""
    def run() -> None:
        shed, why = governor.should_shed(name)
        if shed:
            signals.report_probe("collector." + name, "shed")
            governor.note(conn, name, why)
            return
        try:
            fn(conn)
        except sqlite3.OperationalError as e:
            signals.report_probe("collector." + name, "database unavailable")
            # Report the coverage gap separately from a probe crash. The
            # current incident UID provides context only, without proving cause.
            events.trip(conn, f"db:{name}", source="collector", severity="warn",
                        event="db-contention", detail=f"{name}: {e}",
                        uid=incidents.active_uid(conn))
        except Exception as e:  # noqa: BLE001
            signals.report_probe("collector." + name, type(e).__name__)
            core.log(f"probe {name} failed: {e!r}")
            events.trip(conn, f"probe:{name}", source="collector", severity="error",
                        event="probe-crash", detail=f"{name}: {e!r}",
                        uid=incidents.active_uid(conn))
        else:
            # A probe can return normally and still report missing measurements.
            # Clear only the scheduler's own error, never the probe's internal status.
            signals.report_probe("collector." + name, None)
            events.clear(conn, f"probe:{name}", source="collector", event="probe-recovered",
                         detail=name)
            events.clear(conn, f"db:{name}", source="collector",
                         event="db-contention-recovered", detail=name)
    return run


def main(argv: list[str] | None = None) -> int:
    # The fast/slow group argument is gone but still accepted, so an old unit file that
    # survives an upgrade starts the daemon rather than exiting 2 and looking like a crash.
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("fast", "slow"):
        core.log(f"note: '{argv[0]}' is obsolete -- the collector is one process now")
    core.install_signals()

    def _reload_hubs(signum, _frame):
        config.reload_hubs()
        core.log(f"signal {signum} received, reloaded hubs: "
                 f"{[u for u, _ in config.HUBS] or '(none)'}")

    try:
        signal.signal(signal.SIGHUP, _reload_hubs)
    except (AttributeError, ValueError):
        pass  # platform without SIGHUP or in a thread

    conn = core.connect(config.DB_PATH)
    schema.init_node(conn)
    ship.init_state(conn)
    baseline.load(conn)
    app_monitor = None
    if config.APP_CHECKS_FILE:
        from .probes import apps
        app_monitor = apps.configure(conn)  # register application rules before restoring state
    # Resume incidents that were open when this process last stopped, so a condition that is
    # still broken continues its existing incident instead of opening a second one.
    resumed = incidents.load_open(conn)
    probes = [(interval, _guarded(name, fn, conn)) for interval, name, fn in _probes(app_monitor)]
    mode = " DRYRUN" if config.DETECT_DRYRUN else ""
    hubs = len(config.HUBS)
    core.log(f"smokemon start: node={config.NODE} db={config.DB_PATH} hubs={hubs}"
             f" resumed={resumed}{mode}")
    core.run_scheduler(probes)
    baseline.maybe_flush(conn, time.time(), force=True)
    conn.commit()  # a probe that inserted without committing would otherwise roll back on exit
    conn.close()
    core.log("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
