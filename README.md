# Smokemon

[![Docs](https://img.shields.io/badge/docs-mkdocs--material-blue.svg)](https://oovets.github.io/smokemon/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![Code style: ruff](https://img.shields.io/badge/code%20style-ruff-261230.svg)](https://github.com/astral-sh/ruff)
[![Core deps: zero](https://img.shields.io/badge/core%20deps-zero%20%28stdlib%29-brightgreen.svg)](pyproject.toml)

**Smokemon helps you diagnose outages across remote Linux nodes.** A node checks
network reachability, host health and optional application signals locally. When
a fault persists, it saves the lead-up, the worst observed value and the
recovery. A central hub can show several sites together.

If a node loses its connection to the hub, the hub flags the missing heartbeat.
The node keeps observing locally and queues its evidence until delivery resumes.
An outstanding incident stays unconfirmed during that gap. Only an observed
recovery can generate a recovery notification.

## Start here

Use the [installation guide](INSTALL.md) for a standalone node or a hub with
multiple sites. Before upgrading, read [storage and recovery](docs/storage.md).
Verify backups and upgrade all hubs before their nodes.
With [fleet updates](INSTALL.md#update-all-nodes-from-the-dashboard) enabled,
use **Sites & nodes → Update all nodes** to distribute the hub's installed
package to managed nodes. Offline nodes pick up queued changes on reconnect.

On an installed node, check that measurements are arriving and the shipper is
getting acknowledgements. On a hub, inspect the fleet and open an incident by
its UID.

```bash
smoke doctor
smoke fleet
smoke incidents --scope active
smoke incident UID
smoke storage --tables
```

Open the dashboard on the hub's private address, port 8765 by default.
Keep the read API and dashboard on a trusted network. With
[direct operator access](INSTALL.md#direct-operator-access), a trusted
Tailscale device can acknowledge faults, record causes, schedule maintenance
and manage notifications without a token. Other clients can use an optional
[operator token](INSTALL.md#optional-operator-token).

Use **Integrations** to add and test a Slack channel or another destination.
In **Alerts → Add rule**, start with a preset for an offline node, a store
outage, poor Wi-Fi or packet loss. Choose filters, delivery hours and
recipients, then preview matches over seven days. See
[alert rules and integrations](INSTALL.md#alert-rules-and-integrations)
for setup, delivery behaviour and credential backups.

## Investigate a disturbance

1. **Check coverage.** Overview identifies silent nodes, missing probe results
   and dropped signals. A silent probe leaves the outcome unknown.
2. **Compare sites.** Assign nodes under **Sites & nodes → Manage sites**
   on an authorized device or set `SMOKEMON_SITE` locally. A common ping target
   failing on several nodes at a site appears as one problem. Individual
   incident IDs remain available under related incidents.
3. **Check the evidence.** The detail view shows the incident timeline,
   threshold, units, peak, local baseline and optional log excerpts. For ping
   incidents it includes available gateway and peer checks from the same
   measurement cycle. Suggested checks are hypotheses based on these readings.
4. **Look for a pattern.** Trends compares heartbeat summaries and recent
   occurrences. Missing measurements appear as gaps. History has its own time
   window and pagination, independent of active faults.
5. **Check the wireless link.** Open Wi-Fi with `g w`. Select a store to
   filter the fleet, then a node to compare signal, link rate, gateway and
   external loss alongside reconnections over 24 hours, 7 days or 30 days.
   The [operations guide](docs/operations.md) explains the ranking.
   On enrolled Linux nodes with paired profiles, [adaptive band selection](INSTALL.md#adaptive-wi-fi-band-selection)
   can test the other band after sustained degradation and show the result here.

For a camera, checking the age of the last successfully written frame can
catch a stalled pipeline while the process still runs. See the [application
check examples](docs/operations.md) for file age, numeric values, processes,
systemd services and HTTP checks.

## Storage and delivery

Normal raw samples stay in bounded memory rings. Even a healthy node writes
periodic heartbeats, baseline checkpoints and changes in inventory. Incidents
add transitions and a limited set of samples. Optional log capture is capped.
A long outage can increase the queue of unsent records.

SQLite keeps the transition log and a small set of indexed tables for
current state. A persistent source sequence and database identity let a hub
deduplicate retries after a restart, a cleanup or a node replacement.

The node retention default is 14 days. The installer configures 90 days for a
fresh hub. Existing hubs keep their current policy, including unlimited history
if no retention period was configured. Monitoring shows database size, WAL,
free disk space, reusable pages and the latest cleanup. Read the
[storage guide](docs/storage.md) before changing retention or compacting a
database offline.

## Development

The node, hub and CLI use the Python standard library. See the
[package guide](smokemon/README.md), [detector specification](docs/detector-spec.md)
and [contributor guide](CONTRIBUTING.md). Use disposable synthetic data to
compare write traffic and hub query costs.

```bash
python -m pytest
ruff check .
python scripts/bench_write_budget.py --incidents-per-day 0
python scripts/bench_write_budget.py --continuous-loss
python scripts/bench_hub.py --nodes 30 --closed 30000
```

The optional browser check uses a temporary local hub, Playwright and an
installed Chrome browser.

```bash
uv run --no-project --python 3.12 --with playwright python scripts/check_dashboard.py
uv run --no-project --python 3.12 --with playwright python scripts/check_alert_dashboard.py
uv run --no-project --python 3.12 --with playwright python scripts/check_direct_dashboard.py
uv run --no-project --python 3.12 --with playwright python scripts/check_wifi_dashboard.py
```
