# Clean fleet migration

Use this procedure to replace the legacy Linux collectors and start a production
hub with empty databases. Retirement permanently deletes legacy history. Expect
a monitoring gap between retirement and the first new reports.

## 1. Inventory before cutover

Run from the checkout root in Bash. Replace the example Tailscale IPv4 URLs
and SSH alias. Both hubs must still contain their original inventories.

```bash
prod=http://100.80.90.10:8765
lab=http://100.80.90.20:8765
python3 scripts/migrate_fleet.py --dry-run --via production-hub \
  --hub "$prod" --test-hub "$lab" --probe --output "$HOME/fleet-plan.json"
```

`--via` streams the planner to the production hub. Only the local machine
writes `fleet-plan.json` and `fleet-plan.csv`. Use a new filename on each run.
Keep both private. Review the CSV and retain the original JSON for every
phase, including offline returns. An empty replacement hub loses the roster.

The hub needs Python 3.10+, Nomad and Tailscale. The planner joins the two
hub inventories with Nomad clients and Tailscale device IDs. A Linux node
with a heartbeat on **either** hub can enter a wave, including a test-only
node. Nomad membership alone gives `excluded`. The hub and OpenWrt bridge
are `separate`. Review `legacy`, `test`, `role`, `wave`, `status` and `reason`.

- `--probe` checks online candidates over SSH from the production hub. It
  requires verified SSH host keys under the node names, non-interactive
  sudo, systemd, Python 3.10+, matching identity and configuration, and TCP
  access to the production hub over `tailscale0`. Skipping probes leaves
  candidates `unchecked`, excluded from bulk apply.
- Add `--users "$HOME/users.json"` for SSH overrides. The file maps exact
  names to accounts, for example `{"edge-07":"operator"}`. Default users
  are `aspace` on Jetson JP6 and `pi` on Hailo RPi5 and RPi4.
- Check `site` and `site_source`. An assigned test-hub site takes precedence.
  Other matches use the Nomad Customers registry (`customers/config`) and
  `~/stadium-edge-v2/scripts/floor_configs/georef.json` with direct camera
  and anchor memberships in `scripts/store_days/sites/*.json`. Leave
  ambiguous sites unassigned and resolve them in **Sites & nodes**.

## 2. Retire the old collectors

Run all apply commands **on the production hub** from the same checkout
revision. Transfer the private plan and any SSH overrides there first.
Set `prod` and `lab` again in that shell. Retire the periodic Nomad job
`smokemon-install`, remove any redeployment trigger and let active children
finish. Apply checks Nomad again and refuses to proceed while the old job
or active children remain.

```bash
fleet=(python3 scripts/migrate_fleet.py --hub "$prod" --test-hub "$lab" --plan "$HOME/fleet-plan.json")
"${fleet[@]}" --apply retire
```

This selects all eligible waves. To limit scope, repeat `--only NODE` for
each intended target in retirement and use the matching subset for each
install wave. Each apply rechecks device identity and probes online targets.
Inspect individual results even when a batch exits nonzero.

Retirement disables the old units and removes the standard
`/var/lib/smokemon/node.db` and SQLite sidecars, `/etc/smokemon.env`,
`/etc/smokemon.sha`, legacy executable and units. For selected test
collectors it stops the updater and moves the test installation under
`/var/lib/smokemon-migration/desk/`. Keep the private migration directory
and its `intent` and `retired` receipts for retries.

## 3. Replace the hub separately

The Linux worker never resets the hub. Stop `smokemon-hub.service` and its
local `smokemon.service` collector. Retire the local legacy units. Check the
configured database paths and delete the old `/var/lib/smokemon/hub.db`
and `/var/lib/smokemon/node.db` plus their `-wal`, `-shm` and `-journal`
files while stopped. Start fresh with a new hub secret. Reprovision the
hub's own collector separately if needed.

Install the approved hub release and `/usr/local/bin/smoke-invite`. Use
the same trusted archive for the service and enrollment. Example hub settings
for direct Tailscale administration follow.

```text
SMOKEMON_HUB_BIND=100.80.90.10
SMOKEMON_PUBLIC_URL=http://100.80.90.10:8765
SMOKEMON_ENROLL_ARCHIVE=/usr/local/lib/smokemon.pyz
SMOKEMON_WEB_INVITE_ORIGINS=http://100.80.90.10:8765
SMOKEMON_INVITE_ADMINS=100.80.90.11
SMOKEMON_UPDATE_ADMINS=100.80.90.11
```

Set invite admins explicitly. An empty value restricts issuance to the CLI.
Omitting the setting retains access for every client of the enabled web
installer. Restart the hub and check `/health`. Stage the [OpenWrt receiver
and sender](openwrt.md) separately and verify a fresh router heartbeat.

## 4. Enroll and verify each wave

Set `release` to the approved archive's 64-character lowercase SHA-256.
Run one wave at a time. Review its results before proceeding.

```bash
"${fleet[@]}" --apply install --release "$release" --wave pilot
"${fleet[@]}" --apply install --release "$release" --wave second
"${fleet[@]}" --apply install --release "$release" --wave rest
```

The pilot takes up to five nodes and the second wave up to twenty. Each
new enrollment uses a single-use ten-minute code delivered over SSH stdin.
The controller checks for a live recent heartbeat and an online updater
reporting the expected digest. Investigate `unconfirmed` in **Sites & nodes**
before advancing. Check site, probe coverage and Wi-Fi on the pilot.

## 5. Retry returning nodes

Rerun retirement and installation when an offline node returns. For a
previously blocked node, fix the reported cause and specify both
`--wave return` and `--only`. A changed or ambiguous device identity needs
separate reconciliation.

```bash
retry=(--wave return --only edge-07 --users "$HOME/users.json")
"${fleet[@]}" --apply retire "${retry[@]}"
"${fleet[@]}" --apply install --release "$release" "${retry[@]}"
```
