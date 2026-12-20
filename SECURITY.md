# security

report privately — never a public github issue.
security advisory -> [open one](https://github.com/oovets/smokemon/security/advisories/new)

```
== supported versions ==

only main and the most recent tagged release receive security fixes. no lts branch.
  latest tag (0.16.x)   supported
  < 0.16                not supported
```

```
== reporting a vulnerability ==

do not file public github issues for security problems. report via one of:
- github security advisory (preferred):
  https://github.com/oovets/smokemon/security/advisories/new
- email stefan@weapply.se with the subject line "smokemon security:" and a clear
  description. encrypted reports welcome on request.

please include: affected version (git sha or tag), reproduction steps or proof-of-concept,
impact assessment (what an attacker gains), and a suggested remediation if you have one.

you get an acknowledgement within 3 working days. we aim to ship a fix within 30 days for
high-severity issues, longer for low-severity. credit goes in the release notes unless you
ask otherwise.
```

```
== known security-relevant surfaces ==

areas we already know are sensitive. reports still welcome - new attack angles are worth
flagging even where the trade-off is documented.

- hub ingest is http without tls (smokemon.hub). the shared secret travels in the
  x-smokemon-key header in cleartext. we assume the hub is exposed only over tailscale,
  wireguard, or another private link. running the module directly defaults to 0.0.0.0.
  the installer selects a Tailscale address or loopback for a new hub.
  the dashboard and read API expose evidence and notes without authentication.

- fleet updates are opt-in. use a directly connected tailnet admin device,
  a trusted hub and a protected installer archive. any user of an allowed
  device can trigger the published update. the browser cannot upload code,
  choose a URL or supply shell commands. a digest binds a job to the selected
  bytes. it does not authenticate an untrusted hub. linux downloads over a
  socket bound to tailscale0. the root-owned helper swaps the archive and
  restarts the collector as smokemon-desk. openwrt runs the two published
  router scripts as root and relies on its pinned ssh host and the restricted
  sender on the hub. keep updater scripts and service units root-owned.

- devices listed in `SMOKEMON_UPDATE_ADMINS` can also edit site assignments
  from the private dashboard. changes can affect routing to existing alert
  destinations. restrict this list to trusted administrators. site assignments
  stay on the hub and do not change node keys or installation defaults.

- the optional operator actions use a separate bearer token. anyone with that
  token can acknowledge incidents, add notes, silence nodes, change alert
  routing, configure outbound destinations and send tests. restrict the token
  to operators trusted to send incident data outside the hub.
  anyone with access to a device in `SMOKEMON_OPERATOR_ADMINS` can create,
  replace or disable a dashboard token. this permission is separate from fleet
  updates and enrollment. only allow trusted single-user devices connecting
  directly over tailscale with a configured dashboard origin. other browsers
  need HTTPS or loopback for token entry.

- the hub displays each generated token once and stores its digest in the
  local hub database. replacing or disabling the token revokes it immediately.
  an environment `SMOKEMON_OPERATOR_TOKEN` takes precedence and prevents
  dashboard changes. leave both operator settings empty to disable access.
  restoring a backup or re-enabling dashboard management can restore a
  previous digest. replace the token after a restore.

- fping needs raw-socket privileges (smokemon.probes.ping). install.sh grants them with
  setcap cap_net_raw+ep on the fping binary, so no sudo and no sudoers rule are needed.
  the optional update timer has its own separate privilege boundary.

- with the opt-in `hop` target, the node also runs the system `ping` (one packet, TTL 2) every
  30 minutes to find the first router past its gateway, and pings that router with the
  other targets. Leave `hop` out of SMOKEMON_TARGETS to send nothing to routers beyond the LAN.

- subprocess arguments come from env-vars (SMOKEMON_TARGETS). argv lists are passed without
  shell=True, but an operator who sets a malicious env-var already has shell access to the
  box. treat the environment and application checks file as trusted.
  application checks may read files and issue HTTP GETs to configured URLs.
  the optional notification sender also connects to configured webhook URLs.
  dashboard destinations use checked addresses and reject redirects. only add
  origins you trust to SMOKEMON_NOTIFY_PRIVATE_ORIGINS. the environment URL
  remains a separate trusted administrator setting. dashboard readers can
  see destination names, hosts, rule filters and delivery history.

- the hub stores dashboard credentials as private files beside the database
  in <database>.secrets/ (directory 0700, files 0600). the credentials are
  readable by the hub account. protect this directory and its backups as
  carefully as the service environment. avoid logging request bodies at proxies.

- log excerpts (smokemon.probes.logexcerpt, OFF by default) read files an operator names and
  ship a capped tail of them to the hub. secrets are redacted before the text is written to
  the DB, but redaction is pattern-based and not a guarantee — only point it at files you are
  willing to have on the hub.

- ingest deduplicates by node, database generation and source ID. retired ID
  ranges prevent normal retries from recreating expired data. legacy senders
  share a credential that can submit under any node name or generation.

- optional group enrollment serves an installer and an operator-selected zipapp
  to peers with hub access. the node executes the installer as root. trust the
  hub and the path to it, and keep the archive free of credentials. the checksum
  checks that the downloaded bytes match the script's release. anyone holding a
  valid group code can enroll new names up to its limit. each new key can submit
  only for its registered node. the hub stores digests of these keys and codes.
  the dashboard command includes the group code and may be saved in shell
  history, clipboard managers or automation logs. keep the full command private.
  use the interactive smoke-invite workflow to keep the code out of the
  command line. omit codes, commands and private node settings from reports.

- setting SMOKEMON_WEB_INVITE_ORIGINS enables code generation for all clients
  that can reach the private dashboard. the origin and custom header checks
  guard browser requests against cross-site form submission. they do not
  authenticate the person or device. leave the setting empty on networks
  where dashboard viewers should only read data. incident actions retain
  their own token requirement.

- sqlite wal on a shared host is readable by anything with file-system access. no row-level
  encryption is performed.
```

```
== out of scope ==

- denial of service against the public internet by configuring smokemon to probe it
  heavily (you are responsible for what you measure).

- vulnerabilities in fping, iw, or the kernel. these are the only external programs
  smokemon runs; there are no third-party python dependencies to report against.
```
