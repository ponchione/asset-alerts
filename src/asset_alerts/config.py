"""Environment configuration; secrets are never included in diagnostic output."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _bool_env(name: str, default: str = "false") -> bool:
    raw = os.environ.get(name, default).strip().lower()
    if raw not in {"true", "false"}:
        raise ValueError(f"{name} must be true or false.")
    return raw == "true"


@dataclass(frozen=True)
class Settings:
    token: str = field(default="", repr=False)
    owner_id: int = 0
    guild_id: int = 0
    channel_id: int = 0
    poll_seconds: int = 300
    max_quote_age_seconds: int = 900
    database_path: Path = Path("data/alerts.sqlite3")
    briefing_enabled: bool = False
    briefing_time: str = "08:00"
    briefing_timezone: str = "America/New_York"
    backup_enabled: bool = False
    backup_dir: Path = Path("data/backups")
    backup_keep: int = 14

    @classmethod
    def from_env(cls) -> "Settings":
        def number(name: str, default: int, minimum: int) -> int:
            try:
                value = int(os.environ.get(name, "").strip() or default)
            except ValueError as exc:
                raise ValueError(f"{name} must be an integer.") from exc
            if value < minimum:
                raise ValueError(f"{name} must be at least {minimum}.")
            return value

        briefing_enabled = _bool_env("BRIEFING_ENABLED", "false")
        briefing_time = os.environ.get("BRIEFING_TIME", "08:00").strip()
        if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", briefing_time):
            raise ValueError("BRIEFING_TIME must be HH:MM in 24-hour time.")
        timezone = os.environ.get("BRIEFING_TIMEZONE", "America/New_York").strip()
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                "BRIEFING_TIMEZONE must be an IANA timezone, e.g. America/New_York."
            ) from exc

        backup_enabled = _bool_env("BACKUP_ENABLED", "false")
        backup_dir = Path(os.environ.get("BACKUP_DIR", "").strip() or "data/backups")
        backup_keep = number("BACKUP_KEEP", 14, 1)

        return cls(
            token=os.environ.get("DISCORD_TOKEN", "").strip(),
            owner_id=number("DISCORD_OWNER_ID", 0, 0),
            guild_id=number("DISCORD_GUILD_ID", 0, 0),
            channel_id=number("DISCORD_CHANNEL_ID", 0, 0),
            poll_seconds=number("POLL_SECONDS", 300, 30),
            max_quote_age_seconds=number("MAX_QUOTE_AGE_SECONDS", 900, 30),
            database_path=Path(os.environ.get("DATABASE_PATH") or "data/alerts.sqlite3"),
            briefing_enabled=briefing_enabled,
            briefing_time=briefing_time,
            briefing_timezone=timezone,
            backup_enabled=backup_enabled,
            backup_dir=backup_dir,
            backup_keep=backup_keep,
        )

    def missing_discord_settings(self) -> list[str]:
        return [
            name
            for name, value in (
                ("DISCORD_TOKEN", self.token),
                ("DISCORD_OWNER_ID", self.owner_id),
                ("DISCORD_GUILD_ID", self.guild_id),
                ("DISCORD_CHANNEL_ID", self.channel_id),
            )
            if not value
        ]

    def require_discord(self) -> None:
        missing = self.missing_discord_settings()
        if missing:
            raise ValueError("Set these in .env first: " + ", ".join(missing))
