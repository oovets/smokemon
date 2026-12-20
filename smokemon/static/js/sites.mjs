// @ts-check
// The hub owns site overrides. An empty string explicitly unassigns a node,
// while null restores the site reported by the node on every heartbeat.
import { actionState } from "./actions.mjs";
import { html, useEffect, useRef, useState } from "./html.mjs";

export function SiteEditor({ fleet, node, onCancel, onSaved, onRefresh }) {
  const dialog = useRef(null);
  const [query, setQuery] = useState("");
  const [unassigned, setUnassigned] = useState(false);
  const [drafts, setDrafts] = useState(new Map());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const el = dialog.current;
    el.showModal();
    if (node) el.querySelector("input").select();
    return () => el.close();
  }, []);

  // Filter on the opening snapshot so editing never hides the active row.
  const search = query.trim().toLowerCase();
  const rows = fleet.filter(n => node ? n.node === node :
    (!unassigned || !n.site) && (!search || n.node.toLowerCase().includes(search) ||
      n.site.toLowerCase().includes(search)));
  const options = new Set(fleet.flatMap(n => [n.site, n.reported_site]));
  const changes = [];
  for (const n of fleet) {
    if (!drafts.has(n.node)) continue;
    const raw = drafts.get(n.node);
    const site = raw === null ? null : raw.trim();
    if (site === null ? n.site_override == null : site === n.site) continue;
    changes.push({node: n.node, site, revision: n.site_revision});
    if (site) options.add(site);
  }
  const changed = new Set(changes.map(c => c.node));
  const hidden = changes.length - rows.filter(n => changed.has(n.node)).length;
  const edit = (name, value) => setDrafts(new Map(drafts).set(name, value));

  const submit = async e => {
    e.preventDefault();
    if (!changes.length || busy || actionState.submitting) return;
    actionState.submitting = true;
    setBusy(true);
    setError("");
    try {
      const r = await fetch("/api/sites", {
        method: "POST", cache: "no-store", redirect: "error", signal: AbortSignal.timeout(15000),
        headers: {"Content-Type": "application/json", "X-Smokemon-Action": "sites"},
        body: JSON.stringify({changes}),
      });
      const result = await r.json();
      if (r.status === 409) {
        setError("Sites changed while you were editing. Close and reopen the editor to see the latest sites.");
        onRefresh();
      } else if (!r.ok || !result.ok) {
        setError(result.error || "The hub could not save these sites.");
      } else {
        dialog.current?.close();
        onSaved(result.changed);
      }
    } catch {
      setError("Could not confirm the changes. Check the current sites before trying again.");
    } finally {
      actionState.submitting = false;
      setBusy(false);
    }
  };

  const row = n => {
    const raw = drafts.get(n.node);
    const value = raw === null ? n.reported_site : raw ?? n.site;
    const reported = raw === null || (!changed.has(n.node) && n.site_override == null);
    return html`<div key=${n.node} data-site-row=${n.node} class=${changed.has(n.node) ? "edited" : ""}>
      <div><b class="mono">${n.node}</b>
        <small class="muted">Reported · ${n.reported_site || "Unassigned"}</small>
      </div>
      <input type="text" list="site-names" maxlength="80" placeholder="Unassigned" disabled=${busy}
        aria-label=${"Site for " + n.node} value=${value} onInput=${e => edit(n.node, e.currentTarget.value)} />
      <div class="actions">
        <button type="button" disabled=${busy || !value} onClick=${() => edit(n.node, "")}>Clear</button>
        <button type="button" disabled=${busy || reported} onClick=${() => edit(n.node, null)}>Use reported</button>
      </div>
    </div>`;
  };
  return html`<dialog id="sites-editor" ref=${dialog} aria-labelledby="sites-title"
    onCancel=${e => { if (busy) e.preventDefault(); }} onClose=${onCancel}>
    <form autocomplete="off" onSubmit=${submit}>
      <div class="title-row"><h2 id="sites-title">${node ? "Edit site" : "Manage sites"}</h2></div>
      <div class="muted">Choose a site or type a new name. Use Clear to leave a node unassigned.</div>
      ${node ? null : html`<div class="flex">
        <input id="site-search" type="search" aria-label="Search nodes and sites" placeholder="Node or site"
          value=${query} onInput=${e => setQuery(e.currentTarget.value)}
          onKeyDown=${e => { if (e.key === "Enter") e.preventDefault(); }} />
        <label class="inline"><input id="site-unassigned" type="checkbox" checked=${unassigned}
          onChange=${e => setUnassigned(e.currentTarget.checked)} /> Unassigned only</label>
      </div>`}
      <datalist id="site-names">${[...options].filter(Boolean).sort().map(site => html`<option value=${site} />`)}</datalist>
      <div class="site-rows">${rows.length ? rows.map(row) : "No matching nodes."}</div>
      <div class="bad" role="alert" id="site-error">${error}</div>
      <div class="actions site-submit">
        <span class="mono" role="status">${changes.length} ${changes.length === 1 ? "change" : "changes"}
          ${hidden ? " · " + hidden + " hidden" : ""}</span>
        <button type="button" disabled=${busy} id="cancel-sites" onClick=${() => dialog.current.close()}>Cancel</button>
        <button class="primary" id="save-sites" disabled=${!changes.length || busy}>${busy ? "Saving…" : "Save changes"}</button>
      </div>
    </form>
  </dialog>`;
}
