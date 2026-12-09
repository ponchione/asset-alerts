"""SQLite rules, price history, and durable notification queues for one bot process."""

import json
import os
import sqlite3
import tempfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from asset_alerts.formatting import (
    TimestampFormatter,
    format_bytes,
    format_money,
    local_timestamp,
)
from asset_alerts.models import (
    Asset,
    Direction,
    MoveDirection,
    MoveWindow,
    Quote,
    matches,
    matches_move,
    positive_percent,
    positive_price,
    sanitize_note,
    utcnow,
)

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset TEXT NOT NULL,
    direction TEXT NOT NULL,
    threshold TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'active',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quotes (
    asset TEXT PRIMARY KEY,
    price TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL UNIQUE REFERENCES alerts(id),
    price TEXT NOT NULL,
    quote_time TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sent_at TEXT,
    message_id TEXT
);
CREATE TABLE IF NOT EXISTS health (
    asset TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL,
    error TEXT
);
"""

HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS quote_history (
    asset TEXT NOT NULL,
    price TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (asset, updated_at)
);
CREATE TABLE IF NOT EXISTS briefings (
    local_date TEXT PRIMARY KEY,
    scheduled_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'sent')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sent_at TEXT,
    message_id TEXT
);
CREATE TABLE IF NOT EXISTS briefing_schedule (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    started_at TEXT NOT NULL
);
"""

V2_SCHEMA = """
ALTER TABLE alerts ADD COLUMN rule_type TEXT NOT NULL DEFAULT 'price';
ALTER TABLE alerts ADD COLUMN window_seconds INTEGER;
ALTER TABLE alerts ADD COLUMN repeat INTEGER NOT NULL DEFAULT 0;
ALTER TABLE alerts ADD COLUMN cooldown_seconds INTEGER NOT NULL DEFAULT 0;
ALTER TABLE alerts ADD COLUMN note TEXT;
ALTER TABLE alerts ADD COLUMN last_triggered_at TEXT;

CREATE TABLE deliveries_v2 (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL REFERENCES alerts(id),
    price TEXT NOT NULL,
    quote_time TEXT NOT NULL,
    created_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    sent_at TEXT,
    message_id TEXT,
    baseline_price TEXT,
    baseline_time TEXT,
    change_percent TEXT
);
INSERT INTO deliveries_v2 (
    id, alert_id, price, quote_time, created_at, status, attempts, last_error, sent_at, message_id
)
SELECT
    id, alert_id, price, quote_time, created_at, status, attempts, last_error, sent_at, message_id
FROM deliveries;
DROP TABLE deliveries;
ALTER TABLE deliveries_v2 RENAME TO deliveries;
CREATE UNIQUE INDEX idx_deliveries_one_pending ON deliveries(alert_id) WHERE status='pending';
CREATE INDEX idx_deliveries_alert_id ON deliveries(alert_id, id DESC);
"""


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Timestamps must include a timezone.")
    return value.astimezone(UTC)


def _timestamp(value: datetime) -> str:
    # Fixed precision keeps SQLite text comparisons chronological, including exact seconds.
    return _utc(value).isoformat(timespec="microseconds")


