"""Domain types; no Discord or network dependencies."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import StrEnum

_GROUPED_NUMBER_RE = re.compile(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$")
_PLAIN_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)?$")


class Asset(StrEnum):
    GOLD = "gold"
    SILVER = "silver"
    BITCOIN = "bitcoin"

    @property
    def symbol(self) -> str:
        return {self.GOLD: "XAU", self.SILVER: "XAG", self.BITCOIN: "BTC"}[self]

    @property
    def unit(self) -> str:
        return "BTC" if self == self.BITCOIN else "troy oz"


class Direction(StrEnum):
    ABOVE = "above"
    BELOW = "below"


class MoveDirection(StrEnum):
    UP = "up"
    DOWN = "down"
    EITHER = "either"


class MoveWindow(StrEnum):
    H1 = "1h"
    H24 = "24h"
    D7 = "7d"

    @property
    def seconds(self) -> int:
        return {self.H1: 3600, self.H24: 86400, self.D7: 604800}[self]

    @property
    def timedelta(self) -> timedelta:
        return timedelta(seconds=self.seconds)

    @classmethod
    def from_seconds(cls, seconds: int) -> "MoveWindow":
        for member in cls:
            if member.seconds == seconds:
                return member
        raise ValueError(f"Unsupported move window: {seconds}s.")


class ChartTarget(StrEnum):
    GOLD = "gold"
    SILVER = "silver"
    BITCOIN = "bitcoin"
    COMPARE = "compare"
    GOLD_SILVER = "gold-silver"


class ChartPeriod(StrEnum):
    H24 = "24h"
    D7 = "7d"
    D30 = "30d"
    ALL = "all"

    @property
    def timedelta(self) -> timedelta | None:
        return {
            self.H24: timedelta(hours=24),
            self.D7: timedelta(days=7),
            self.D30: timedelta(days=30),
            self.ALL: None,
        }[self]

    @property
    def label(self) -> str:
        return {
            self.H24: "24 hours",
            self.D7: "7 days",
            self.D30: "30 days",
            self.ALL: "all history",
        }[self]


def utcnow() -> datetime:
    return datetime.now(UTC)


def positive_price(value: object) -> Decimal:
    try:
        price = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Price must be a positive number, for example 3000.50.") from exc
    if not price.is_finite() or price <= 0 or price > Decimal("1000000000000"):
        raise ValueError("Price must be finite, positive, and at most 1 trillion USD.")
    return price


def parse_user_price(text: str) -> Decimal:
    """Parse user-entered USD price strings such as '3000.50', '$3,000.50', or '45,000'."""
    cleaned = text.strip()
    if cleaned.startswith("$"):
        cleaned = cleaned[1:].strip()
    if "," in cleaned:
        if not _GROUPED_NUMBER_RE.fullmatch(cleaned):
            raise ValueError("Price must be a positive number, for example 3000.50 or $3,000.50.")
        cleaned = cleaned.replace(",", "")
    elif not _PLAIN_NUMBER_RE.fullmatch(cleaned):
        raise ValueError("Price must be a positive number, for example 3000.50 or $3,000.50.")
    return positive_price(cleaned)


def positive_percent(value: object) -> Decimal:
    try:
        percent = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Percent must be a positive number, for example 5 or 2.5.") from exc
    if not percent.is_finite() or percent <= 0 or percent > Decimal("1000"):
        raise ValueError("Percent must be finite, positive, and at most 1000%.")
    return percent


def parse_user_percent(text: str) -> Decimal:
    """Parse user-entered percentage thresholds such as '5', '2.5%', or '3.5'."""
    cleaned = text.strip()
    if cleaned.endswith("%"):
        cleaned = cleaned[:-1].strip()
    if not _PLAIN_NUMBER_RE.fullmatch(cleaned):
        raise ValueError("Percent must be a positive number, for example 5 or 2.5%.")
    return positive_percent(cleaned)


def sanitize_note(note: str | None) -> str | None:
    if note is None:
        return None
    cleaned = " ".join(note.split())
    if not cleaned:
        return None
    if len(cleaned) > 120:
        raise ValueError("Note must be 120 characters or fewer.")
    return cleaned


@dataclass(frozen=True)
class Quote:
    asset: Asset
    price: Decimal
    updated_at: datetime

    def is_fresh(self, now: datetime, max_age_seconds: int) -> bool:
        age = (now - self.updated_at).total_seconds()
        return -60 <= age <= max_age_seconds


def matches(direction: Direction, threshold: Decimal, price: Decimal) -> bool:
    # Thresholds are inclusive: hitting the target is enough.
    return price >= threshold if direction == Direction.ABOVE else price <= threshold


def matches_move(
    direction: MoveDirection, threshold_percent: Decimal, change_percent: Decimal
) -> bool:
    # Percentage-move thresholds are inclusive.
    if direction == MoveDirection.UP:
        return change_percent >= threshold_percent
    if direction == MoveDirection.DOWN:
        return change_percent <= -threshold_percent
    return abs(change_percent) >= threshold_percent
