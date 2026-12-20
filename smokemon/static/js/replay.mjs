// @ts-check
// Time travel on the overview: pick a moment in the last 24 hours and see the fleet as the hub
// saw it then (GET /api/overview?at=). The moment lives in the URL, #overview=<unix seconds>,
// so a past view can be shared like any other.
import { clock } from "./format.mjs";
import { html } from "./html.mjs";

export const REPLAY_SPAN_S = 24 * 3600;
export const REPLAY_STEP_S = 15 * 60;

/** Route for a moment: null (or anything within a minute of now) is live. */
export const replayRoute = (at, now = Date.now() / 1000) =>
  at == null || at > now - 60 ? "overview" : "overview=" + Math.round(at);

/** Incident openings in the window as tick positions (0..100 %), worst severity per minute. */
export function replayMarks(incidents, now, span = REPLAY_SPAN_S) {
  const t0 = now - span;
  return incidents.filter(i => i.opened_ts >= t0 && i.opened_ts <= now)
    .map(i => ({left: 100 * (i.opened_ts - t0) / span, rank: i.severity_rank || 1,
      label: `${clock(i.opened_ts)} · ${i.node} ${i.signal}`}));
}

export function ReplayBar({ at, now, marks, onGo }) {
  const t0 = now - REPLAY_SPAN_S;
  const live = at == null;
  const pos = live ? REPLAY_SPAN_S : Math.max(0, at - t0);
  const go = t => onGo(t >= now - 60 ? null : Math.max(t0, t));
  return html`<div class=${"replay" + (live ? "" : " past")}>
    ${live ? null : html`<div class="replay-banner" role="status"><b>Viewing ${clock(at)}</b>
      <span>The overview as the hub saw it then. Other tabs stay live.</span>
      <button type="button" onClick=${() => onGo(null)}>Back to live</button></div>`}
    <div class="replay-row">
      <span class="replay-label">${live ? "Live" : "Replay"}</span>
      <button type="button" aria-label="15 minutes earlier" onClick=${() => go((live ? now : at) - REPLAY_STEP_S)}>−15m</button>
      <div class="replay-track">
        ${marks.map(m => html`<i class=${"mark r" + m.rank} style=${"left:" + m.left + "%"} title=${m.label}></i>`)}
        <input type="range" min="0" max=${REPLAY_SPAN_S} step="300" value=${pos} aria-label="Moment to view, last 24 hours"
          aria-valuetext=${live ? "live" : clock(at)} onChange=${e => go(t0 + Number(e.currentTarget.value))} />
      </div>
      <button type="button" aria-label="15 minutes later" disabled=${live} onClick=${() => go(at + REPLAY_STEP_S)}>+15m</button>
      <button type="button" class=${live ? "on" : ""} disabled=${live} onClick=${() => onGo(null)}>Live</button>
    </div>
    <div class="replay-axis muted"><span>${clock(t0)}</span><span>${clock(t0 + REPLAY_SPAN_S / 2)}</span><span>now</span></div>
  </div>`;
}
