"""Reproducible SQLite hub read benchmark. Only uses a disposable, synthetic database."""

import argparse
import os
import statistics
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from smokemon import alerts, core, hubapi, schema  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--closed", type=int, default=30000)
    parser.add_argument("--nodes", type=int, default=30)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--reopens", type=int, default=0,
                        help="simulate one active incident per node with this many close/reopen cycles")
    opts = parser.parse_args()
    if min(opts.closed, opts.nodes, opts.runs) < 1:
        parser.error("all counts must be positive")
    if opts.reopens < 0:
        parser.error("--reopens must be non-negative")
    with tempfile.TemporaryDirectory() as td:
        db = os.path.join(td, "sim.db")
        conn = core.connect(db)
        schema.init_hub(conn)
        now = time.time()
        start = time.perf_counter()
        for i in range(opts.nodes):
            name = f"node-{i}"
            schema.insert(conn, "heartbeats", [dict(ts=now - 5, interval_s=300)], node=name)
            if opts.reopens:
                opened = now - 2 * opts.reopens - 10
                rows = [dict(ts=opened+k, uid=f"repeat-{i}", opened_ts=opened,
                             transition="open" if k == 0 else "close" if k % 2 else "reopen",
                             severity="info" if k % 2 else "warn", signal="ping.late",
                             entity="gw", worst_value=20) for k in range(2 * opts.reopens + 1)]
                schema.insert(conn, "incidents", rows, node=name)
            n = len(range(i, opts.closed, opts.nodes))
            for j in range(0, n, 500):
                batch = []
                for k in range(j, min(n, j + 500)):
                    t = now - (k + 1) * 600
                    for transition, delta, sev in (("open", 0, "crit"), ("close", 80, "info")):
                        batch.append(
                            dict(
                                ts=t + delta,
                                uid=f"i{i}-{k}",
                                transition=transition,
                                opened_ts=t,
                                severity=sev,
                                signal="ping.loss_run",
                                entity="gw",
                            )
                        )
                schema.insert(conn, "incidents", batch, node=name)
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        print(
            f"{opts.nodes} nodes, {opts.closed} closed, {opts.reopens} reopens/node, build {time.perf_counter() - start:.3f}s,"
            f" {os.path.getsize(db) / 1048576:.2f} MiB, median of {opts.runs} warm reads"
        )
        for fn in (hubapi.overview, hubapi.replay_marks, hubapi.fleet,
                   alerts.evaluate, hubapi.incidents_feed, hubapi.hub_health):
            fn(conn, now=now)
            values = []
            for _ in range(opts.runs):
                start = time.perf_counter()
                fn(conn, now=now)
                values.append(1000 * (time.perf_counter() - start))
            print(f"{fn.__name__:<20} {statistics.median(values):8.3f} ms")
        conn.close()


if __name__ == "__main__":
    main()
