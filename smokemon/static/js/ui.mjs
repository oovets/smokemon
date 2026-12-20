// @ts-check
// Small markup helpers. They return Preact elements, so text passed in is always escaped.
import { html } from "./html.mjs";

/** Rounded label: tag("ongoing", "err"). */
export const tag = (text, c = "") => html`<span class=${"tag " + c}>${text}</span>`;

/** In-page link to a route: link("incident", uid) -> #incident=<uid>. */
export const link = (type, id, label) =>
  html`<a href=${"#" + type + "=" + encodeURIComponent(id)}>${label ?? id}</a>`;

/** Labelled value inside a .kv grid. */
export const field = (label, text) => html`<div><span>${label}</span>${text}</div>`;

/** Headline figure on the overview and monitoring pages. */
export const stat = (title, n, sub) => html`<div class="stat"><h4>${title}</h4><b>${n}</b><small>${sub}</small></div>`;

/** Interleave a separator between items, dropping empty ones: joined([a, "", b], " · "). */
export const joined = (items, sep) => {
  const out = [];
  for (const item of items.filter(Boolean)) {
    if (out.length) out.push(sep);
    out.push(item);
  }
  return out;
};
