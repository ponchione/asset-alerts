"""Independent price checks and durable, retryable notification delivery."""

import logging
from datetime import datetime
from decimal import Decimal

from asset_alerts.formatting import (
    TimestampFormatter,
    discord_timestamp,
    format_duration,
    format_money,
    format_percent,
    local_timestamp,
)
from asset_alerts.models import Asset, MoveWindow, utcnow

log = logging.getLogger(__name__)


def _row_get(row, key: str, default=None):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def alert_message(delivery, owner_id: int) -> str:
    asset = Asset(delivery["asset"])
    rule_type = _row_get(delivery, "rule_type", "price") or "price"
    repeat = bool(_row_get(delivery, "repeat", 0))
    cooldown = int(_row_get(delivery, "cooldown_seconds", 0) or 0)
    note = _row_get(delivery, "note")
    cadence = f"recurring (cooldown {format_duration(cooldown)})" if repeat else "one-time"

    if rule_type == "move":
        window_seconds = int(_row_get(delivery, "window_seconds", 86400) or 86400)
        window_label = MoveWindow.from_seconds(window_seconds).value
        change_pct = _row_get(delivery, "change_percent")
        pct_text = format_percent(change_pct) if change_pct is not None else "moved"
        baseline_price = _row_get(delivery, "baseline_price")
        baseline_time = _row_get(delivery, "baseline_time")
        direction_text = {
            "up": "up",
            "down": "down",
            "either": "up or down",
        }.get(delivery["direction"], delivery["direction"])
        lines = [
            f"<@{owner_id}> **{asset.value.title()} moved {pct_text} in {window_label}**",
            f"Observed: {format_money(delivery['price'])} USD / {asset.unit}",
        ]
        if baseline_price and baseline_time:
            lines.append(
                f"Baseline: {format_money(baseline_price)} at {discord_timestamp(baseline_time)}"
            )
        lines.append(
            f"Rule: {direction_text} ≥ {Decimal(delivery['threshold']):.2f}% in {window_label}"
        )
        if note:
            lines.append(f"Note: {note}")
        lines.extend(
            [
                f"Quote time: {discord_timestamp(delivery['quote_time'])}",
                f"Alert #{delivery['alert_id']} · {cadence} · source: gold-api.com",
                "This records the quote when triggered; delivery may be delayed during an outage.",
            ]
        )
        return "\n".join(lines)

    lines = [
        f"<@{owner_id}> **{asset.value.title()} reached your target**",
        f"Observed: {format_money(delivery['price'])} USD / {asset.unit}",
        f"Target: {delivery['direction']} or equal to {format_money(delivery['threshold'])}",
    ]
    if note:
        lines.append(f"Note: {note}")
    lines.extend(
        [
            f"Quote time: {discord_timestamp(delivery['quote_time'])}",
            f"Alert #{delivery['alert_id']} · {cadence} · source: gold-api.com",
            "This records the quote when triggered; delivery may be delayed during an outage.",
        ]
    )
    return "\n".join(lines)


class Monitor:
    def __init__(self, store, provider, notify, max_age: int = 900, poll_seconds: int = 300):
        self.store = store
        self.provider = provider
        self.notify = notify
        self.max_age = max_age
        self.poll_seconds = poll_seconds

    async def check_prices(self) -> None:
        for asset in Asset:
            try:
                quote = await self.provider.fetch(asset)
                self.store.record_and_evaluate(
                    quote, utcnow(), self.max_age, poll_seconds=self.poll_seconds
                )
            except Exception as exc:
                # A single bad feed must not suppress the other assets. Store
                # only the exception class, keeping network credentials out of logs.
                error = f"Price check failed ({type(exc).__name__}); will retry."
                self.store.health(asset, utcnow(), error)
                log.warning("%s: %s", asset.value, error)

    async def deliver(self) -> None:
        for item in self.store.pending():
            try:
                message_id = await self.notify(item)
            except Exception as exc:
                self.store.failed(
                    item["id"], f"Delivery failed ({type(exc).__name__}); will retry."
                )
                log.warning(
                    "Delivery failed for alert %s (%s)", item["alert_id"], type(exc).__name__
                )
                # Avoid repeatedly hitting an unavailable Discord channel.
                break
            else:
                self.store.delivered(item["id"], message_id)


def price_text(
    asset: Asset,
    quote,
    max_age: int,
    now: datetime,
    *,
    format_time: TimestampFormatter = local_timestamp,
) -> str:
    age = "" if quote.is_fresh(now, max_age) else " [STALE: alerts skipped]"
    return (
        f"{asset.value.title()}: {format_money(quote.price)} USD / {asset.unit}{age}\n"
        f"  Quote time: {format_time(quote.updated_at)}"
    )
