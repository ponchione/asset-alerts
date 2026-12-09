"""Rotating, integrity-verified SQLite backups; never touches manual backups."""

import logging
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from asset_alerts.models import utcnow

log = logging.getLogger(__name__)

AUTO_BACKUP_PREFIX = "auto-alerts-"
AUTO_BACKUP_SUFFIX = ".sqlite3"
_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"


def backup_filename(when: datetime, prefix: str = AUTO_BACKUP_PREFIX) -> str:
    if when.utcoffset() is None:
        raise ValueError("Backup timestamps must include a timezone.")
    return f"{prefix}{when.astimezone(UTC).strftime(_TIMESTAMP_FORMAT)}{AUTO_BACKUP_SUFFIX}"


def parse_auto_backup_time(path: Path) -> datetime | None:
    name = path.name
    if not (name.startswith(AUTO_BACKUP_PREFIX) and name.endswith(AUTO_BACKUP_SUFFIX)):
        return None
    stamp = name[len(AUTO_BACKUP_PREFIX) : -len(AUTO_BACKUP_SUFFIX)]
    try:
        return datetime.strptime(stamp, _TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def list_auto_backups(backup_dir: Path) -> list[tuple[Path, datetime]]:
    """Return managed auto-backups sorted oldest to newest; ignores manual files."""
    if not backup_dir.is_dir():
        return []
    found: list[tuple[Path, datetime]] = []
    for entry in backup_dir.iterdir():
        if not entry.is_file() or entry.is_symlink():
            continue
        parsed = parse_auto_backup_time(entry)
        if parsed is not None:
            found.append((entry, parsed))
    found.sort(key=lambda item: (item[1], item[0].name))
    return found


def run_rotating_backup(
    store, backup_dir: Path, keep: int, now: datetime | None = None
) -> tuple[Path, list[Path]]:
    """Write a verified backup and prune only older managed auto-backups beyond `keep`."""
    if keep < 1:
        raise ValueError("Backup retention count must be at least 1.")
    when = (now or utcnow()).astimezone(UTC)
    destination = backup_dir / backup_filename(when)
    created = store.backup(destination)
    managed = list_auto_backups(backup_dir)
    pruned: list[Path] = []
    excess = len(managed) - keep
    if excess > 0:
        for old_path, _old_time in managed[:excess]:
            if old_path.resolve() == created.resolve():
                continue
            old_path.unlink(missing_ok=True)
            pruned.append(old_path)
    return created, pruned


class DailyBackup:
    """Create at most one verified rotating backup per local day when enabled."""

    def __init__(self, store, settings, clock=utcnow):
        self.store = store
        self.settings = settings
        self.clock = clock

    def run_if_due(self) -> tuple[Path, list[Path]] | None:
        if not self.settings.backup_enabled:
            return None
        now = self.clock().astimezone(UTC)
        tz = ZoneInfo(self.settings.briefing_timezone)
        today = now.astimezone(tz).date()
        existing = list_auto_backups(self.settings.backup_dir)
        if existing and existing[-1][1].astimezone(tz).date() >= today:
            return None
        created, pruned = run_rotating_backup(
            self.store, self.settings.backup_dir, self.settings.backup_keep, now
        )
        log.info(
            "Automated backup created: %s (pruned %d older auto-backups)",
            created.name,
            len(pruned),
        )
        return created, pruned
