// @ts-check
// Command palette (Ctrl/⌘K or /) and the keyboard shortcut sheet (?).
import { html, useEffect, useRef, useState } from "./html.mjs";

/** The shortcuts the app handles, for the help sheet. */
export const SHORTCUTS = [
  ["Ctrl K  /  ⌘K  /  /", "Command palette"],
  ["g o", "Overview"], ["g i", "Incidents"], ["g n", "Sites & nodes"], ["g w", "Wi-Fi"], ["g h", "History"],
  ["g b", "Hardware"], ["g t", "Trends"], ["g d", "Density"], ["g e", "Events"], ["g u", "Hub trust"], ["g a", "Alerts"], ["g r", "Integrations"],
  ["[  ]", "Overview 15 minutes earlier / later"], ["l", "Overview back to live"],
  ["?", "This sheet"], ["Esc", "Close a dialog"],
];

// Focus while the element is attached, not after the next frame as useEffect would: keys typed
// right after opening must land in the field.
const focusOnMount = el => { if (el && document.activeElement !== el) el.focus(); };

/** Items matching every word of the query, in group order. */
export function filterItems(items, query) {
  const normalize = s => s.toLowerCase().replaceAll("wi-fi", "wifi");
  const words = normalize(query).split(/\s+/).filter(Boolean);
  return items.filter(it => words.every(w => normalize(it.label + " " + (it.hint || "") + " " + it.group).includes(w)));
}

/** @param {{items: {group: string, label: string, hint?: string, run: () => void}[], onClose: () => void}} props */
export function Palette({ items, onClose }) {
  const [query, setQuery] = useState("");
  const [index, setIndex] = useState(0);
  const shown = filterItems(items, query).slice(0, 40);
  const at = Math.min(index, Math.max(0, shown.length - 1));
  const run = it => { onClose(); it.run(); };
  const key = e => {
    if (e.key === "ArrowDown") { e.preventDefault(); setIndex(Math.min(at + 1, shown.length - 1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); setIndex(Math.max(at - 1, 0)); }
    else if (e.key === "Enter" && shown[at]) { e.preventDefault(); run(shown[at]); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); onClose(); }
  };
  let group = "";
  return html`<div class="overlay" onClick=${e => { if (e.target === e.currentTarget) onClose(); }}>
    <div id="palette" role="dialog" aria-modal="true" aria-label="Command palette">
      <label class="palette-input"><span class="visually-hidden">Search nodes, problems and commands</span>
        <input ref=${focusOnMount} value=${query} placeholder="Search nodes, problems, tabs…" autocomplete="off" spellcheck=${false}
          role="combobox" aria-expanded="true" aria-controls="palette-list" aria-activedescendant=${shown[at] ? "pal-" + at : ""}
          onInput=${e => { setQuery(e.currentTarget.value); setIndex(0); }} onKeyDown=${key} /></label>
      <ul id="palette-list" role="listbox">${shown.length ? shown.map((it, j) => {
        const head = it.group !== group ? (group = it.group) : null;
        return [head ? html`<li class="group" role="presentation">${head}</li>` : null,
          html`<li id=${"pal-" + j} role="option" aria-selected=${j === at ? "true" : "false"} class=${j === at ? "on" : ""}
            onMouseMove=${() => j !== at && setIndex(j)} onClick=${() => run(it)}>
            <span>${it.label}</span>${it.hint ? html`<span class="muted">${it.hint}</span>` : null}</li>`];
      }) : html`<li class="none">Nothing matches "${query}".</li>`}</ul>
      <div class="palette-foot muted">↑ ↓ move · Enter open · Esc close · ? shortcuts</div>
    </div></div>`;
}

export function ShortcutSheet({ onClose }) {
  const close = useRef(null);
  useEffect(() => { close.current?.focus(); }, []);
  return html`<div class="overlay" onClick=${e => { if (e.target === e.currentTarget) onClose(); }}>
    <div id="shortcuts" role="dialog" aria-modal="true" aria-label="Keyboard shortcuts">
      <div class="title-row"><h2>Keyboard</h2><button ref=${close} type="button" aria-label="Close" onClick=${onClose}>×</button></div>
      <dl>${SHORTCUTS.map(([k, what]) => html`<div><dt><kbd>${k}</kbd></dt><dd>${what}</dd></div>`)}</dl>
    </div></div>`;
}
