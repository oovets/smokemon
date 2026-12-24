# changelog

```text
== unreleased ==

- speed up the hub overview and replay slider on long-running incidents.
  reuse wi-fi ranking totals, isolate dashboard reads from history queries
  and cache versioned dashboard assets in the browser.
- verify the actual wi-fi band and hub connection on return. find hidden
  networks with directed scans, retry from fallback without swapping
  priorities and require 30 minutes of degradation before a new trial.
- add optional adaptive wi-fi band selection for enrolled linux nodes with
  paired 2.4 and 5 ghz profiles. compare loss, latency and failed transmissions,
  recover interrupted trials and show decisions in the wi-fi dashboard.
- learn which gateways ignore ping while forwarding traffic. keep the
  measured loss and distinguish changes in gateway behaviour, local
  degradation, upstream loss and outages in the dashboard and alerts.
- flag overlapping incidents on the same store access point using
  site-specific identifiers. raw radio addresses stay on the node.
- plan a clean fleet migration with read-only checks, site matching and
  resumable retirement and enrollment. new installs use smokemon-node.
- limit dashboard installation codes to approved devices with
  SMOKEMON_INVITE_ADMINS.
- compare up to a year of node trends. keep five-minute summaries for
  seven days, hourly summaries for 90 days and daily summaries for 365 days.
- inspect temperatures, clocks, power and cooling in the hardware tab.
- compare network counters, wi-fi conditions and top processes at incident
  opening, reopening and recovery. each linux node can opt out by category.
- show store, node, symptom and duration in swedish slack alerts. include
  the recorded peak and threshold when available. preview the same layout
  with a clearly marked test in integrations.
- allow trusted devices to manage alerts, integrations and incident actions
  directly from the dashboard. api tokens remain optional for other clients.
- add rule presets for offline nodes, weak or unstable wi-fi and packet loss.
  choose filters from dropdowns and preview seven days of matches. new rules
  preselect the destination when exactly one integration is enabled.
- assign sites after installation from sites & nodes. reuse a group code
  across stores and edit individual nodes or several at once. replay keeps
  the assignment in effect at the selected time.
- create, replace or disable the operator token from integrations or alerts
  on an explicitly authorized administrator device.
- manage, test and monitor multiple notification destinations from integrations.
  keep credentials in private files on the hub. existing environment delivery
  stays independent.
- route alerts by site, node, signal, target, severity, peak, duration, concurrent
  nodes and local delivery hours. preview matches over the last seven days.
- add slack block kit messages, teams, telegram, email and pagerduty delivery.
  track retries and confirmed recoveries per destination.
```
