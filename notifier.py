"""Optional best-effort Telegram delivery."""

import html
import http.client
import json
import logging
import os
import socket
from urllib.request import HTTPSHandler, Request, build_opener

LOG = logging.getLogger(__name__)


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """Prefer IPv4 so broken mobile/Android IPv6 routes do not stall Telegram delivery."""

    def connect(self):
        if self._tunnel_host:
            super().connect()
            return
        err = None
        for af, socktype, proto, _, sa in socket.getaddrinfo(
                self.host, self.port, socket.AF_INET, socket.SOCK_STREAM):
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(self.timeout)
                sock.connect(sa)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as exc:
                err = exc
                if sock is not None:
                    sock.close()
        raise err or OSError("IPv4 connection failed")


class _IPv4HTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_IPv4HTTPSConnection, req, context=self._context)


_OPENER = build_opener(_IPv4HTTPSHandler())


def urlopen(request, timeout=15):
    return _OPENER.open(request, timeout=timeout)


def message_line(event):
    pocket = html.escape(event["pocket"], quote=True)
    title = html.escape(str(event.get("title", ""))[:180], quote=True)
    outcome = html.escape(str(event.get("outcome", ""))[:40], quote=True)
    if event["type"] == "filled":
        return (f"<b>{pocket} · Fill</b> {title} ({outcome}) "
                f"@ {event['fill_price']:.4f} · ${event['stake_usdc']:.2f}")
    if event["type"] == "settled":
        result = "WIN" if event["payout_usdc"] > 0 else "LOSS"
        return f"<b>{pocket} · {result}</b> {title} ({outcome}) · {event['pnl_usdc']:+.2f} USDC"
    if event["type"] == "circuit_breaker":
        return f"<b>{pocket} · Entries paused</b> · drawdown {event['drawdown_pct']:.2f}%"
    return None


def send_telegram(text, *, token=None, chat_id=None, silent=False) -> bool:
    """Deliver an HTML message without exposing credentials in diagnostics."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN") if token is None else token
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") if chat_id is None else chat_id
    if not token or not chat_id:
        return False

    try:
        payload = dict(chat_id=chat_id, text=text, parse_mode="HTML")
        if silent:
            payload["disable_notification"] = True
        request = Request(f"https://api.telegram.org/bot{token}/sendMessage",
                          data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=15) as response:
            result = json.load(response)
            if isinstance(result, dict) and result.get("ok") is True:
                return True
        LOG.warning("Telegram rejected the notification")
    except Exception as error:
        # HTTP errors own a response stream, and their messages can expose the token.
        if hasattr(error, "close"):
            try:
                error.close()
            except Exception:
                pass
        LOG.warning("Telegram delivery failed (%s)", type(error).__name__)
    return False


def notify(events):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    lines = [line for event in events if (line := message_line(event))]
    batch = []
    length = 0

    for line in lines:
        if length + len(line) + 1 > 3500:
            send_telegram("\n".join(batch), token=token, chat_id=chat_id)
            batch = []
            length = 0
        batch.append(line)
        length += len(line) + 1
    if batch:
        send_telegram("\n".join(batch), token=token, chat_id=chat_id)
