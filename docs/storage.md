# Storage, upgrades and recovery

A node stores recent measurements in memory. SQLite keeps heartbeats, inventory
changes, incident transitions, evidence and local working state. The hub stores
received rows and maintains a small set of indexes for live queries. Plan for
regular heartbeat traffic even when every node is healthy.

## Inspect capacity

Use the installed paths below or substitute the values of `SMOKEMON_DB` and
`SMOKEMON_HUB_DB` from your deployment.

```bash
smoke storage --db /var/lib/smokemon/node.db
smoke storage --db /var/lib/smokemon/hub.db --tables --check
smoke storage --hub-url https://monitor.example --json
```

The first command opens SQLite read-only. The second also scans the database
using SQLite's optional `dbstat` module, reporting each table with its indexes.
The optional `--check` also runs SQLite's read-only `quick_check(1)`.
Both scans can take time on large files. Prefer a consistent copy when
investigating a suspected fault. A failed check or read error gives a nonzero
exit status. Preserve the original file and its sidecars, avoid compaction and
verify a backup before trying recovery. A successful quick check covers
structural consistency only. It cannot verify delivery or completeness. The third reads `GET /api/storage` from
the running hub. Use that endpoint for the active retention policy after editing
the service environment. The local wrapper reflects settings at installation.

| Field | What to check |
| --- | --- |
| `db_bytes`, `wal_bytes` | Physical main file and write-ahead log. A persistently large WAL can indicate a long-running reader. |
| `logical_bytes`, `reusable_bytes` | SQLite's page count in bytes and space already reusable inside that database. |
| `disk_free_bytes`, `disk_free_pct` | Remaining space on the database filesystem. Below 5% raises a warning, below 1% is critical. |
| `last_ingest_ts` | Last accepted batch. A replay also counts, so verify individual nodes with `smoke doctor`. |
| `last_prune_ts`, `last_pruned_rows` | Last completed hub sweep and rows reclaimed in that pass. A zero count can mean the scan visited only protected rows. |
| `oldest_heartbeat_ts` | Oldest retained observation. A silent node's final heartbeat can predate the retention window. |

Timestamps are Unix seconds. A missing timestamp means no observation is available.
The live endpoint avoids full table scans. It flags a WAL of at least 64 MiB
and, after a successful sweep, a delay greater than three configured intervals
or five minutes, whichever is longer.

## Upgrade in place

1. Schedule a maintenance window. Take and verify a SQLite backup of each store
   before upgrading. Include the service configuration in a separate protected
   backup. Use the SQLite backup API for a running store. A plain copy of the
   main file can miss committed WAL data. If dashboard integrations are
   configured, include the matching `<hub database>.secrets/` directory in
   the protected backup. Pause integration edits during backup. Restore the
   directory beside the database, owned by the hub user with mode 0700 and
   files at 0600. The database holds credential references only.
2. Check free disk space. The first upgrade rebuilds older incident tables and
   their indexes inside a transaction. Allow temporary space for the copied data,
   new indexes and WAL. Test a large upgrade against a disposable backup first.
3. Upgrade **all hubs first**, then nodes. The new hub accepts the previous
   protocol. Older hubs ignore the new database generation and can discard rows
   from a reimaged node that has reused an old name.
4. Verify `smoke storage`, `smoke fleet` and a recent heartbeat from each
   upgraded site. Compare a known incident and its evidence against the backup.
   If a migration fails, inspect the service journal and available space before
   retrying. Keep the original database and sidecars together.

Legacy time-series stores (schema versions 0 and 1) are separate from current
incident databases. On a normal service startup the older file is set aside
with an `.old-vN` suffix. Its raw samples are not imported, and the archive
continues to occupy disk space. Keep a verified backup before retiring any
archive. The read-only storage command leaves the selected database in place.

Existing incident databases retain their row IDs and shipping cursors. The node
uses SQLite `AUTOINCREMENT` and reserves IDs through the largest recorded cursor
even when the local table is empty. Existing senders and pre-upgrade payloads
share the `legacy` generation. A fresh database receives a persistent generation
of its own. Each hub table deduplicates by node, generation and source ID.

