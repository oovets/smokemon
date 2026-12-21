// @ts-check
// The Incidents and History tabs: one sortable, filterable table over a page of incidents.
import { ActionForm } from "./actions.mjs";
import { nodeTile } from "./fleet.mjs";
import { clock, dur, value } from "./format.mjs";
import { html, useState } from "./html.mjs";
import { stateTag } from "./incident.mjs";
import { NodeDetails } from "./node.mjs";

const COLUMNS = [["opened_ts", "opened"], ["node", "node"], ["signal", "signal"],
  ["worst_value", "worst"], ["lasted_s", "time open"], ["state", "state"]];

// Sort order is shared by both tabs and survives switching between them.
const sorting = { col: "opened_ts", dir: -1 };

export function sortIncidents(list, col = sorting.col, dir = sorting.dir) {
  return list.slice().sort((a, b) => {
    let av = a[col], bv = b[col];
    if (typeof av === "string" || typeof bv === "string") {
      av = (av ?? "").toString().toLowerCase(); bv = (bv ?? "").toString().toLowerCase();
      return av < bv ? -dir : av > bv ? dir : 0;
    }
    return ((av ?? -Infinity) - (bv ?? -Infinity)) * dir;
  });
}

export function filterIncidents(list, text) {
  const q = text.trim().toLowerCase();
  if (!q) return list;
  return list.filter(i => (i.node || "").toLowerCase().includes(q)
    || (i.site || "").toLowerCase().includes(q)
    || (i.path_label || "").toLowerCase().includes(q)
    || (i.signal || "").toLowerCase().includes(q)
    || (i.entity || "").toLowerCase().includes(q));
}

function IncidentsTable({ list, emptyText, filter }) {
  const [, setSort] = useState(sorting.col + sorting.dir);
  if (!list.length) return html`<div class="empty">${emptyText}</div>`;
  // Per-node counts come from the FULL (unfiltered) page: a search for one signal must not make
  // an otherwise-noisy node look isolated. Several rows for one node stay visible at a glance.
  const nodeCounts = new Map();
  list.forEach(i => nodeCounts.set(i.node, (nodeCounts.get(i.node) || 0) + 1));
  const visible = sortIncidents(filterIncidents(list, filter));
  const sortBy = col => {
    if (sorting.col === col) sorting.dir = -sorting.dir; else { sorting.col = col; sorting.dir = 1; }
    setSort(sorting.col + sorting.dir);
  };
  const open = uid => { location.hash = "incident=" + encodeURIComponent(uid); };
  return html`<table>
    <thead><tr>${COLUMNS.map(([col, label]) => html`<th class="sortable" onClick=${() => sortBy(col)}>${label + (col === sorting.col ? (sorting.dir === 1 ? " ▲" : " ▼") : "")}</th>`)}</tr></thead>
    <tbody>
      ${!visible.length ? html`<tr><td colspan=${COLUMNS.length} class="muted">no rows match "${filter}"</td></tr>` : null}
      ${visible.map(i => {
        const count = nodeCounts.get(i.node);
        return html`<tr class="inc" key=${i.uid} onClick=${() => open(i.uid)}>
          <td><span class=${"dot sev" + i.severity_rank}></span>${clock(i.opened_ts)}</td>
          <td>${i.node}${count > 1 ? [" ", html`<span class="tag" title=${count + " incidents for this node in this list"}>${count}</span>`] : null}</td>
          <td><a href=${"#incident=" + encodeURIComponent(i.uid)}>${i.signal}${i.entity ? [" ", html`<span class="muted">${i.entity}</span>`] : null}</a>
            ${i.path_label ? html`<div class="muted">${i.path_label}</div>` : null}</td>
          <td>${value(i.worst_value, i.unit)}</td>
          <td>${dur(i.lasted_s)}</td>
          <td>${stateTag(i)}</td>
        </tr>`;
      })}
    </tbody></table>`;
}

function Pager({ offset, truncated, onPage }) {
  if (!offset && !truncated) return null;
  return [html`<button disabled=${!offset} onClick=${() => onPage(-1)}>Previous</button>`,
    html`<span class="muted">Page ${1 + offset / 50}</span>`,
    html`<button disabled=${!truncated} onClick=${() => onPage(1)}>Next</button>`];
}

/**
 * Incidents (history=false) or History (history=true) tab.
 * `table` is the page loaded by the app for this tab, or null before the first load.
 */
export function IncidentsSection({ history, on, table, node, fleet, overview, offset, filter, hours,
  nodeInfo, onFilter, onHours, onPage, onDone }) {
  const prefix = history ? "hist" : "inc";
  const mine = table && table.history === history ? table : null;
  const loaded = Boolean(table);
  const clear = node && loaded ? [node, " ", html`<a href=${history ? "#history" : "#incidents"}>×</a>`] : null;
  const n = fleet.find(f => f.node === node);
  const list = mine ? mine.incidents : [];
  const emptyText = history ? "No incident endings in this window." : "No open or unconfirmed incidents. See Overview for monitoring gaps.";
  const filterBox = html`<input class="filter" id=${prefix + "-filter"} value=${filter} onInput=${e => onFilter(e.currentTarget.value)}
    aria-label=${history ? "Filter history on this page" : "Filter incidents on this page"} placeholder="Filter this page by site, node, target or signal" />`;
  const body = html`<div id=${prefix + "-wrap"}>${mine ? html`<${IncidentsTable} list=${list} emptyText=${emptyText} filter=${filter} />` : null}</div>
    <div class="pager" id=${prefix + "-page"}>${mine ? html`<${Pager} offset=${offset} truncated=${mine.truncated} onPage=${onPage} />` : null}</div>`;
  if (history) {
    return html`<section id="v-history" class=${on ? "on" : ""}>
      <div class="title-row"><h2>Incident history <span id="hist-node">${clear}</span></h2>
      <select id="hist-hours" aria-label="History window" value=${hours} onChange=${e => onHours(e.currentTarget.value)}>
        <option value="6">Last 6 hours</option><option value="24">Last 24 hours</option><option value="168">Last 7 days</option><option value="720">Last 30 days</option><option value="2160">Last 90 days</option></select></div>
      ${filterBox}${body}
    </section>`;
  }
  return html`<section id="v-incidents" class=${on ? "on" : ""}>
    <h2>Open & unconfirmed <span id="node-filter">${clear}</span></h2>
    <div id="selected-node">${!node || !loaded ? null : !n ? "Unknown node" :
      [html`<div class="frame">${nodeTile(n)}<${ActionForm} target="node" access=${overview} node=${node} windows=${nodeInfo?.windows || []} onDone=${onDone} /></div>`,
        html`<${NodeDetails} info=${nodeInfo} now=${overview?.until} />`]}</div>
    ${filterBox}${body}
  </section>`;
}
