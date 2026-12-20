// @ts-check
// Can the operator trust what the page shows? One answer for the header chip and the Hub tab.
import { dur } from "./format.mjs";

/**
 * complete: every node reported recently and every sample found its incident.
 * partial:  some nodes are behind or not fully covered, or evidence is arriving without its incident;
 *           views can miss recent problems from those nodes.
 * blind:    the page could not refresh, or no node is reporting at all; "all quiet" is a guess.
 */
export function hubTrust(o, fleet, failure) {
  if (failure) return {level: "blind", label: "Blind", reasons: ["The dashboard could not refresh from the hub."]};
  if (!o) return {level: "unknown", label: "Connecting", reasons: []};
  if (!fleet.length) return {level: "partial", label: "Partial", reasons: ["No node has reported yet."]};
  const live = fleet.filter(n => n.liveness === "live");
  if (!live.length) return {level: "blind", label: "Blind", reasons: ["No node has sent a recent heartbeat."]};
  const reasons = [];
  for (const n of fleet) {
    if (n.liveness !== "live") reasons.push(`${n.node}: last heartbeat ${n.age_s == null ? "never" : dur(n.age_s) + " ago"}`);
    else if (n.coverage !== "ok") reasons.push(`${n.node}: monitoring is incomplete`);
  }
  if (o.orphan_samples) reasons.push(`${o.orphan_samples} samples are waiting for their incident`);
  return reasons.length ? {level: "partial", label: "Partial", reasons} :
    {level: "complete", label: "Complete", reasons: []};
}
