"""Slack cards for routed hub alerts. Keep structured data until the last step."""

import html
import math
from collections import defaultdict
from datetime import datetime, timezone

from . import alerts, analyze

_LEVEL = {1: "\N{LARGE BLUE CIRCLE} Info", 2: "\N{LARGE ORANGE CIRCLE} Varning", 3: "\N{LARGE RED CIRCLE} Larm", 4: "\N{LARGE RED CIRCLE} Kritiskt"}
_ISSUES = {
    "contact": "Förlorad kontakt",
    "coverage": "Mätningar saknas",
    "ping.loss": "Paketförlust",
    "ping.loss_run": "Ihållande paketförlust",
    "ping.late": "Försenade svar",
    "ping.rtt_med": "Hög svarstid",
    "wifi.rssi": "Svag Wi-Fi-signal",
    "wifi.unstable": "Instabilt Wi-Fi",
    "host.temp": "Hög temperatur",
    "host.mem": "Hög minnesanvändning",
    "host.swap": "Hög swap-användning",
    "host.psi_cpu": "Hög CPU-belastning",
    "host.psi_io": "Lång väntan på I/O",
    "disk.used_pct": "Ont om diskutrymme",
    "disk.inode_used_pct": "Få lediga inoder",
    "net.err_rate": "Nätverksfel",
}
_PEAKS = {
    "ping.loss": "Högsta förlust", "ping.loss_run": "Högsta förlust", "ping.rtt_med": "Högsta svarstid",
    "wifi.rssi": "Svagaste signal", "host.temp": "Högsta temperatur",
    "disk.used_pct": "Använt utrymme", "disk.inode_used_pct": "Använda inoder",
}
_NETWORK = {
    "local": "Störning i det lokala nätet",
    "upstream": "Störning bortom gatewayen",
    "external": "Störning mot externt mål",
    "outage": "Nätverksavbrott",
    "changed": "Gatewayen har slutat svara på ping",
    "filtered": "Gatewayen svarar inte på ping",
    "ap": "Störning vid gemensam accesspunkt",
}
_HEALTH = ("contact", "coverage")


def _clean(value, limit=255):
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _literal(value):
    # Escape Slack control characters and keep supplied names out of formatting syntax.
    text = html.escape(_clean(value), quote=False)
    if any(c in text for c in "*_`~"):
        return "`" + text.replace("`", "ʼ") + "`"
    return text


def _markup(text):
    return {"type": "mrkdwn", "text": text, "verbatim": True}


def _duration(seconds):
    if seconds is None:
        return "Okänd tid"
    minutes, s = divmod(max(0, round(seconds)), 60)
    hours, m = divmod(minutes, 60)
    days, h = divmod(hours, 24)
    parts = [(days, "dygn"), (h, "tim"), (m, "min"), (s, "s")]
    return " ".join([f"{n} {unit}" for n, unit in parts if n][:2]) or "0 s"


def _issue(a):
    kind, label = a["kind"], a.get("label")
    if kind.startswith("app."):
        return "Fel i applikationskontrollen " + _clean(kind[4:])
    issue = _NETWORK.get(a.get("path_issue")) or _ISSUES.get(kind, _clean(kind))
    if a.get("path_issue") == "ap":
        return issue + " · " + _clean(a["ap_issue"])
    if a.get("path_issue") in _NETWORK:
        return issue + (" · " + _clean(label) if label and label != "-" else "")
    if kind == "coverage" and a.get("faults"):
        return issue + " för " + _clean(", ".join(a["faults"]))
    if kind not in _HEALTH and label and label != "-":
        return issue + (" till " if kind.startswith("ping.") else " · ") + _clean(label)
    return issue


def _reading(a):
    kind, label = a["kind"], a.get("label", "")
    if kind in (*_HEALTH, "wifi.unstable") or (kind.startswith("app.") and label not in ("age", "value")):
        return ""
    unit = analyze.unit(kind, label)

    def format_value(value):
        if not isinstance(value, (float, int)) or not math.isfinite(value):
            return ""
        number = f"{value:.4g}".replace(".", ",")
        return f"{number} {unit}".rstrip()

    peak, threshold = format_value(a.get("worst_value")), format_value(a.get("threshold"))
    if peak and threshold:
        return f"{peak}  ·  gräns {threshold}"
    return peak


