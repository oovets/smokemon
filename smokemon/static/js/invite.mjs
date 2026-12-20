// @ts-check
// "Add nodes": a modal that asks the hub for a one-time group installation command.
//
// The dialog is rendered once and never re-rendered (shouldComponentUpdate is false), and its
// behaviour is wired imperatively. Background refreshes therefore cannot touch what the operator
// typed, and the command, which carries the installation code, lives only in this dialog: it is
// cleared on close and when it expires, and a late response cannot fill a dialog that has been
// closed and opened again.
import { exactTime } from "./format.mjs";
import { Component, html } from "./html.mjs";

/** Opened from the "Add nodes" buttons; closed by routing and when inviting is not allowed. */
export const invite = {
  /** @type {HTMLDialogElement|null} */ dialog: null,
  canInvite: false,
  open() { if (this.canInvite && this.dialog && !this.dialog.open) this.dialog.showModal(); },
  close() { if (this.dialog?.open) this.dialog.close(); },
};

export class InviteDialog extends Component {
  shouldComponentUpdate() { return false; }

  componentDidMount() {
    const dialog = /** @type {HTMLDialogElement} */ (this.base);
    const $ = s => /** @type {any} */ (dialog.querySelector(s));
    const form = $("#invite-form"), command = $("#invite-command");
    let request, expiry;
    invite.dialog = dialog;

    // Grow the read-only field to the whole command, so nothing is hidden behind a scrollbar.
    const fit = () => {
      if (!dialog.open || !command.value) return;
      command.style.height = "auto";
      // scrollHeight excludes the borders that the border-box height includes.
      command.style.height = (command.scrollHeight + command.offsetHeight - command.clientHeight) + "px";
    };
    window.addEventListener("resize", fit);

    const clear = () => {
      request?.abort();
      clearTimeout(expiry);
      form.reset();
      form.hidden = false;
      $("#invite-generate").disabled = false;
      $("#invite-generate").textContent = "Generate command";
      $("#invite-result").hidden = true;
      command.value = "";
      for (const id of ["#invite-copy-status", "#invite-summary", "#invite-error"]) $(id).textContent = "";
    };
    $("#invite-close").onclick = $("#invite-done").onclick = () => dialog.close();
    dialog.onclose = clear;
    window.addEventListener("pagehide", () => {
      if (dialog.open) { dialog.close(); clear(); }
    });

    form.onsubmit = async e => {
      e.preventDefault();
      const submit = $("#invite-generate"), error = $("#invite-error");
      if (submit.disabled || !dialog.open || !invite.canInvite) return;
      submit.disabled = true;
      submit.textContent = "Generating…";
      error.textContent = "";
      const fields = form.elements;
      const mine = request = new AbortController();
      try {
        const r = await fetch("/api/invites", {
          method: "POST", cache: "no-store", signal: mine.signal, redirect: "error",
          headers: {"Content-Type": "application/json", "X-Smokemon-Action": "invite"},
          body: JSON.stringify({uses: fields.uses.valueAsNumber, minutes: fields.minutes.valueAsNumber, site: fields.site.value.trim()}),
        });
        const data = await r.json();
        if (!dialog.open || mine.signal.aborted) return;
        if (!r.ok || !data.ok || !data.command || !Number.isFinite(data.expires)) {
          error.textContent = data.error || "Could not generate an installation command.";
          return;
        }
        $("#invite-summary").textContent = (data.site ? data.site + " · " : "") + "Up to " + data.uses +
          (data.uses === 1 ? " node" : " nodes") + " · Expires " + exactTime(data.expires);
        command.value = data.command;
        form.hidden = true;
        $("#invite-result").hidden = false;
        fit();
        $("[data-copy]").focus();
        expiry = setTimeout(() => {
          clear();
          error.textContent = "This command has expired. Generate a new one to add more nodes.";
          submit.focus();
        }, Math.max(0, data.expires * 1000 - Date.now()));
      } catch {
        if (!mine.signal.aborted) error.textContent = "Could not reach the hub. Check the connection and try again.";
      } finally {
        if (!mine.signal.aborted) {
          submit.disabled = false;
          submit.textContent = "Generate command";
        }
      }
    };

    $("[data-copy]").onclick = async e => {
      const button = /** @type {HTMLButtonElement} */ (e.currentTarget), status = $("#invite-copy-status");
      const text = command.value;
      if (!text) return;
      let copied = false;
      if (navigator.clipboard?.writeText) {
        try { await navigator.clipboard.writeText(text); copied = true; } catch { /* fall back below */ }
      }
      if (!dialog.open || text !== command.value) return;
      if (!copied) {
        // Plain HTTP over Tailscale lacks the asynchronous clipboard API.
        command.focus();
        command.select();
        try { copied = document.execCommand("copy"); } catch { /* reported below */ }
        if (copied) button.focus({preventScroll: true});
      }
      status.className = copied ? "ok" : "warn";
      status.textContent = copied ? "Command copied" : "Text selected. Press Ctrl+C or ⌘C, or choose Copy.";
    };
  }

  render() {
    return html`<dialog id="invite" aria-labelledby="invite-title">
  <div class="title-row">
    <h2 id="invite-title">Add Linux nodes</h2>
    <button id="invite-close" type="button" aria-label="Close installation">×</button>
  </div>
  <form id="invite-form" autocomplete="off" method="dialog">
    <div class="wide muted">Use one command for a group of Linux machines running systemd and Tailscale. Each node gets its own key.</div>
    <label>Node limit<input type="number" name="uses" min="1" max="100" defaultValue="10" required autofocus /></label>
    <label>Valid for <small>(minutes)</small><input type="number" name="minutes" min="1" max="1440" defaultValue="60" required /></label>
    <label class="wide">Site <small>(optional)</small><input name="site" maxlength="80" placeholder="e.g. Stockholm" />
      <small>Installing across stores? Leave this blank. An admin can assign sites later in Sites & nodes.</small>
    </label>
    <div id="invite-error" class="wide bad" role="alert"></div>
    <div class="actions wide"><button id="invite-generate" class="primary">Generate command</button></div>
  </form>
  <div id="invite-result" hidden>
    <p id="invite-summary"></p>
    <div class="title-row"><label for="invite-command">Run on each node</label>
      <button data-copy="invite-command">Copy command</button>
    </div>
    <textarea id="invite-command" rows="2" wrap="soft" readonly spellcheck=${false} autocomplete="off"></textarea>
    <p>Run as root or with sudo that works without a password prompt. Wait for OK and a link to the node.</p>
    <small><strong class="warn">Keep this command private.</strong> It includes the installation code and may stay in your shell history. Copy it before closing this window.</small>
    <div class="actions">
      <span id="invite-copy-status" role="status"></span>
      <button class="primary" id="invite-done">Done</button>
    </div>
  </div>
</dialog>`;
  }
}