def compact_briefing_payload(payload_text: str) -> str:
    """Strip bulky chart history points from a sent briefing while keeping summary metadata."""
    try:
        payload = json.loads(payload_text)
    except (ValueError, TypeError):
        return payload_text
    if not isinstance(payload, dict) or not isinstance(payload.get("assets"), list):
        return payload_text
    changed = False
    for asset in payload["assets"]:
        if isinstance(asset, dict) and isinstance(asset.get("history"), list) and asset["history"]:
            asset["history"] = []
            changed = True
    if not changed:
        return payload_text
    payload["history_compacted"] = True
    return json.dumps(payload)


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=5)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA journal_mode=WAL")
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise ValueError(
                    f"Database schema version {version} is newer than supported ({SCHEMA_VERSION})."
                )
            if version < SCHEMA_VERSION:
                steps = ["BEGIN IMMEDIATE;"]
                if version < 1:
                    steps.append(SCHEMA)
                    steps.append(HISTORY_SCHEMA)
                if version < 2:
                    steps.append(V2_SCHEMA)
                steps.append(f"PRAGMA user_version={SCHEMA_VERSION};")
                steps.append("COMMIT;")
                self.db.executescript("\n".join(steps))
        except BaseException:
            self.db.rollback()
            self.db.close()
            raise

    def close(self) -> None:
        self.db.close()

    def latest(self, asset: Asset) -> Quote | None:
        row = self.db.execute("SELECT * FROM quotes WHERE asset=?", (asset.value,)).fetchone()
        if row is None:
            return None
        return Quote(asset, Decimal(row["price"]), datetime.fromisoformat(row["updated_at"]))

    def history(self, asset: Asset, start: datetime, end: datetime) -> list[Quote]:
        rows = self.db.execute(
            """SELECT price, updated_at FROM quote_history
               WHERE asset=? AND updated_at>=? AND updated_at<=? ORDER BY updated_at""",
            (asset.value, _timestamp(start), _timestamp(end)),
        ).fetchall()
        return [
            Quote(asset, Decimal(row["price"]), datetime.fromisoformat(row["updated_at"]))
            for row in rows
        ]

    def observation_before(self, asset: Asset, cutoff: datetime, tolerance: int) -> Quote | None:
        """Return the latest valid observation at or before cutoff within tolerance seconds."""
        cutoff_utc = _utc(cutoff)
        earliest = cutoff_utc - timedelta(seconds=tolerance)
        row = self.db.execute(
            """SELECT price, updated_at FROM quote_history
               WHERE asset=? AND updated_at>=? AND updated_at<=?
               ORDER BY updated_at DESC LIMIT 1""",
            (asset.value, _timestamp(earliest), _timestamp(cutoff_utc)),
        ).fetchone()
        if row is None:
            return None
        price = Decimal(row["price"])
        if not price.is_finite() or price <= 0:
            return None
        return Quote(asset, price, datetime.fromisoformat(row["updated_at"]))

    def history_bounds(self, asset: Asset) -> tuple[datetime | None, datetime | None, int]:
        row = self.db.execute(
            """SELECT MIN(updated_at) first, MAX(updated_at) last, COUNT(*) count
               FROM quote_history WHERE asset=?""",
            (asset.value,),
        ).fetchone()
        return (
            datetime.fromisoformat(row["first"]) if row["first"] else None,
            datetime.fromisoformat(row["last"]) if row["last"] else None,
            row["count"],
        )

    def active_alerts(self, asset: Asset, *, rule_type: str | None = None) -> list[sqlite3.Row]:
        if rule_type is None:
            return self.db.execute(
                "SELECT * FROM alerts WHERE asset=? AND state='active' ORDER BY id",
                (asset.value,),
            ).fetchall()
        return self.db.execute(
            "SELECT * FROM alerts WHERE asset=? AND state='active' AND rule_type=? ORDER BY id",
            (asset.value, rule_type),
        ).fetchall()

    def get_alert(self, alert_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            """SELECT a.*, d.status AS delivery_status FROM alerts a
               LEFT JOIN deliveries d ON d.id = (
                   SELECT MAX(id) FROM deliveries WHERE alert_id = a.id
               )
               WHERE a.id=? AND a.state != 'removed'""",
            (alert_id,),
        ).fetchone()

    def add(
        self,
        asset: Asset,
        direction: Direction,
        threshold: Decimal,
        *,
        repeat: bool = False,
        cooldown_seconds: int = 0,
        note: str | None = None,
    ) -> int:
        price = positive_price(threshold)
        cleaned_note = sanitize_note(note)
        if repeat:
            if cooldown_seconds == 0:
                cooldown_seconds = 3600
            elif cooldown_seconds < 60:
                raise ValueError("Recurring alert cooldown must be at least 60 seconds.")
        elif cooldown_seconds < 0:
            raise ValueError("Cooldown cannot be negative.")
        with self.db:
            cursor = self.db.execute(
                """INSERT INTO alerts
                   (asset, direction, threshold, created_at, rule_type, repeat,
                    cooldown_seconds, note)
                   VALUES (?, ?, ?, ?, 'price', ?, ?, ?)""",
                (
                    asset.value,
                    direction.value,
                    str(price),
                    _timestamp(utcnow()),
                    int(repeat),
                    cooldown_seconds if repeat else 0,
                    cleaned_note,
                ),
            )
        return int(cursor.lastrowid)

    def add_move(
        self,
        asset: Asset,
        direction: MoveDirection,
        percent: Decimal,
        window: MoveWindow,
        *,
        repeat: bool = True,
        cooldown_seconds: int = 86400,
        note: str | None = None,
    ) -> int:
        threshold_pct = positive_percent(percent)
        cleaned_note = sanitize_note(note)
        if repeat and cooldown_seconds < 60:
            raise ValueError("Recurring alert cooldown must be at least 60 seconds.")
        if cooldown_seconds < 0:
            raise ValueError("Cooldown cannot be negative.")
        with self.db:
            cursor = self.db.execute(
                """INSERT INTO alerts
                   (asset, direction, threshold, created_at, rule_type, window_seconds,
                    repeat, cooldown_seconds, note)
                   VALUES (?, ?, ?, ?, 'move', ?, ?, ?, ?)""",
                (
                    asset.value,
                    direction.value,
                    str(threshold_pct),
                    _timestamp(utcnow()),
                    window.seconds,
                    int(repeat),
                    cooldown_seconds if repeat else 0,
                    cleaned_note,
                ),
            )
        return int(cursor.lastrowid)

    def edit(
        self,
        alert_id: int,
        *,
        threshold: Decimal | None = None,
        note: str | None = None,
        clear_note: bool = False,
        repeat: bool | None = None,
        cooldown_seconds: int | None = None,
    ) -> bool:
        row = self.db.execute(
            "SELECT * FROM alerts WHERE id=? AND state IN ('active', 'paused')", (alert_id,)
        ).fetchone()
        if row is None:
            return False
        updates: list[str] = []
        params: list[object] = []
        if threshold is not None:
            validated = (
                positive_percent(threshold)
                if row["rule_type"] == "move"
                else positive_price(threshold)
            )
            updates.append("threshold=?")
            params.append(str(validated))
        if clear_note:
            updates.append("note=NULL")
        elif note is not None:
            updates.append("note=?")
            params.append(sanitize_note(note))
        next_repeat = bool(row["repeat"]) if repeat is None else repeat
        next_cooldown = (
            int(row["cooldown_seconds"]) if cooldown_seconds is None else cooldown_seconds
        )
        if repeat is not None or cooldown_seconds is not None:
            if next_repeat:
                if next_cooldown == 0:
                    next_cooldown = 3600
                elif next_cooldown < 60:
                    raise ValueError("Recurring alert cooldown must be at least 60 seconds.")
            elif next_cooldown < 0:
                raise ValueError("Cooldown cannot be negative.")
            updates.append("repeat=?")
            params.append(int(next_repeat))
            updates.append("cooldown_seconds=?")
            params.append(next_cooldown if next_repeat else 0)
        if not updates:
            return False
        params.append(alert_id)
        set_clause = ", ".join(updates)
        with self.db:
            cursor = self.db.execute(
                f"UPDATE alerts SET {set_clause} WHERE id=? AND state IN ('active', 'paused')",
                params,
            )
        return cursor.rowcount == 1

    def alerts(
        self,
        limit: int = 20,
        offset: int = 0,
        *,
        state: str | None = None,
        asset: Asset | None = None,
    ) -> list[sqlite3.Row]:
        clauses = ["a.state != 'removed'"]
        params: list[object] = []
        if state and state != "all":
            clauses.append("a.state = ?")
            params.append(state)
        if asset is not None:
            clauses.append("a.asset = ?")
            params.append(asset.value)
        params.extend([limit, offset])
        where = " AND ".join(clauses)
        return self.db.execute(
            f"""SELECT a.*, d.status AS delivery_status FROM alerts a
                LEFT JOIN deliveries d ON d.id = (
                    SELECT MAX(id) FROM deliveries WHERE alert_id = a.id
                )
                WHERE {where} ORDER BY a.id DESC LIMIT ? OFFSET ?""",
            params,
        ).fetchall()

    def alert_count(self, *, state: str | None = None, asset: Asset | None = None) -> int:
        clauses = ["state != 'removed'"]
        params: list[object] = []
        if state and state != "all":
            clauses.append("state = ?")
            params.append(state)
        if asset is not None:
            clauses.append("asset = ?")
            params.append(asset.value)
        return int(
            self.db.execute(
                f"SELECT COUNT(*) FROM alerts WHERE {' AND '.join(clauses)}", params
            ).fetchone()[0]
        )

    def change_state(self, alert_id: int, action: str) -> bool:
        source, target = {"pause": ("active", "paused"), "resume": ("paused", "active")}[action]
        with self.db:
            cursor = self.db.execute(
                "UPDATE alerts SET state=? WHERE id=? AND state=?", (target, alert_id, source)
            )
        return cursor.rowcount == 1

    def remove(self, alert_id: int) -> bool:
        with self.db:
            cursor = self.db.execute(
                "UPDATE alerts SET state='removed' WHERE id=? AND state != 'removed'", (alert_id,)
            )
            self.db.execute(
                "UPDATE deliveries SET status='cancelled' WHERE alert_id=? AND status='pending'",
                (alert_id,),
            )
        return cursor.rowcount == 1

    def clear_triggered(self) -> int:
        """Remove already-triggered alerts whose deliveries are no longer pending."""
        with self.db:
            cursor = self.db.execute(
                """UPDATE alerts SET state='removed'
                   WHERE state='triggered'
                     AND NOT EXISTS (
                         SELECT 1 FROM deliveries d
                         WHERE d.alert_id = alerts.id AND d.status = 'pending'
                     )"""
            )
        return int(cursor.rowcount)

    def health(self, asset: Asset, now: datetime, error: str | None) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO health(asset, checked_at, error) VALUES (?, ?, ?)",
                (asset.value, _timestamp(now), error),
            )

    def record_and_evaluate(
        self, quote: Quote, now: datetime, max_age: int, *, poll_seconds: int = 300
    ) -> None:
        now = _utc(now)
        try:
            quote = Quote(quote.asset, positive_price(quote.price), _utc(quote.updated_at))
        except (ValueError, TypeError, AttributeError) as exc:
            self.health(quote.asset, now, f"Invalid quote; alerts skipped: {exc}")
            return
        if not quote.is_fresh(now, max_age):
            self.health(quote.asset, now, "Stale or future-dated quote; alerts skipped.")
            return
        previous = self.db.execute(
            "SELECT updated_at FROM quotes WHERE asset=?", (quote.asset.value,)
        ).fetchone()
        if previous and quote.updated_at < datetime.fromisoformat(previous["updated_at"]):
            self.health(quote.asset, now, "Quote timestamp moved backwards; alerts skipped.")
            return
        tolerance = max(max_age, 2 * poll_seconds)
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO quotes VALUES (?, ?, ?, ?)",
                (
                    quote.asset.value,
                    str(quote.price),
                    _timestamp(quote.updated_at),
                    _timestamp(now),
                ),
            )
            self.db.execute(
                """INSERT OR IGNORE INTO quote_history
                   (asset, price, updated_at, collected_at, source) VALUES (?, ?, ?, ?, ?)""",
                (
                    quote.asset.value,
                    str(quote.price),
                    _timestamp(quote.updated_at),
                    _timestamp(now),
                    "gold-api.com",
                ),
            )
            rules = self.db.execute(
                "SELECT * FROM alerts WHERE asset=? AND state='active'", (quote.asset.value,)
            ).fetchall()
            for rule in rules:
                if rule["repeat"]:
                    pending = self.db.execute(
                        "SELECT 1 FROM deliveries WHERE alert_id=? AND status='pending'",
                        (rule["id"],),
                    ).fetchone()
                    if pending is not None:
                        continue
                    if rule["last_triggered_at"]:
                        elapsed = (
                            now - datetime.fromisoformat(rule["last_triggered_at"])
                        ).total_seconds()
                        if elapsed < int(rule["cooldown_seconds"]):
                            continue

                baseline_price: str | None = None
                baseline_time: str | None = None
                change_percent: str | None = None
                triggered = False

                if rule["rule_type"] == "move":
                    window_seconds = int(rule["window_seconds"])
                    cutoff = quote.updated_at - timedelta(seconds=window_seconds)
                    baseline = self.observation_before(quote.asset, cutoff, tolerance)
                    if baseline is not None:
                        pct = (quote.price - baseline.price) / baseline.price * Decimal(100)
                        if matches_move(
                            MoveDirection(rule["direction"]), Decimal(rule["threshold"]), pct
                        ):
                            triggered = True
                            baseline_price = str(baseline.price)
                            baseline_time = _timestamp(baseline.updated_at)
                            change_percent = str(pct)
                else:
                    triggered = matches(
                        Direction(rule["direction"]), Decimal(rule["threshold"]), quote.price
                    )

                if triggered:
                    self.db.execute(
                        """INSERT INTO deliveries
                           (alert_id, price, quote_time, created_at,
                            baseline_price, baseline_time, change_percent)
                           VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (
                            rule["id"],
                            str(quote.price),
                            _timestamp(quote.updated_at),
                            _timestamp(now),
                            baseline_price,
                            baseline_time,
                            change_percent,
                        ),
                    )
                    if rule["repeat"]:
                        self.db.execute(
                            "UPDATE alerts SET last_triggered_at=? WHERE id=?",
                            (_timestamp(now), rule["id"]),
                        )
                    else:
                        self.db.execute(
                            "UPDATE alerts SET state='triggered', last_triggered_at=? WHERE id=?",
                            (_timestamp(now), rule["id"]),
                        )
            self.db.execute(
                "INSERT OR REPLACE INTO health(asset, checked_at, error) VALUES (?, ?, NULL)",
                (quote.asset.value, _timestamp(now)),
            )

    def queue_briefing(
        self, local_date: str, scheduled_at: datetime, payload: str, now: datetime
    ) -> bool:
        with self.db:
            cursor = self.db.execute(
                """INSERT OR IGNORE INTO briefings
                   (local_date, scheduled_at, created_at, payload) VALUES (?, ?, ?, ?)""",
                (local_date, _timestamp(scheduled_at), _timestamp(now), payload),
            )
        return cursor.rowcount == 1

    def briefing_started_at(self, now: datetime) -> datetime:
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO briefing_schedule(id, started_at) VALUES (1, ?)",
                (_timestamp(now),),
            )
            row = self.db.execute("SELECT started_at FROM briefing_schedule WHERE id=1").fetchone()
        return datetime.fromisoformat(row["started_at"])

    def briefing_exists(self, local_date: str) -> bool:
        return (
            self.db.execute("SELECT 1 FROM briefings WHERE local_date=?", (local_date,)).fetchone()
            is not None
        )

    def latest_sent_briefing(self) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT local_date, sent_at FROM briefings WHERE status='sent' "
            "ORDER BY local_date DESC LIMIT 1"
        ).fetchone()

    def pending_briefings(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM briefings WHERE status='pending' ORDER BY scheduled_at, local_date"
        ).fetchall()

    def briefing_delivered(self, local_date: str, message_id: int, now: datetime) -> None:
        with self.db:
            row = self.db.execute(
                "SELECT payload FROM briefings WHERE local_date=? AND status='pending'",
                (local_date,),
            ).fetchone()
            if row is None:
                return
            compacted = compact_briefing_payload(row["payload"])
            self.db.execute(
                """UPDATE briefings SET status='sent', sent_at=?, message_id=?, payload=?,
                   attempts=attempts+1, last_error=NULL WHERE local_date=? AND status='pending'""",
                (_timestamp(now), str(message_id), compacted, local_date),
            )

    def briefing_failed(self, local_date: str, error: str) -> None:
        with self.db:
            self.db.execute(
                """UPDATE briefings SET attempts=attempts+1, last_error=?
                   WHERE local_date=? AND status='pending'""",
                (error, local_date),
            )

    def compact_sent_briefings(self) -> tuple[int, int]:
        """Strip redundant 7-day point arrays from already-sent briefings."""
        rows = self.db.execute(
            "SELECT local_date, payload FROM briefings WHERE status='sent'"
        ).fetchall()
        compacted_rows = 0
        bytes_saved = 0
        with self.db:
            for row in rows:
                original = row["payload"]
                shrunk = compact_briefing_payload(original)
                if len(shrunk) < len(original):
                    self.db.execute(
                        "UPDATE briefings SET payload=? WHERE local_date=? AND status='sent'",
                        (shrunk, row["local_date"]),
                    )
                    compacted_rows += 1
                    bytes_saved += len(original) - len(shrunk)
        return compacted_rows, bytes_saved

    def vacuum(self) -> None:
        if self.db.in_transaction:
            raise ValueError("Cannot VACUUM during an uncommitted transaction.")
        self.db.execute("VACUUM")

    def database_size_bytes(self) -> int:
        row = self.db.execute(
            "SELECT page_count * page_size FROM pragma_page_count(), pragma_page_size()"
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    def backup(self, output: Path) -> Path:
        """Publish a verified, self-contained snapshot without replacing an existing file."""
        output = output.absolute()
        if os.path.lexists(output):
            raise FileExistsError(f"Backup destination already exists: {output}")
        if self.db.in_transaction:
            raise ValueError("Cannot back up during an uncommitted transaction.")
        output.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(prefix=f".{output.name}.", dir=output.parent)
        os.close(descriptor)
        temporary = Path(name)
        try:
            target = sqlite3.connect(temporary)
            try:
                self.db.backup(target)
                target.execute("PRAGMA journal_mode=DELETE")
                results = target.execute("PRAGMA integrity_check").fetchall()
                if results != [("ok",)]:
                    raise ValueError("Backup integrity check failed.")
            finally:
                target.close()
            # The hard link publishes atomically and fails even if a destination was
            # created while the snapshot was being written. Both paths share a filesystem.
            os.link(temporary, output)
            return output
        finally:
            temporary.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm", "-journal"):
                Path(str(temporary) + suffix).unlink(missing_ok=True)

    def pending(self) -> list[sqlite3.Row]:
        return self.db.execute(
            """SELECT d.*, a.asset, a.direction, a.threshold, a.rule_type,
                      a.window_seconds, a.repeat, a.cooldown_seconds, a.note
               FROM deliveries d
               JOIN alerts a ON a.id=d.alert_id
               WHERE d.status='pending' ORDER BY d.id"""
        ).fetchall()

    def delivered(self, delivery_id: int, message_id: int) -> None:
        with self.db:
            self.db.execute(
                """UPDATE deliveries SET status='sent', sent_at=?, message_id=?,
                   attempts=attempts+1, last_error=NULL WHERE id=?""",
                (_timestamp(utcnow()), str(message_id), delivery_id),
            )

    def failed(self, delivery_id: int, error: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE deliveries SET attempts=attempts+1, last_error=? WHERE id=?",
                (error, delivery_id),
            )

    def status_text(self, *, format_time: TimestampFormatter = local_timestamp) -> str:
        lines = []
        total_observations = 0
        for asset in Asset:
            health = self.db.execute(
                "SELECT * FROM health WHERE asset=?", (asset.value,)
            ).fetchone()
            quote = self.db.execute("SELECT * FROM quotes WHERE asset=?", (asset.value,)).fetchone()
            if health:
                lines.append(f"{asset.value}: checked {format_time(health['checked_at'])}")
                if health["error"]:
                    lines.append(f"  Problem: {health['error']}")
            else:
                lines.append(f"{asset.value}: not checked yet")
            if quote:
                lines.append(
                    f"  Last valid quote: {format_money(quote['price'])} at "
                    f"{format_time(quote['updated_at'])}"
                )
            first, last, count = self.history_bounds(asset)
            total_observations += count
            if count:
                lines.append(
                    f"  History: {count:,} observations, "
                    f"{format_time(first.isoformat())} to {format_time(last.isoformat())}"
                )
            else:
                lines.append("  History: no observations yet")
        counts = self.db.execute(
            "SELECT state, COUNT(*) n FROM alerts WHERE state != 'removed' GROUP BY state"
        ).fetchall()
        lines.append("Rules: " + (", ".join(f"{r['state']}={r['n']}" for r in counts) or "none"))
        pending = self.pending()
        lines.append(f"Pending deliveries: {len(pending)}")
        for delivery in pending[:3]:
            if delivery["last_error"]:
                lines.append(f"  Alert #{delivery['alert_id']}: {delivery['last_error']}")
        briefings = self.pending_briefings()
        last_sent = self.latest_sent_briefing()
        last_note = f" (last sent: {last_sent['local_date']})" if last_sent else ""
        lines.append(f"Pending briefings: {len(briefings)}{last_note}")
        for briefing in briefings[:3]:
            if briefing["last_error"]:
                lines.append(f"  Briefing {briefing['local_date']}: {briefing['last_error']}")
        size_text = format_bytes(self.database_size_bytes())
        lines.append(f"Database: {size_text} · {total_observations:,} observations")
        return "\n".join(lines)
