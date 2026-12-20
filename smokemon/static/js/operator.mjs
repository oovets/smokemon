// @ts-check
// The hub explicitly identifies trusted devices. Never infer trust from a hostname or address.
import { html, useEffect, useRef, useState } from "./html.mjs";

export function operatorAccess(data) {
  return window.isSecureContext || data?.operator_device === true || data?.operator_direct === true;
}

/** Use device access only when explicitly granted. Never retry a failed request with a different credential. */
export async function operatorPost(url, access, field, payload) {
  const headers = {"Content-Type": "application/json"};
  const direct = access.operator_direct === true;
  if (direct) {
    headers["X-Smokemon-Action"] = "operator";
  } else {
    if (!field?.value) {
      field?.focus();
      throw new Error("Enter the operator token.");
    }
    headers.Authorization = "Bearer " + field.value;
    field.value = "";
  }
  const response = await fetch(url, {
    method: "POST", mode: "same-origin", redirect: "error", cache: "no-store",
    credentials: direct ? "omit" : "same-origin", headers, body: JSON.stringify(payload),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Operator request failed.");
  return result;
}

export function OperatorControl({ data, onDone }) {
  const [dialog, setDialog] = useState(null);
  if (data.can_manage_operator !== true || !operatorAccess(data)) return null;
  const direct = data.operator_direct === true;
  const active = data.operator_token_active === true;
  const open = () => setDialog({active, revision: data.operator_revision});
  const close = changed => {
    setDialog(null);
    if (changed) onDone();
  };
  return html`<button id="manage-operator" type="button" class=${direct || active ? "" : "primary"}
    aria-haspopup="dialog" onClick=${open}>${direct ? "API token" : active ? "Manage token" : "Create operator token"}</button>
    ${dialog ? html`<${OperatorDialog} direct=${direct} active=${dialog.active} revision=${dialog.revision} onClose=${close} />` : null}`;
}

const labels = {create: "Create token", replace: "Replace token", disable: "Disable token"};
const titles = {create: "Create operator token", manage: "Manage operator token", replace: "Replace operator token?",
  disable: "Disable operator token?", issued: "Save your operator token", disabled: "Operator token disabled"};

function OperatorDialog({ direct, active, revision, onClose }) {
  const [screen, setScreen] = useState(active ? "manage" : "create");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState("");
  const dialog = useRef(null);
  const field = useRef(null);
  const request = useRef(null);
  const submitted = useRef(false);

  const close = () => {
    request.current?.abort();
    if (field.current) field.current.value = "";
    dialog.current?.close();
  };
  useEffect(() => {
    dialog.current.showModal();
    window.addEventListener("pagehide", close);
    window.addEventListener("hashchange", close);
    return () => {
      window.removeEventListener("pagehide", close);
      window.removeEventListener("hashchange", close);
      close();
    };
  }, []);

  useEffect(() => {
    const el = dialog.current;
    if (screen !== "issued") {
      el.querySelector("#operator-cancel, #operator-done")?.focus();
      return;
    }
    el.querySelector("#operator-copy").focus();
    const deadline = Date.now() + 60000;
    const check = () => { if (Date.now() >= deadline) close(); };
    const timer = setTimeout(close, 60000);
    document.addEventListener("visibilitychange", check);
    return () => {
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", check);
    };
  }, [screen]);

  const confirm = async () => {
    if (busy || submitted.current || !Object.hasOwn(labels, screen)) return;
    submitted.current = true;
    setBusy(true);
    const controller = request.current = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch("/api/operator-token", {
        method: "POST", cache: "no-store", redirect: "error", signal: controller.signal,
        headers: {"Content-Type": "application/json", "X-Smokemon-Action": "operator-token"},
        body: JSON.stringify({action: screen, revision}),
      });
      const result = await response.json();
      if (!dialog.current?.open || controller.signal.aborted) return;
      if (response.status === 409) {
        setError("The token changed elsewhere. Close and reopen this window to see the current options.");
      } else if (!response.ok || !result.ok) {
        setError("The hub rejected the request. Close this window to refresh your access.");
      } else if (screen === "disable") {
        setScreen("disabled");
      } else if (typeof result.token === "string" && result.token) {
        // Keep the secret only in the live, uncontrolled field. A refresh never renders it.
        field.current.value = result.token;
        setScreen("issued");
      } else {
        setError("No token was returned. Close this window to check the current status.");
      }
    } catch {
      setError("Could not confirm the change. Close this window to check the current status.");
    } finally {
      clearTimeout(timeout);
      setBusy(false);
    }
  };

  const copy = async e => {
    const button = e.currentTarget;
    const area = field.current;
    if (!area.value) return;
    let ok = false;
    if (navigator.clipboard?.writeText) {
      try { await navigator.clipboard.writeText(area.value); ok = true; } catch { /* use selection */ }
    }
    if (!dialog.current?.open || !area.value) return;
    if (!ok) {
      // On HTTP the temporary field used by share.mjs would be outside the modal and inert.
      area.focus();
      area.select();
      try { ok = document.execCommand("copy"); } catch { /* leave selected for manual copy */ }
      if (ok) button.focus();
    }
    setCopied(ok ? "Token copied" : "Text selected. Press Ctrl+C or ⌘C, or choose Copy.");
  };

  const done = screen === "issued" || screen === "disabled";
  return html`<dialog id="operator-dialog" ref=${dialog} aria-labelledby="operator-title"
    onCancel=${e => { e.preventDefault(); if (!busy) close(); }}
    onClose=${() => onClose(submitted.current)}>
    <div class="title-row"><h2 id="operator-title">${titles[screen]}</h2></div>
    ${direct && (screen === "create" || screen === "manage") ? html`<p><b>This device already has operator access.</b>
      A token is optional for other devices and API clients.</p>` : null}
    ${!done ? html`<p>Anyone with this token can manage integrations and alert rules, send test notifications,
      acknowledge incidents, add notes and schedule maintenance.</p>` : null}
    ${screen === "create" ? html`<p>The hub will show the new token once. Save it in your password manager.</p>` : null}
    ${screen === "manage" ? html`<p>The token is active. If you have lost it, replace it to get a new one.</p>` : null}
    ${screen === "replace" ? html`<p class="warn">The current token will stop working immediately for everyone.
      Save the new token and update any tools that use the old one.</p>` : null}
    ${screen === "disable" ? html`<p class="bad">Clients using this token will lose access immediately.
      Existing rules and integrations will keep running.</p>` : null}
    ${direct && (screen === "disable" || screen === "disabled") ?
      html`<p>This device keeps operator access even when the token is disabled.</p>` : null}
    ${!direct && screen === "disabled" ? html`<p>To restore operator access, create a new token in Alerts or Integrations.</p>` : null}
    <div hidden=${screen !== "issued"}>
      <p>Save this token in your password manager. Paste it when asked for an operator token.</p>
      <label for="operator-token">Operator token</label>
      <textarea id="operator-token" ref=${field} rows="2" readonly autocomplete="off" spellcheck=${false}></textarea>
      <p class="warn">This window closes in 60 seconds. You cannot view this token again.</p>
    </div>
    <div id="operator-error" class="bad" role="alert">${error}</div>
    <div class="actions">
      ${screen === "issued" ? [
        html`<span id="operator-copy-status" role="status">${copied}</span>`,
        html`<button id="operator-copy" class="primary" type="button" onClick=${copy}>Copy token</button>`] : null}
      ${done ? html`<button id="operator-done" type="button" onClick=${close}>Done</button>` :
        html`<button id="operator-cancel" type="button" disabled=${busy} onClick=${close}>${error ? "Close" : "Cancel"}</button>`}
      ${screen === "manage" ? [
        html`<button id="operator-disable" class="bad" type="button" onClick=${() => setScreen("disable")}>Disable token…</button>`,
        html`<button id="operator-replace" type="button" onClick=${() => setScreen("replace")}>Replace token…</button>`] :
        !done && !error ? html`<button id="operator-confirm" type="button" class="primary" disabled=${busy}
          onClick=${confirm}>${busy ? "Working…" : labels[screen]}</button>` : null}
    </div>
  </dialog>`;
}
