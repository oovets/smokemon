// @ts-check
// Notification settings. Never keep a token in app state or put an endpoint back into the DOM.
import { actionState } from "./actions.mjs";
import { clock, exactTime } from "./format.mjs";
import { html, useEffect, useRef, useState } from "./html.mjs";
import { OperatorControl, operatorAccess } from "./operator.mjs";
import { tag } from "./ui.mjs";

export const types = {slack: "Slack", teams: "Microsoft Teams", discord: "Discord", ntfy: "ntfy",
  telegram: "Telegram", email: "Email", generic: "JSON webhook", pagerduty: "PagerDuty"};

export function readOnly(data) {
  if (!data.can_operate) return data.can_manage_operator && operatorAccess(data) ?
    "Create an operator token to manage integrations and alert rules." :
    "Ask a hub administrator to enable operator access to manage notifications.";
  if (!operatorAccess(data)) return "Use HTTPS, loopback or an authorized device to manage notifications.";
  return "";
}

export function Controls({ item, open, test = false }) {
  return html`<div class="actions">
    ${test ? html`<button type="button" onClick=${() => open("test", item)}>Send test</button>` : null}
    ${item.id ? [
      html`<button type="button" onClick=${() => open("save", item)}>Edit</button>`,
      html`<button type="button" onClick=${() => open("enabled", item)}>${item.enabled ? "Disable" : "Enable"}</button>`,
      html`<button type="button" class="bad" onClick=${() => open("delete", item)}>Delete</button>`] : null}
  </div>`;
}

