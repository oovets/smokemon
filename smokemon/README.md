# Smokemon package

A **node** measures its host and applications, detects incidents and sends changes
to one or more **hubs**. The hub stores evidence, serves the dashboard and tracks
operator actions and alert delivery. The **CLI** can read a local SQLite database
or query a running hub. All three use the Python standard library. See the
[installation guide](../INSTALL.md) for Linux tools and service configuration.

```text
node                                                 hub
probes → signals → detect → incidents ┐
events, inventory, logs, heartbeats ──┴→ node.db
                                         ↓
                                        ship ──POST /ingest──→ hub.db
                                          ↑                      ↓
                                   per-hub receipt       hubapi → dashboard, CLI
                                                                → alerts → delivery → outbound
```

## Starting the services

The installed archive and checkout share the dispatcher in `__main__.py`.
Systemd runs **one** `smokemon.service` per node and `smokemon-hub.service` on
the hub. The equivalent entry points from a checkout are below. Set the
environment for the intended role first.

| Command | Purpose |
| --- | --- |
| `python3 -m smokemon collect` | Run collection, detection, shipping and local retention together. |
| `python3 -m smokemon serve` | Start the hub HTTP server, alert loop and retention worker. |
| `python3 -m smokemon cli --help` | List commands available through the installed `smoke` wrapper. |
| `python3 -m smokemon cli hub` | Inspect node destinations. Passing a host can change the configuration. |
| `SMOKEMON_SHIP_INTERVAL=0 python3 -m smokemon ship` | Drain once for manual maintenance. A positive interval starts a loop. |
| `python3 -m smokemon prune` | Run a manual node retention pass. |

Use `serve` for the daemon and `smoke hub` for destination management.
A bare `smokemon.pyz hub` still starts the server for older unit files.
The old `collect fast` and `collect slow` arguments both start the full
collector. Running both duplicates work. Separate shipping and pruning timers
are unnecessary.

## From measurement to incident

1. `config.py` resolves settings, paths and identity. `collect.py` opens the
   node database, initializes the schema and shipping cursors, loads baselines,
   registers optional application rules and restores incident state. SIGHUP
   reloads hub destinations. Restart the service for application rule changes.
2. `core.run_scheduler()` runs callbacks serially on wall-clock boundaries with a
   stable per-node offset. It skips missed slots. Slow synchronous probes can
   delay other callbacks. Application checks and network delivery do their I/O
   on worker threads. See the [probe reference](probes/README.md) for schedules,
   resources, measurements and failure handling.
3. `signals.py` keeps bounded in-memory rings per signal and entity and records
   coverage gaps. `baseline.py` learns a centre and deviation from healthy
   measurements, accounting for elapsed time. `detect.py` applies rule thresholds,
   hold times, hysteresis and cooldown using monotonic time. Its output is a list of
   actions. See the [detector specification](../docs/detector-spec.md).
4. `incidents.py` assigns each occurrence a UID, handles reopening and persists
   actions and selected evidence in a transaction. It appends transitions so
   the shipper can discover changes by increasing row ID. Failed SQLite commits
   can defer transitions for retry. `events.py` also records discrete events,
   such as a kernel OOM kill.
5. `heartbeat.py` records liveness, site, disk and agent health, probe faults,
   dropped measurements and sparse ping summaries. A live heartbeat can coexist
   with incomplete monitoring. A silent probe or node leaves the status of an
   unresolved incident unknown. Recovery requires observed evidence.

## What reaches disk and the network

Ordinary high-frequency measurements stay in the rings. At the default five-minute
interval a quiet node still records about **288 heartbeats per day**. Other writes
include baseline checkpoints, delivery cursors, changed inventory, events, incident
transitions and evidence. Optional log capture maintains its own file cursors.

- `core.py` opens SQLite in WAL mode. `schema.py` derives node and hub definitions
  for the six replicated tables from `_BODY` and handles schema upgrades.
  `ext_events`, `device_facts`, `incidents`, `incident_samples`, `heartbeats` and
  `log_excerpts` ship by default. Local working state stays on its owner.
- `ship.tick()` checks every ten seconds for a periodic deadline or a new elevated
  event. Collector errors wait for the periodic run. A single background drain
  uses its own connection and sends gzip batches with `X-Smokemon-Key`. A table's
  cursor advances independently for each destination after HTTP 200 with a JSON
  acknowledgement of `ok: true`.
- `hub.py` accepts a batch in one transaction. Each table deduplicates by
  `(node, generation, src_id)`. Persistent database generations distinguish a new
  installation reusing the same node name. `storage.py` records retired IDs in
  ranges so a replay cannot recreate pruned rows.
