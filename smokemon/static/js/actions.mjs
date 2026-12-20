// @ts-check
// Operator actions: acknowledge, comment, record a cause, or set node maintenance.
// The form is uncontrolled (defaultValue), so a background refresh never overwrites what the
// operator is typing; the token field is cleared as soon as it has been read.
import { html, useRef, useState } from "./html.mjs";

/** True while a POST is in flight; the refresh loop holds off until it settles. */
export const actionState = { submitting: false };

/**
 * @param {{target: "node"|"uid", acknowledged?: boolean, canOperate: boolean,
 *          node?: string, uid?: string, onDone: () => Promise<void>}} props
 */
export function ActionForm({ target, acknowledged = false, canOperate, node, uid, onDone }) {
  const [error, setError] = useState("");
  const details = useRef(null);
  if (!canOperate) return null;
  if (!window.isSecureContext) return html`<p class="muted">Open this page over HTTPS or loopback to use operator actions.</p>`;
  const maintenance = target === "node";

  const submit = async e => {
    e.preventDefault();
    const form = e.currentTarget;
    if (actionState.submitting) return;
    const data = new FormData(form);
    const payload = {note: data.get("note"), action: data.get("action")};
    if (maintenance) Object.assign(payload, {node, minutes: Number(data.get("minutes")), action: "maintenance"});
    else payload.uid = uid;
    form.elements.token.value = "";
    actionState.submitting = true;
    try {
      const r = await fetch("/api/actions", {method: "POST",
        headers: {"Content-Type": "application/json", "Authorization": "Bearer " + data.get("token")},
        body: JSON.stringify(payload)});
      const result = await r.json();
      if (!r.ok) throw new Error(result.error);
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

  return html`<details ref=${details}><summary>${maintenance ? "Set or end maintenance" : "Acknowledge, comment or record a cause"}</summary>
    <p class="muted">${maintenance ? "Mute notifications for this node. Use 0 minutes to end maintenance." :
      "Acknowledging silences repeat notifications for this incident. Notes are visible to all readers."}</p>
    <form data-target=${target} autocomplete="off" onSubmit=${submit}>
      ${maintenance ? [html`<input type="number" aria-label="Minutes" name="minutes" min="0" max="10080" defaultValue="60" required />`, " minutes"] :
        html`<select name="action" aria-label="Action"><option value=${acknowledged ? "unack" : "ack"}>${acknowledged ? "Undo acknowledgement" : "Acknowledge"}</option>
          <option value="comment">Comment</option><option value="cause">Record cause</option></select>`}
      <input name="note" aria-label="Note" placeholder="Note" maxlength="2000" />
      <input type="password" name="token" aria-label="Operator token" autocomplete="off" placeholder="Operator token" required />
      <button class="primary">Save</button><output role="alert">${error}</output>
    </form></details>`;
}
