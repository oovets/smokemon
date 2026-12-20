// @ts-check
// Plain text formatting shared by every view. No DOM and no Preact, so it runs under Node too.

/** Compact duration: 45s, 12m, 3h 5m, 2d4h. */
export const dur = s => {
  if (s == null) return "—";
  s = Math.round(s);
  if (s < 60) return s + "s";
  if (s < 3600) return Math.round(s / 60) + "m";
  if (s < 86400) return Math.floor(s / 3600) + "h " + Math.floor(s % 3600 / 60) + "m";
  return Math.floor(s / 86400) + "d" + Math.floor(s % 86400 / 3600) + "h";
};

/** Short local date and time for a unix timestamp in seconds. */
export const clock = ts => ts ? new Date(ts * 1000).toLocaleString(undefined,
  {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit"}) : "—";

/** Local date and time to the second, 24-hour. */
export const exactTime = ts => Number.isFinite(ts) ? new Date(ts * 1000).toLocaleString(undefined,
  {month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"}) : "—";

/** Exact elapsed time: 1h 2m 3s. */
export const elapsed = s => {
  if (!Number.isFinite(s) || s < 0) return "—";
  s = Math.round(s);
  return [s >= 3600 && Math.floor(s / 3600) + "h", s >= 60 && Math.floor(s % 3600 / 60) + "m", s % 60 + "s"]
    .filter(Boolean).join(" ");
};

/** Round to two decimals; null and undefined read as a dash. */
export const num = v => v == null ? "—" : (Math.round(v * 100) / 100);

/** A measurement with its unit, or a dash when there is none. */
export const value = (v, unit = "") => v == null ? "—" : num(v) + unit;

/** Group nodes by site, keeping first-seen order. */
export const bySite = list => {
  const sites = new Map();
  for (const n of list) {
    if (!sites.has(n.site)) sites.set(n.site, []);
    sites.get(n.site).push(n);
  }
  return [...sites];
};