- `prune.py` defaults to 14 days of node history. For replicated rows **one**
  configured hub's acknowledgement suffices. If every hub is unreachable the
  backlog can grow beyond that age. Local-only rows have no delivery requirement.
  `storage.py` prunes the hub in batches. The installer sets 90 days on fresh hubs.
  Existing hubs keep their policy. Active and unknown incidents retain evidence.
- `current.py` builds SQLite tables and triggers for the node roster, latest
  incident transitions and samples awaiting a parent. These indexes let the
  live views select active incidents independently of the history window.
  The original transition log remains authoritative.

Use `smoke storage` for physical size, WAL and reusable pages. `smoke footprint`
estimates row and wire volume from stored records. See
[storage, upgrades and recovery](../docs/storage.md) before changing retention
or running an offline compaction.

## Hub and CLI

| Module | Responsibility |
| --- | --- |
| `hub.py` | HTTP routing, ingest, operator writes, cache and background workers. GETs use a separate read-only SQLite connection. |
| `hubapi.py` | Fleet snapshots, incident lists and evidence, overview, trends, inventory, logs, health and Prometheus metrics. Serves the UI shell `static/dashboard.html` and its modules from `static/`. |
| `wifiapi.py` | Ranks sites for the last day, separates active radio links from standby, and aggregates wireless history and AP changes for `static/js/wifi.mjs`. |
| `query.py`, `analyze.py` | Reconstruct incidents, load evidence, rank severity and group related occurrences for investigation. |
| `triage.py` | Record acknowledgements, comments, causes and maintenance on the hub via the token-protected `POST /api/actions`. Operator changes leave the node log intact. |
| `alerts.py`, `delivery.py` | Track open incidents, lost contact and incomplete coverage. Queue deliveries per destination and track retries and recoveries. |
| `integrations.py`, `routing.py` | Manage recipients and credentials. Match rules and preview them against seven days of retained observations. |
| `outbound.py`, `notify.py` | Format and send notifications, including the independent environment destination and CLI digests. |
| `cli.py`, `report.py` | Dispatch `smoke` and render fleet, incident, status and digest views. `fleet`, `incidents` and `incident` support `--hub-url`. |
| `doctor.py` | Check local freshness, coverage and delivery, optionally comparing the hub's latest observation. |
| `footprint.py`, `storage.py` | Estimate collection volume, inspect database capacity and provide explicit maintenance operations. |

### Dashboard

The browser UI has no build step. `static/dashboard.html` is a shell that loads
`static/dashboard.css` and the ES modules in `static/js/` (entry point
`app.mjs`), served by the hub under `/static/`. Rendering uses Preact and htm,
vendored unmodified in `static/vendor/` by `scripts/vendor-preact.sh`; nothing
is installed at runtime. One module per tab (`overview.mjs`, `incidents.mjs`,
`trends.mjs` and so on); `incident.mjs` and `fleet.mjs` hold pure render
functions that tests run under Node (`tests/dashboard_js.py`). The page is sent
with a Content-Security-Policy that allows only same-origin scripts, styles and fonts,
so `dashboard.html` must not contain inline `<script>`, `<style>` or `style=`.
Styles that modules set on elements go through the DOM and are allowed.

The look is a chart recorder: paper and ink, one signal colour for alarms, figures
on a dark instrument readout and measurements on graph paper. Colours and type
are CSS custom properties at the top of `dashboard.css`. The fonts (Archivo,
IBM Plex Sans and Mono, all OFL) are self-hosted in `static/fonts/` by
`scripts/vendor-fonts.sh`, so the page needs no internet access.
A dark variant follows the system setting; the header toggle (auto, light,
dark) overrides it per browser.

Beyond the tabs: the header chip summarises whether the hub's view can be
trusted (`trust.mjs`), `/` or Ctrl/⌘K opens a command palette and `?` lists
the keyboard shortcuts (`palette.mjs`), problems and incidents can be copied
as a link, Markdown or text (`share.mjs`), a node's page adds its inventory and
governor reductions (`node.mjs`), and the Alerts tab reads `GET /api/alerts`
(`alerts.mjs`), which reports the notification destination by kind and host
only, never the full URL. The overview's replay strip (`replay.mjs`) shows any moment of the
last day from `GET /api/overview?at=`, and the time is kept in the URL
(`#overview=<unix seconds>`). Loss incidents show where along the route the loss
sat at first opening (`routeTrace` in `incident.mjs`), including the ISP edge
when the node measures the opt-in `hop` target.

For a first investigation, start with `smoke doctor`, then use
`smoke incidents --scope active` and `smoke incident UID`.
See [operations](../docs/operations.md) for site labels, application checks
and rollout verification.
