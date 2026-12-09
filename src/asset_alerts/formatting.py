"""Readable timestamps, money formatting, and Discord text helpers."""

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal

type TimestampFormatter = Callable[[datetime | str], str]


def _datetime(value: datetime | str) -> datetime:
    result = datetime.fromisoformat(value) if isinstance(value, str) else value
    if result.utcoffset() is None:
        raise ValueError("Display timestamps must include a timezone.")
    return result


def local_timestamp(value: datetime | str) -> str:
    return _datetime(value).astimezone().strftime("%b %-d, %Y at %-I:%M %p %Z")


def discord_timestamp(value: datetime | str) -> str:
    # Discord renders both parts using the reader's timezone and locale, and
    # keeps the relative age current as the message gets older.
    seconds = int(_datetime(value).timestamp())
    return f"<t:{seconds}:f> (<t:{seconds}:R>)"


def format_money(value: Decimal | str) -> str:
    price = value if isinstance(value, Decimal) else Decimal(value)
    if price == 0 or abs(price) >= Decimal("0.01"):
        return f"${price:,.2f}"
    return f"${price:.4g}"


def format_percent(value: Decimal | str, *, signed: bool = True) -> str:
    percent = value if isinstance(value, Decimal) else Decimal(value)
    return f"{percent:+.2f}%" if signed else f"{percent:.2f}%"


def format_duration(seconds: int) -> str:
    if seconds <= 0:
        return "none"
    if seconds % 86400 == 0:
        days = seconds // 86400
        return f"{days}d"
    if seconds % 3600 == 0:
        hours = seconds // 3600
        return f"{hours}h"
    if seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes}m"
    return f"{seconds}s"


def format_bytes(size: int) -> str:
    units = ("B", "KB", "MB", "GB")
    value = float(max(size, 0))
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def truncate_discord(text: str, limit: int = 1950) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
