// @ts-check
// The hub chooses the packages. A click authorizes exactly the release shown here,
// never a client-supplied download URL, command, or list of hosts.
import { actionState } from "./actions.mjs";
import { clock } from "./format.mjs";
import { html, useState } from "./html.mjs";
import { joined, link, tag } from "./ui.mjs";

const DIGEST = /^[a-f0-9]{64}$/;
const LABEL = {
  current: ["Current", "ok"], updated: ["Updated", "ok"], ready: ["Ready", ""],
  queued: ["Queued", "warn"], updating: ["Updating", "warn"], failed: ["Failed", "err"],
  rolled_back: ["Rolled back", "err"], unmanaged: ["Unmanaged", "unknown"],
};

export async function loadUpdates() {
  // A failed status request must leave the fleet visible and remove stale controls.
  try {
    const r = await fetch("/api/updates", {cache: "no-store", redirect: "error", signal: AbortSignal.timeout(10000)});
    if (!r.ok) return {unavailable: true};
    const data = await r.json();
    if (data.enabled === false) return null;
    if (data.enabled === true && DIGEST.test(data.release) && Array.isArray(data.nodes)
        && data.nodes.every(n => typeof n.node === "string" && Object.hasOwn(LABEL, n.state))) return data;
  } catch { /* the regular dashboard refresh retries GETs */ }
  return {unavailable: true};
}

function digest(value) {
  return DIGEST.test(value) ? html`<span class="mono" title=${value}>${value.slice(0, 10)}</span>` : "—";
}

function StatusList({ nodes }) {
  return html`<details><summary>Node status</summary>
    <div class="scroll"><table aria-label="Node updates">
      <thead><tr><th>Node</th><th>Status</th><th>Installed</th><th>Target</th><th>Last check</th></tr></thead>
      <tbody>${nodes.map(n => {
        const [label, tone] = LABEL[n.state];
        const note = n.state === "unmanaged" ? (!n.current ? "No updater check-in" : "Check access and package") :
          n.online ? "" : "Updater offline";
        return html`<tr key=${n.node}>
          <td>${link("node", n.node)} <small class="muted">${n.kind === "openwrt" ? "OpenWrt" : "Linux"}</small></td>
          <td>${tag(label, tone)} ${note && html`<span class="muted">${note}</span>`}</td>
          <td data-label="Installed">${digest(n.current)}</td>
          <td data-label="Target">${digest(n.target)}</td>
          <td data-label="Last check">${clock(n.last_seen)}</td>
        </tr>`;
      })}</tbody>
    </table></div>
    <small class="muted">Installed and target show the first ten characters of each package’s SHA-256 checksum.</small>
  </details>`;
}

export function NodeUpdates({ data, onDone }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (!data) return null;
  if (data.unavailable) return html`<div class="notice" role="status">Node update status unavailable. Retrying on refresh.</div>`;

  const {release, nodes} = data;
  const count = state => nodes.filter(n => n.state === state).length;
  const current = count("current") + count("updated");
  const eligible = nodes.filter(n => ["ready", "failed", "rolled_back"].includes(n.state)
    && DIGEST.test(n.current) && DIGEST.test(n.target));
  const offline = eligible.some(n => !n.online) || nodes.some(n => !n.online && n.state === "queued");
  const retry = eligible.some(n => n.state !== "ready");
  const canStart = data.can_update === true && eligible.length > 0 && !busy;
  const submit = async e => {
    if (!canStart || actionState.submitting) return;
    const button = e.currentTarget;
    actionState.submitting = true;
    setBusy(true);
    setError("");
    try {
      const r = await fetch("/api/updates", {
        method: "POST", cache: "no-store", redirect: "error", signal: AbortSignal.timeout(15000),
        headers: {"Content-Type": "application/json", "X-Smokemon-Action": "update"},
        body: JSON.stringify({release}),
      });
      const result = await r.json();
      if (!r.ok || !result.ok) setError(typeof result.error === "string" ? result.error : "The hub rejected the update request.");
    } catch {
      setError("Could not confirm the update request. Check node status before retrying.");
    } finally {
      // Refresh even after a timeout or changed release. Never repeat a POST automatically.
      actionState.submitting = false;
      if (button.isConnected) await onDone();
      setBusy(false);
    }
  };

  const counts = ["ready", "queued", "updating", "failed", "rolled_back", "unmanaged"].map(state => {
    const n = count(state);
    if (!n) return null;
    const [label, tone] = LABEL[state];
    return html`<span class=${tone === "err" ? "bad" : "muted"}>${n} ${label.toLowerCase()}</span>`;
  });
  return html`<div class="frame" id="node-updates">
    <div class="update-line">
      <div><h3>Node updates</h3><div class="mono muted">Hub v${data.version} · ${digest(release)}</div></div>
      <div role="status">${nodes.length ? html`
        ${joined([html`<b>${current}/${nodes.length} up to date</b>`, ...counts], " · ")}
        <progress value=${current} max=${nodes.length} aria-label="Nodes up to date"></progress>
      ` : "Waiting for nodes."}
      <div class="muted">${joined([
        data.can_update !== true && "Updates are read-only on this device.",
        canStart && !retry && "Nodes install the hub’s release in batches.",
        retry && data.can_update && "You can retry failed updates, including those that rolled back.",
        offline && "Offline nodes check for updates when they reconnect.",
      ], " ")}</div></div>
      <button type="button" class="primary" id="update-all" disabled=${!canStart} onClick=${submit}>
        ${busy ? "Queuing…" : "Update all nodes"}
      </button>
    </div>
    <div class="bad" role="alert">${error}</div>
    ${nodes.length ? html`<${StatusList} nodes=${nodes} />` : null}
  </div>`;
}
