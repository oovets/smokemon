// @ts-check
// Operator actions: acknowledge, comment, record a cause, or set node maintenance.
// The form is uncontrolled (defaultValue), so a background refresh never overwrites what the
// operator is typing; the token field is cleared as soon as it has been read.
import { clock } from "./format.mjs";
import { html, useRef, useState } from "./html.mjs";
import { operatorAccess } from "./operator.mjs";

/** True while a POST is in flight; the refresh loop holds off until it settles. */
export const actionState = { submitting: false };

/** POST one operator action with the token typed into `form`, clearing the token field. */
async function post(form, payload) {
  const token = form.elements.token.value;
  form.elements.token.value = "";
  const r = await fetch("/api/actions", {method: "POST", redirect: "error", cache: "no-store",
    headers: {"Content-Type": "application/json", "Authorization": "Bearer " + token},
    body: JSON.stringify(payload)});
  const result = await r.json();
  if (!r.ok) throw new Error(result.error);
  return result;
}

/**
 * @param {{target: "node"|"uid", acknowledged?: boolean, access: {can_operate: boolean, operator_device?: boolean},
 *          node?: string, uid?: string, windows?: any[], onDone: () => Promise<void>}} props
 */
export function ActionForm({ target, acknowledged = false, access, node, uid, windows = [], onDone }) {
  const [error, setError] = useState("");
  const details = useRef(null);
  const formRef = useRef(null);
  if (!access?.can_operate) return null;
  if (!operatorAccess(access)) return html`<p class="muted">Use HTTPS, loopback or an authorized device for operator actions.</p>`;
  const maintenance = target === "node";

  const submit = async e => {
    e.preventDefault();
    const form = e.currentTarget;
    if (actionState.submitting) return;
    const data = new FormData(form);
    const payload = {note: data.get("note"), action: data.get("action")};
    if (maintenance) {
      Object.assign(payload, {node, minutes: Number(data.get("minutes")), action: "maintenance"});
      // datetime-local is the browser's local time; send the moment it names.
      const starts = String(data.get("starts") || "");
      if (starts) payload.starts_at = new Date(starts).getTime() / 1000;
    } else payload.uid = uid;
    actionState.submitting = true;
    try {
      await post(form, payload);
      if (form.isConnected) {
        form.reset();
        setError("");
        if (details.current) details.current.open = false;
        await onDone();
      }
    } catch (err) {
      setError(err.message);
    } finally { actionState.submitting = false; }
  };

  const cancel = async id => {
    const form = formRef.current;
    if (!form || actionState.submitting) return;
    if (!form.elements.token.value) { setError("Enter the operator token, then cancel."); return; }
    actionState.submitting = true;
    try { await post(form, {action: "maintenance_cancel", window: id}); setError(""); await onDone(); }
    catch (err) { setError(err.message); }
    finally { actionState.submitting = false; }
  };

  return html`<details ref=${details}><summary>${maintenance ? "Maintenance windows" : "Acknowledge, comment or record a cause"}</summary>
    <p class="muted">${maintenance ? "Hold notifications for this node. Leave Starts empty to begin now; 0 minutes ends a running window. Incidents are still recorded, and one still open when the window ends alerts then." :
      "Acknowledging silences repeat notifications for this incident. Notes are visible to all readers."}</p>
    ${maintenance && windows.length ? html`<ul class="tape windows">${windows.map(w => html`<li key=${w.id}>
      <span class=${"tag " + (w.state === "active" ? "warn" : "")}>${w.state}</span>
      <span>${clock(w.from_ts)} – ${clock(w.until_ts)}</span><span class="muted">${w.note}</span>
      <button type="button" onClick=${() => cancel(w.id)}>Cancel</button></li>`)}</ul>` : null}
    <form ref=${formRef} data-target=${target} autocomplete="off" onSubmit=${submit}>
      ${maintenance ? [
        html`<label class="inline">Starts <input type="datetime-local" name="starts" aria-label="Starts (empty for now)" /></label>`,
        html`<input type="number" aria-label="Minutes" name="minutes" min="0" max="10080" defaultValue="60" required />`, " minutes"] :
        html`<select name="action" aria-label="Action"><option value=${acknowledged ? "unack" : "ack"}>${acknowledged ? "Undo acknowledgement" : "Acknowledge"}</option>
          <option value="comment">Comment</option><option value="cause">Record cause</option></select>`}
      <input name="note" aria-label="Note" placeholder="Note" maxlength="2000" />
      <input type="password" name="token" aria-label="Operator token" autocomplete="off" placeholder="Operator token" required />
      <button class="primary">Save</button><output role="alert">${error}</output>
    </form></details>`;
}