def _link(a):
    if not a.get("key"):
        return ""
    url = alerts._link(a)
    if not url.startswith(("https://", "http://")) or len(url) > 1024 or any(c in "<>|" or c.isspace() for c in url):
        return ""
    label = "Öppna nod" if a["kind"] in _HEALTH else "Öppna incident"
    return f"<{html.escape(url, quote=False)}|{label} \N{NORTH EAST ARROW}>"


def _start(a):
    ts = a.get("since", a.get("opened_ts"))
    if not ts or not 0 < ts < 253402300800:
        return ""
    stamp = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"Start <!date^{int(ts)}^{{date_short_pretty}} {{time}}|{stamp}>"


def _sets(group):
    # Only combine the same symptom and target at the same store. Unassigned nodes
    # do not constitute a store. Each source retains its own duration, peak and link.
    cards = defaultdict(list)
    for a in sorted(group, key=lambda a: -a["severity"]):
        site = a.get("site") or ("node", a["node"])
        cards[site, a["severity"], a["kind"], _issue(a)].append(a)
    return cards.values()


def batches(group):
    # Reserve a header, location, divider and one row per node. A standalone
    # card uses its row for a context block. Slack permits 50 blocks per message.
    batch, size = [], 0
    for members in _sets(group):
        for start in range(0, len(members), 47):
            part = members[start:start + 47]
            cost = 3 + len(part)
            if batch and size + cost > 50:
                yield batch
                batch, size = [], 0
            batch.extend(part)
            size += cost
    if batch:
        yield batch


def _card(event, members):
    a = members[0]
    site = a.get("site") or "Ej tilldelad"
    status = {"test": "\N{TEST TUBE} TEST", "resolved": "\N{LARGE GREEN CIRCLE} Återställt"}.get(event, _LEVEL[a["severity"]])
    issue = _issue(a)
    headline = _clean(f"{status} · {issue}", 150)
    blocks = [{"type": "header", "text": {"type": "plain_text", "text": headline, "emoji": False}}]
    duration_label = "Pågått i" if event == "firing" else "Varade i"
    summary = []
    if len(members) > 1:
        count = len({item["node"] for item in members})
        nodes = "1 nod" if count == 1 else f"{count} noder"
        blocks.append({"type": "section", "text": _markup(f"*Butik*  {_literal(site)}  ·  *{nodes}*")})
    for item in members:
        node = item["node"]
        duration = _duration(item.get("duration_s"))
        value = _reading(item)
        peak = _PEAKS.get(item["kind"], "Värsta mätvärde")
        summary.append(" · ".join(filter(None, [status, _clean(site), _clean(node), issue, duration, value])))
        if len(members) > 1:
            line = [_literal(node), duration, f"{peak.lower()} {value}" if value else "", _link(item)]
            blocks.append({"type": "section", "text": _markup("  ·  ".join(filter(None, line)))})
            continue
        fields = [("Butik", _literal(site)), ("Nod", _literal(node)), (duration_label, duration)]
        if value:
            fields.append((peak, value))
        blocks.append({"type": "section", "fields": [_markup(f"*{k}*\n{v}") for k, v in fields]})
        context = [_start(item), _link(item)]
        if event == "test":
            context.insert(0, "Test av avslutat larm. Ingen åtgärd krävs." if item.get("key")
                           else "Simulerat larm. Ingen incident har skapats.")
        if any(context):
            blocks.append({"type": "context", "elements": [_markup("   ·   ".join(filter(None, context)))]})
    return blocks, summary


def render(event, group):
    """Use a fictional example for dashboard tests. No incident or store lookup."""
    if event == "test" and not group:
        group = [dict(site="Exempelbutiken", node="demo-01", kind="ping.loss", label="1.1.1.1",
                      severity=3, duration_s=320, worst_value=35, threshold=10)]
    blocks, summary = [], []
    for members in _sets(group):
        card, lines = _card(event, members)
        if blocks:
            blocks.append({"type": "divider"})
        blocks.extend(card)
        summary.extend(lines)
    title = summary[0] + (f" (+{len(group) - 1})" if len(group) > 1 else "")
    return title, {"blocks": blocks, "text": html.escape("\n".join(summary), quote=False)[:3900],
                   "mrkdwn": False, "unfurl_links": False, "unfurl_media": False}
