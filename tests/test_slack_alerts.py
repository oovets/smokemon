"""Exercise the actual hub delivery path up to the outbound HTTP call."""

import json

import pytest

from smokemon import config, delivery, outbound

SLACK = dict(id=1, kind="slack", url="https://hooks.slack.com/services/secret")
LOSS = dict(key="abc", site="Norrmalm", node="kassa-03", kind="ping.loss", label="1.1.1.1",
            severity=3, opened_ts=1700000000, duration_s=1770, worst_value=50.0, threshold=10.0,
            detail="ping.loss/1.1.1.1 for 29m30s, worst 50%")


@pytest.fixture
def send(monkeypatch):
    sent = []
    monkeypatch.setattr(config, "PUBLIC_URL", "https://monitor.example")
    monkeypatch.setattr(config, "ALERT_NOTIFY_RESOLVED", True)
    monkeypatch.setattr(outbound, "_post", lambda req: sent.append(json.loads(req.data)) or 200)

    def run(event, group):
        _, error = delivery.send(SLACK, event, group)
        assert not error and len(sent) == 1
        data = sent.pop()
        assert 0 < len(data["blocks"]) <= 50
        assert len(data["text"]) <= 4000
        assert "services/secret" not in repr(data)
        return data

    return run


def _visible(data, kind=None):
    texts = []
    for block in data["blocks"]:
        parts = [block.get("text", {}), *block.get("fields", []), *block.get("elements", [])]
        texts.extend(p["text"] for p in parts if "text" in p and (not kind or p["type"] == kind))
    return "\n".join(texts)


@pytest.mark.parametrize(("event", "status"), [("firing", "Paketförlust"), ("resolved", "Återställt"), ("test", "TEST")])
def test_loss_card_and_mobile_summary(send, event, status):
    data = send(event, [LOSS])
    visible = _visible(data)
    for text in (visible, data["text"]):
        for value in (status, "Norrmalm", "kassa-03", "Paketförlust", "29 min 30 s"):
            assert value in text
    assert "1.1.1.1" in visible and "50 %" in visible
    assert "https://monitor.example/#incident=abc" in _visible(data, "mrkdwn")
    assert not data["unfurl_links"] and not data["unfurl_media"]


def test_node_input_cannot_create_links_or_mentions(send):
    alert = dict(LOSS, site="<!channel>", node="<@U123>", label="<https://evil.example|here>", key="a|b>")
    data = send("firing", [alert])
    markup = _visible(data, "mrkdwn")
    assert "https://monitor.example/#incident=a%7Cb%3E" in markup
    for text in (markup, data["text"]):
        assert "<!channel>" not in text and "<@U123>" not in text and "<https://evil.example" not in text


@pytest.mark.parametrize("kind", ["coverage", "contact"])
def test_health_alert_without_site_links_to_node(send, kind):
    alert = dict(key=kind + ":pi-7", node="pi-7", site="", kind=kind, label="-", severity=4,
                 duration_s=600, detail="Missing checks: ping." if kind == "coverage" else "No recent heartbeat.")
    data = send("firing", [alert])
    for text in (_visible(data), data["text"]):
        assert "pi-7" in text and "10 min" in text and "None" not in text
    assert "https://monitor.example/#node=pi-7" in _visible(data, "mrkdwn")


@pytest.mark.parametrize("related", [True, False])
def test_batches_show_every_node_even_during_a_large_outage(send, related):
    alerts = [dict(LOSS, node=f"pi-{i:03}", key=f"uid-{i}", site="Norrmalm" if related else f"Store {i}")
              for i in range(60)]
    delivered = []
    for batch in delivery.batches(SLACK, "firing", alerts):
        visible = _visible(send("firing", batch))
        for item in batch:
            assert item["node"] in visible
            delivered.append(item["key"])
    assert sorted(delivered) == sorted(item["key"] for item in alerts)

def test_dashboard_test_is_a_fictional_alert_without_a_broken_link(send):
    data = send("test", [])
    text = _visible(data)
    assert "TEST" in text and "Exempelbutiken" in text and "demo-01" in text
    assert "Simulerat" in text and "Paketförlust" in text
    assert "https://" not in text


def test_wifi_uses_minimum_and_original_threshold(send):
    data = send("firing", [dict(LOSS, kind="wifi.rssi", label="-", threshold=-80, worst_value=-87.5)])
    text = _visible(data)
    assert "Svag Wi-Fi-signal" in text and "Svagaste signal" in text
    assert "-87,5 dBm" in text and "gräns -80 dBm" in text
    assert "Pågått i" in text and "ping.loss" not in text


def test_group_keeps_durations_and_links_separate(send):
    text = _visible(send("firing", [LOSS, dict(LOSS, key="def", node="pi-2", duration_s=125)]))
    assert "2 noder" in text and "29 min 30 s" in text and "2 min 5 s" in text
    assert "#incident=abc" in text and "#incident=def" in text
    text = _visible(send("resolved", [LOSS, dict(LOSS, key="def")]))
    assert "2 noder" not in text


def test_environment_slack_also_uses_cards(monkeypatch):
    from unittest.mock import patch

    monkeypatch.setattr(config, "NOTIFY_URL", SLACK["url"])
    monkeypatch.setattr(config, "NOTIFY_KIND", "")
    with patch("urllib.request.urlopen") as post:
        post.return_value.__enter__.return_value.status = 200
        _, error = delivery.send(dict(SLACK, id=0), "firing", [LOSS])
        assert not error
        data = json.loads(post.call_args.args[0].data)
        assert "Butik" in _visible(data) and "29 min 30 s" in data["text"]