Keep the local database across routine upgrades. A newly generated identity
cannot recover old unsent data. Restoring a stale node backup over a newer
database can also reuse IDs within the same generation. Keep the newer database
available for reconciliation and never clone a live database to another sender
with the same node name.

## Configure retention

The installer sets **90 days** for raw observations on a fresh hub. Existing
hubs keep their configured policy. If no hub retention setting is present, the
hub keeps raw observations indefinitely. To opt in to pruning, set these values
in `/etc/smokemon.env` and restart
`smokemon-hub.service` after reviewing the cutoff and backup.

```text
SMOKEMON_HUB_RETENTION_DAYS=90
SMOKEMON_HUB_PRUNE_BATCH=1000
SMOKEMON_HUB_PRUNE_INTERVAL=60
```

Each pass inspects at most the batch size per shipped table, oldest first. It
resumes from a saved position and revisits protected rows on subsequent cycles.
Reduce the batch if ingest latency rises during cleanup. Increase throughput if
the eligible backlog grows. Setting days to `0` stops raw data pruning. Shortening
the window can permanently remove history when the next pass runs.

The hub preserves each node's newest heartbeat and newest value for every
inventory key. Both nodes and hubs keep active incidents, their evidence and the
context of recently ended incidents. A missing probe stays in the unknown state
until it reports again. Its history stays available even across a long outage.
If the node has been reimaged, a newer heartbeat from the replacement database
allows unresolved incidents from the previous installation to age out. This
does not report a recovery.

The hub preserves an undelivered recovery or expired rule while the alert tracker
processes it. Once the last sample expires and alert processing completes, the
parent transitions can also expire. Incident notes and acknowledgements are
removed with the last transition. A new maintenance action clears expired
maintenance entries older than seven days. The hub remembers retired source IDs
as compact ranges, so retrying an old batch cannot recreate expired history.
Ingest volume accounting follows its own 14-day window and is cleaned in batches
during incoming requests.

Nodes default to a 14-day local window (`SMOKEMON_RETENTION_DAYS`). A configured
destination must acknowledge a row before it can age out. With multiple hubs,
**one acknowledgement suffices**. A secondary hub offline longer than the
window can miss rows already delivered elsewhere. If every hub is unreachable,
unsent rows can exceed the age window. Monitor free space and restore delivery.
Standalone and explicitly excluded tables have no acknowledgement requirement.

### KPI history

From 0.22, the hub builds per-node summaries in `kpi_buckets` from retained
heartbeats in batches. A late report contributes once to the interval in which
the node measured it. Maintenance combines older intervals and expires daily
summaries after 365 days. This runs independently of `SMOKEMON_HUB_RETENTION_DAYS`.

| Age of report | Stored resolution |
| --- | --- |
| Up to 7 days | 5 minutes |
| Over 7 through 90 days | 1 hour |
| Over 90 through 365 days | 1 day |

Budget space for both raw data and summaries. **Trends** can show historical
values after the original heartbeats expire. A replay cutoff inside an
interval can leave a gap if the underlying reports have expired. Process and
network snapshots expire with their incident transitions.

## Return space to the filesystem

SQLite reuses freed pages automatically. Consider a one-time offline compaction
only when the filesystem needs the space. The command keeps retained rows,
delivery receipts and counters. It runs no retention sweep.

Verify a recent backup, stop the relevant service and close database viewers.
The command requires an existing local Smokemon database, exclusive access and
at least twice the logical database size plus 16 MiB free on the filesystem.
It checks integrity before and after SQLite `VACUUM` and checkpoints the WAL.

```bash
sudo systemctl stop smokemon-hub.service
sudo -u smokemon smoke storage --db /var/lib/smokemon/hub.db --compact
sudo systemctl start smokemon-hub.service
smoke storage --db /var/lib/smokemon/hub.db
```

For a node use `smokemon.service` and `/var/lib/smokemon/node.db`. Allow time
for sampling to resume or for senders to drain their backlogs. If compacting
fails, inspect the error and keep the database and WAL intact. Never manually
delete a WAL to make room.
