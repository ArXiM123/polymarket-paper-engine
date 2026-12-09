"""Optional best-effort Telegram delivery."""

import html
import json
import logging
import os
from urllib.request import Request, urlopen

LOG = logging.getLogger(__name__)


def message_line(event):
    pocket = html.escape(event["pocket"])
    title = html.escape(str(event.get("title", ""))[:180])
    outcome = html.escape(str(event.get("outcome", ""))[:40])
    if event["type"] == "filled":
        return (f"<b>{pocket} · Fill</b> {title} ({outcome}) "
                f"@ {event['fill_price']:.4f} · ${event['stake_usdc']:.2f}")
    if event["type"] == "settled":
        result = "WIN" if event["payout_usdc"] > 0 else "LOSS"
        return f"<b>{pocket} · {result}</b> {title} ({outcome}) · {event['pnl_usdc']:+.2f} USDC"
    if event["type"] == "circuit_breaker":
        return f"<b>{pocket} · Entries paused</b> · drawdown {event['drawdown_pct']:.2f}%"
    return None


def notify(events):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    lines = [line for event in events if (line := message_line(event))]
    batch = []
    length = 0

    def send(text):
        try:
            request = Request(f"https://api.telegram.org/bot{token}/sendMessage",
                              data=json.dumps(dict(chat_id=chat_id, text=text,
                                                   parse_mode="HTML")).encode(),
                              headers={"Content-Type": "application/json"})
            with urlopen(request, timeout=15) as response:
                if not json.load(response).get("ok"):
                    LOG.warning("Telegram rejected the notification")
        except Exception as error:
            # Exception messages can contain the endpoint and its token.
            if hasattr(error, "close"):
                error.close()
            LOG.warning("Telegram delivery failed (%s)", type(error).__name__)

    for line in lines:
        if length + len(line) + 1 > 3500:
            send("\n".join(batch))
            batch = []
            length = 0
        batch.append(line)
        length += len(line) + 1
    if batch:
        send("\n".join(batch))