// Share the token gate, preview and confirm actions without remounting form fields on a refresh.
export function Editor({ edit, rules = false, children, values, onClose, onDone, preview = null }) {
  const { action, item } = edit;
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState(null);
  const formRef = useRef(null);
  const saving = action === "save";
  const label = {save: item.id ? "Save changes" : rules ? "Create rule" : "Create integration",
    enabled: item.enabled ? "Disable" : "Enable", delete: "Delete", test: "Send test"}[action];
  const subject = rules ? "rule" : "integration";
  const heading = saving ? (item.id ? "Edit " : "New ") + subject : label + " · " + item.name;
  useEffect(() => {
    formRef.current?.scrollIntoView({block: "nearest"});
    formRef.current?.querySelector("input:not([type=checkbox])")?.focus({preventScroll: true});
  }, []);

  const submit = async e => {
    e.preventDefault();
    if (busy || actionState.submitting) return;
    const form = e.currentTarget;
    const testing = e.submitter?.value === "preview";
    const token = form.elements.operator;
    setError("");
    if (!token.value) { setError("Enter the operator token."); token.focus(); return; }
    const body = {action: testing ? "preview" : action};
    if (item.id != null) body.id = item.id;
    if (action === "enabled") body.enabled = !item.enabled;
    if (saving) Object.assign(body, values(new FormData(form)));
    const auth = "Bearer " + token.value;
    token.value = "";
    setBusy(true);
    actionState.submitting = true;
    try {
      const response = await fetch(rules ? "/api/alert-rules" : "/api/integrations", {
        method: "POST", headers: {"Authorization": auth, "Content-Type": "application/json"},
        body: JSON.stringify(body), redirect: "error", cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error(data.error);
      if (testing) { setResult(data); return; }
      if (data.error) { setError(data.error); await onDone(); return; }
      if (form.isConnected) {
        onClose(action === "test" ? "Destination accepted the test." :
          action === "delete" ? "Deleted." : rules ? "Rule saved." : "Integration saved.");
        await onDone();
      }
    } catch (e) { setError(e.message); }
    finally { setBusy(false); actionState.submitting = false; }
  };
  return html`<form class="frame route-editor" ref=${formRef} onSubmit=${submit} autocomplete="off"
      onInput=${e => { if (e.target.name !== "operator") setResult(null); }}>
    <div class="flex"><h3>${heading}</h3></div>
    <fieldset disabled=${busy}>
      ${saving ? children : action === "test" ?
        html`<p>${item.kind === "pagerduty" ? "Send a resolve event with a test-only identity." :
          "Send one test message to the saved destination, even if it is disabled."} No incident will be created.</p>` :
        action === "delete" ? html`<p class="bad">Delete this ${subject} permanently? Delivery history will be kept.</p>` :
        html`<p>${item.enabled ? "Pause deliveries through this " : "Resume deliveries through this "}${subject}.</p>`}
      <div class="flex route-submit">
        <label>Operator token<input name="operator" type="password" autocomplete="off" required /></label>
        <button type="submit" class="primary">${busy ? "Working…" : label}</button>
        ${preview && saving ? html`<button type="submit" value="preview" formNoValidate>Preview 7 days</button>` : null}
        <button type="button" onClick=${() => onClose("")}>Cancel</button>
      </div>
    </fieldset>
    ${error ? html`<div class="bad" role="alert">${error}</div>` : null}
    ${result && preview ? preview(result) : null}
  </form>`;
}

function DestinationEditor({ edit, data, onClose, onDone }) {
  const item = edit.item;
  const [kind, setKind] = useState(item.kind || "slack");
  const values = f => ({name: f.get("name"), kind, enabled: f.has("enabled"),
    ...Object.fromEntries(["url", "address", "token", "chat"].filter(k => f.has(k)).map(k => [k, f.get(k)]))});
  const secret = (key, label) => html`<label>${label}<input type="password" name=${key} required=${!item.id}
    autocomplete="off" maxlength="4096" placeholder=${item.id ? "Leave blank to keep current" : ""} /></label>`;
  return html`<${Editor} edit=${edit} values=${values} onClose=${onClose} onDone=${onDone}>
    <div class="route-fields">
      <label>Name<input name="name" defaultValue=${item.name || ""} required maxlength="80" placeholder="Network on call" /></label>
      <label>Service<select name="kind" value=${kind} disabled=${Boolean(item.id)}
        onChange=${e => setKind(e.currentTarget.value)}>
        ${data.kinds.map(k => html`<option value=${k}>${types[k]}</option>`)}
      </select></label>
      <div class="route-secret" key=${kind}>${kind === "telegram" ?
        [secret("token", "Bot token"), secret("chat", "Chat ID or @channel")] :
        kind === "pagerduty" ? secret("token", "Events API v2 integration key") :
        kind === "email" ? secret("address", "Recipient email") :
        secret("url", {slack: "Slack incoming webhook URL", teams: "Teams workflow URL",
          ntfy: "Topic URL", discord: "Discord webhook URL", generic: "Webhook URL"}[kind])}</div>
    </div>
    ${kind === "email" && !data.email_ready ? html`<p class="warn">Set SMOKEMON_SMTP_HOST and SMOKEMON_SMTP_FROM on the hub before sending email.</p>` : null}
    ${kind === "slack" ? html`<p>Use a separate incoming webhook for each Slack channel.</p>` : null}
    <p class="muted">Names and hosts are visible to dashboard readers. Credentials stay on the hub.
      ${item.id ? " Replacing the destination resets its delivery state." : " Add a rule in Alerts to start sending."}</p>
    <label class="route-check"><input name="enabled" type="checkbox" defaultChecked=${item.enabled ?? true} /> Enabled</label>
  </${Editor}>`;
}

function History({ data }) {
  const [target, setTarget] = useState("");
  const entries = data.history.filter(row => !target || String(row.target) === target);
  return html`<div class="delivery-history">
    <div class="title-row"><h3>Delivery history</h3>
      <select aria-label="Filter delivery history" value=${target} onChange=${e => setTarget(e.currentTarget.value)}>
        <option value="">All destinations</option>
        ${data.integrations.map(t => html`<option value=${t.id}>${t.name}</option>`)}
      </select>
    </div>
    ${entries.length ? html`<div class="scroll"><table><thead><tr>
      <th>Time</th><th>Destination</th><th>Event</th><th>Summary</th><th>Result</th>
    </tr></thead><tbody>${entries.map(r => html`<tr>
      <td class="mono">${exactTime(r.ts)}</td><td>${r.name}</td><td>${r.event}${r.count > 1 ? " × " + r.count : ""}</td>
      <td>${r.summary}</td><td>${r.error ? [tag("Failed", "err"), " " + r.error] : tag("Accepted", "ok")}</td>
    </tr>`)}</tbody></table></div>` : html`<p class="empty">No attempts in recent delivery history.</p>`}
    <p class="muted">History covers the latest 100 attempts across all destinations. Acceptance confirms receipt by the service.</p>
  </div>`;
}

function Manager({ data, onDone }) {
  const [edit, setEdit] = useState(null);
  const [message, setMessage] = useState("");
  const reason = readOnly(data);
  const open = (action, item = {}) => { setMessage(""); setEdit({action, item}); };
  const close = msg => { setEdit(null); setMessage(msg); };
  return html`<div id="integrations">
    <div class="title-row"><h2>Integrations</h2><div class="actions"><a href="#alerts">Alert rules</a>
      <${OperatorControl} data=${data} onDone=${onDone} />
      ${reason || edit ? null : html`<button class="primary" onClick=${() => open("save")}>+ Add integration</button>`}
    </div></div>
    ${reason ? html`<p class="notice">${reason}</p>` : null}
    ${message ? html`<p class="ok" role="status">${message}</p>` : null}
    ${!reason && edit ? html`<${DestinationEditor} edit=${edit} data=${data} onClose=${close} onDone=${onDone} />` : null}
    ${data.integrations.length ? html`<div class="route-cards">${data.integrations.map(t => {
      const routes = data.rules.filter(r => r.targets.includes(t.id) && r.enabled);
      return html`<article class="frame route-card" key=${t.id}>
        <div class="flex"><h4>${types[t.kind] || t.kind} · ${t.host}</h4>
          ${tag(t.enabled ? "Enabled" : "Disabled", t.enabled ? "ok" : "")}</div>
        <h3>${t.name}</h3>
        <div class="muted">${t.id ? routes.length ? "Active rules · " + routes.map(r => r.name).join(", ") :
          "No active rules" : "Managed by SMOKEMON_NOTIFY_URL. Independent of rules."}</div>
        <div class="mono">Last accepted · ${clock(t.last_success)}</div>
        ${t.error ? html`<div class="bad">${clock(t.last_attempt)} · ${t.error}</div>` : null}
        ${reason || edit ? null : html`<${Controls} test item=${t} open=${open} />`}
      </article>`;
    })}</div>` : edit ? null : html`<div class="empty"><b>No integrations yet.</b>
      <br />Add a destination, send a test, then choose which alerts it receives.</div>`}
    <${History} data=${data} />
  </div>`;
}

export function IntegrationsSection({ on, data, onDone }) {
  return html`<section class=${on ? "on" : ""} id="v-integrations">
    ${on && data ? html`<${Manager} data=${data} onDone=${onDone} />` : null}
  </section>`;
}
