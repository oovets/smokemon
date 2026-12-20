// @ts-check
// Copy a problem or an incident as a link, Markdown or plain text, to paste into a chat or ticket.
import { clock, exactTime, value } from "./format.mjs";
import { html, useState } from "./html.mjs";

/** Absolute link to a route on this hub. */
export const permalink = route => location.origin + location.pathname + "#" + route;

/** Summary of a grouped problem from /api/overview. `md` selects Markdown over plain text. */
export function problemSummary(p, md) {
  const b = s => md ? `**${s}**` : s;
  const c = s => md ? "`" + s + "`" : s;
  const level = p.state === "unknown" ? "UNCONFIRMED" : String(p.severity).toUpperCase();
  return [
    b(`${level} · ${p.finding}`),
    `${p.site || "Unassigned"} · ${p.nodes.join(", ")} · since ${clock(p.start)}`,
    "",
    ...p.members.map(m => `${md ? "- " : "  "}${c(m.node)} ${c(m.signal)} ${m.entity || ""}` +
      (m.worst_value != null ? ` · worst ${value(m.worst_value, m.unit || "")}` : "") + (m.acknowledged ? " · acknowledged" : "")),
    "",
    `${b("Check first:")} ${p.step}`,
    permalink("incident=" + encodeURIComponent(p.uid)),
  ].join("\n");
}

/** Summary of one incident from /api/incident. */
export function incidentSummary(i, md) {
  const b = s => md ? `**${s}**` : s;
  const lines = [
    b(`${String(i.severity).toUpperCase()} · ${i.signal} ${i.entity || ""}`.trim()),
    `${i.site || "Unassigned"} · ${i.node} · ${i.state} · opened ${exactTime(i.opened_ts)}`,
    `Worst ${value(i.worst_value, i.unit || "")} · trigger ${value(i.threshold, i.unit || "")} · baseline ${value(i.baseline, i.unit || "")}`,
  ];
  if (i.finding) lines.push("", `${b(i.finding)}. ${i.step || ""}`.trim());
  if (i.notes?.length) lines.push("", ...i.notes.map(n => `${md ? "- " : "  "}${exactTime(n.ts)} ${n.action}: ${n.note}`));
  lines.push(permalink("incident=" + encodeURIComponent(i.uid)));
  return lines.join("\n");
}

/**
 * Copy text to the clipboard. Plain HTTP (a hub on a LAN or over Tailscale) has no async
 * clipboard API, so fall back to selecting a temporary textarea and execCommand("copy").
 */
export async function copyText(text) {
  if (navigator.clipboard?.writeText && window.isSecureContext) {
    try { await navigator.clipboard.writeText(text); return true; } catch { /* fall back */ }
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.className = "offscreen";
  document.body.append(area);
  area.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch { /* reported below */ }
  area.remove();
  return ok;
}

/** Three copy buttons with a status line. `make(kind)` returns the text for "link", "md" or "text". */
export function ShareButtons({ make }) {
  const [status, setStatus] = useState("");
  const copy = async (kind, label) => {
    const ok = await copyText(make(kind));
    setStatus(ok ? label + " copied" : "Copy failed. Select the text in the address bar instead.");
  };
  return html`<div class="share actions">
    <button type="button" onClick=${() => copy("link", "Link")}>Copy link</button>
    <button type="button" onClick=${() => copy("md", "Markdown")}>Copy Markdown</button>
    <button type="button" onClick=${() => copy("text", "Text")}>Copy text</button>
    <span class="muted" role="status">${status}</span>
  </div>`;
}
