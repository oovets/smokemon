"""Outbound transports for operator-managed destinations. No network I/O during validation."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import smtplib
import socket
import ssl
import urllib.request
from email.message import EmailMessage
from urllib.parse import urlsplit

from . import config, notify

_TIMEOUT = 10


def request(target, title, body, event, alert=None, *, slack_payload=None):
    kind, url = target["kind"], target["url"]
    if kind == "telegram":
        data = {"chat_id": target["chat"], "text": f"{title}\n{body}"[:4096],
                "link_preview_options": {"is_disabled": True}}
    elif kind == "teams":
        card = {"type": "AdaptiveCard", "version": "1.2", "body": [
            {"type": "TextBlock", "text": title, "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "text": body, "wrap": True}]}
        data = {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive",
                "contentUrl": None, "content": card}]}
    elif kind == "pagerduty":
        # A resolve for a test-only identity checks the integration without paging a human.
        identity = "test" if event == "test" else "alert:" + alert["key"]
        digest = hashlib.sha256(f"{config.NODE}:{target['id']}:{identity}".encode()).hexdigest()
        data = {"routing_key": target["routing_key"], "dedup_key": "smokemon-" + digest,
                "event_action": "trigger" if event == "firing" else "resolve"}
        if event == "firing":
            data["payload"] = {"summary": body[:1024], "source": alert["node"],
                               "severity": ["", "info", "warning", "error", "critical"][alert["severity"]]}
    else:
        return notify.build_request(url, title, body, kind, slack_payload=slack_payload)
    return urllib.request.Request(url, data=json.dumps(data).encode(), headers={"Content-Type": "application/json"})


class PrivateAddress(Exception):
    pass


def _post(req):
    """Connect to a checked literal IP. Preserve TLS hostname verification, never follow redirects."""
    u = urlsplit(req.full_url)
    secure = u.scheme == "https"
    trusted = f"{u.scheme}://{u.netloc}".lower() in config.NOTIFY_PRIVATE_ORIGINS
    if not secure and not (trusted and u.scheme == "http"):
        raise PrivateAddress
    port = u.port or (443 if secure else 80)
    addresses = socket.getaddrinfo(u.hostname, port, type=socket.SOCK_STREAM)
    for _, _, _, _, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if not trusted and (not ip.is_global or ip.is_multicast or ip.is_reserved):
            raise PrivateAddress
    # Prefer IPv4 on dual-stack sites with no working IPv6 route.
    addresses.sort(key=lambda result: result[0] != socket.AF_INET)
    conn = http.client.HTTPConnection(u.hostname, port, timeout=_TIMEOUT)
    try:
        conn.sock = socket.create_connection((addresses[0][4][0], port), timeout=_TIMEOUT)
        if secure:
            conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=u.hostname)
        headers = dict(req.header_items())
        headers["Host"] = u.netloc
        conn.request("POST", req.selector or "/", req.data, headers)
        with conn.getresponse() as response:
            return response.status
    finally:
        conn.close()


def _email(address, title, body):
    message = EmailMessage()
    message["From"] = config.SMTP_FROM
    message["To"] = address
    message["Subject"] = " ".join(title.splitlines())
    message.set_content(body)
    context = ssl.create_default_context()
    implicit = config.SMTP_PORT == 465
    client = smtplib.SMTP_SSL if implicit else smtplib.SMTP
    with client(config.SMTP_HOST, config.SMTP_PORT, timeout=_TIMEOUT, **({"context": context} if implicit else {})) as smtp:
        if not implicit:
            smtp.starttls(context=context)
        if config.SMTP_USER:
            smtp.login(config.SMTP_USER, config.SMTP_PASSWORD)
        smtp.send_message(message)


def deliver(target, title, body, event, alert=None, *, slack_payload=None):
    """An empty error means accepted. Only fixed labels and numeric status codes leave this layer."""
    try:
        if target.get("missing"):
            return "Credentials unavailable. Replace the destination."
        if target["id"] == 0:
            options = {"slack_payload": slack_payload} if slack_payload is not None else {}
            return "" if notify.send(title, body, **options) else "Delivery failed"
        if target["kind"] == "email":
            if not (config.SMTP_HOST and config.SMTP_FROM):
                return "Configure SMTP on the hub."
            _email(target["address"], title, body)
            return ""
        status = _post(request(target, title, body, event, alert, slack_payload=slack_payload))
        return "" if 200 <= status < 300 else f"HTTP {status}"
    except PrivateAddress:
        return "Private destination blocked. Check the hub origin allowlist."
    except ssl.SSLError:
        return "TLS verification failed"
    except TimeoutError:
        return "Connection timed out"
    except smtplib.SMTPException:
        return "SMTP delivery failed"
    except (OSError, http.client.HTTPException):
        return "Connection failed"
    except Exception:
        return "Invalid destination or payload"
