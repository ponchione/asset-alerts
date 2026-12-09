"""Local diagnostics, maintenance utilities, and the bot entry point."""

import argparse
import asyncio
import fcntl
import logging
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path

from asset_alerts.backups import backup_filename, list_auto_backups, run_rotating_backup
from asset_alerts.config import Settings
from asset_alerts.formatting import format_bytes, format_duration, format_money
from asset_alerts.models import Asset, ChartPeriod, ChartTarget, MoveWindow, utcnow
from asset_alerts.monitor import price_text
from asset_alerts.storage import Store

USER_AGENT = "asset-alerts/0.2 (+https://github.com/local/asset-alerts)"


@contextmanager
def instance_lock(database_path: Path):
    """Keep two desktop services from sending the same queued alert."""
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with database_path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("A bot is already running against this database.") from exc
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


async def fetch_prices(settings: Settings) -> int:
    import aiohttp

    from asset_alerts.provider import GoldAPI

    failed = False
    headers = {"User-Agent": USER_AGENT}
    async with aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=20), headers=headers
    ) as session:
        provider = GoldAPI(session)
        quotes = {}
        for asset in Asset:
            try:
                quote = await provider.fetch(asset)
                now = utcnow()
                print(price_text(asset, quote, settings.max_quote_age_seconds, now))
                if quote.is_fresh(now, settings.max_quote_age_seconds):
                    quotes[asset] = quote
                else:
                    failed = True
            except Exception as exc:
                print(f"{asset.value}: fetch failed ({type(exc).__name__})")
                failed = True
        ratios = []
        if Asset.GOLD in quotes and Asset.SILVER in quotes:
            gs = quotes[Asset.GOLD].price / quotes[Asset.SILVER].price
            ratios.append(f"Gold/Silver: {gs:.2f}x")
        if Asset.BITCOIN in quotes and Asset.GOLD in quotes:
            bg = quotes[Asset.BITCOIN].price / quotes[Asset.GOLD].price
            ratios.append(f"BTC/Gold: {bg:.2f} oz")
        if ratios:
            print("Ratios: " + " · ".join(ratios))
    return int(failed)


def _format_alert_row(row) -> str:
    rule_type = row["rule_type"] if "rule_type" in row.keys() else "price"
    if rule_type == "move":
        window = MoveWindow.from_seconds(int(row["window_seconds"])).value
        spec = f"{row['direction']} >= {Decimal(row['threshold']):.2f}% / {window}"
    else:
        spec = f"{row['direction']} {format_money(row['threshold'])}"
    cadence = (
        f"recurring ({format_duration(int(row['cooldown_seconds']))})"
        if row["repeat"]
        else "one-time"
    )
    delivery = f" / {row['delivery_status']}" if row["delivery_status"] else ""
    note = f" — {row['note']}" if row["note"] else ""
    return f"#{row['id']} {row['asset']} {spec} [{cadence}] — {row['state']}{delivery}{note}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Personal Discord price alerts")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="Run the Discord bot and price monitor")
    commands.add_parser("prices", help="Fetch prices without Discord or creating alerts")
    commands.add_parser("status", help="Read saved check and delivery status")
    commands.add_parser("doctor", help="Validate local configuration without connecting")

    backup = commands.add_parser("backup", help="Write a verified, standalone SQLite backup")
    backup.add_argument(
        "--output",
        type=Path,
        help="New destination file path (defaults to a timestamped file in BACKUP_DIR)",
    )
    backup.add_argument(
        "--rotate",
        action="store_true",
        help="Write a managed auto-backup into BACKUP_DIR and prune older ones beyond BACKUP_KEEP",
    )

    briefing = commands.add_parser("briefing", help="Preview a briefing locally without sending")
    briefing.add_argument("--chart", type=Path, help="Also save the chart as a new PNG file")

    chart = commands.add_parser("chart", help="Render a standalone chart from local history")
    chart.add_argument(
        "--asset",
        dest="target",
        choices=[t.value for t in ChartTarget],
        required=True,
        help="Asset or view to chart",
    )
    chart.add_argument(
        "--period",
        choices=[p.value for p in ChartPeriod],
        default=ChartPeriod.D7.value,
        help="History window (default: 7d)",
    )
    chart.add_argument("--output", type=Path, help="Save the chart PNG to a new file path")

    alerts_cmd = commands.add_parser("alerts", help="List saved alert rules locally")
    alerts_cmd.add_argument(
        "--state",
        choices=("all", "active", "paused", "triggered"),
        default="all",
        help="Filter by alert state (default: all)",
    )

    compact = commands.add_parser(
        "compact", help="Compact already-sent briefing snapshots and VACUUM the database"
    )
    compact.add_argument(
        "--no-vacuum",
        action="store_true",
        help="Only strip redundant history from sent briefings without running VACUUM",
    )

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        if args.env_file.is_file():
            from dotenv import load_dotenv

            load_dotenv(args.env_file, override=False)
        settings = Settings.from_env()
        if args.command == "doctor":
            missing = settings.missing_discord_settings()
            db_path = settings.database_path.resolve()
            db_info = (
                f"{db_path} ({format_bytes(db_path.stat().st_size)})"
                if db_path.is_file()
                else f"{db_path} (not created yet)"
            )
            print(f"Database: {db_info}")
            print(
                f"Polling: {settings.poll_seconds}s; "
                f"max quote age: {settings.max_quote_age_seconds}s"
            )
            print(
                "Missing: " + ", ".join(missing)
                if missing
                else "Discord configuration is complete."
            )
            print("Local check only; credentials and channel access have not been verified.")
            print(
                f"Daily briefing: {settings.briefing_time} {settings.briefing_timezone}"
                if settings.briefing_enabled
                else "Daily briefing: disabled"
            )
            managed = list_auto_backups(settings.backup_dir)
            print(
                f"Automatic backups: enabled ({settings.backup_dir.resolve()}, "
                f"keep {settings.backup_keep}, {len(managed)} stored)"
                if settings.backup_enabled
                else f"Automatic backups: disabled (dir: {settings.backup_dir.resolve()})"
            )
            return int(bool(missing))
        if args.command == "prices":
            return asyncio.run(fetch_prices(settings))
        if args.command == "run":
            settings.require_discord()
            from asset_alerts.bot import PriceBot

            with instance_lock(settings.database_path):
                store = Store(settings.database_path)
                try:
                    PriceBot(settings, store).run(settings.token, log_handler=None)
                finally:
                    store.close()
            return 0
        if not settings.database_path.is_file():
            if args.command == "backup":
                raise ValueError("Database does not exist; no backup was created.")
            print("No saved state yet. Start the bot with: asset-alerts run")
            return 0
        store = Store(settings.database_path)
        try:
            if args.command == "backup":
                if args.rotate:
                    if args.output is not None:
                        raise ValueError("Use either --output or --rotate, not both.")
                    created, pruned = run_rotating_backup(
                        store, settings.backup_dir, settings.backup_keep
                    )
                    print(f"Backup verified: {created}")
                    if pruned:
                        print(f"Pruned {len(pruned)} older auto-backup(s).")
                else:
                    target = args.output or (
                        settings.backup_dir / backup_filename(utcnow(), prefix="alerts-")
                    )
                    print(f"Backup verified: {store.backup(target)}")
            elif args.command == "briefing":
                from asset_alerts.briefing import briefing_text, build_briefing

                payload = build_briefing(
                    store,
                    utcnow(),
                    settings.max_quote_age_seconds,
                    settings.briefing_timezone,
                    settings.poll_seconds,
                )
                print(briefing_text(payload))
                if args.chart:
                    from asset_alerts.charts import render_briefing_chart

                    png = render_briefing_chart(payload)
                    args.chart.parent.mkdir(parents=True, exist_ok=True)
                    with args.chart.open("xb") as output:
                        output.write(png)
                    print(f"Chart saved: {args.chart.resolve()}")
            elif args.command == "chart":
                from asset_alerts.briefing import build_chart_data, chart_caption

                data = build_chart_data(
                    store,
                    ChartTarget(args.target),
                    ChartPeriod(args.period),
                    utcnow(),
                    settings.max_quote_age_seconds,
                    settings.briefing_timezone,
                    settings.poll_seconds,
                )
                print(chart_caption(data))
                if args.output:
                    from asset_alerts.charts import render_chart

                    png = render_chart(data)
                    args.output.parent.mkdir(parents=True, exist_ok=True)
                    with args.output.open("xb") as output:
                        output.write(png)
                    print(f"Chart saved: {args.output.resolve()}")
            elif args.command == "alerts":
                rows = store.alerts(limit=100, offset=0, state=args.state)
                if not rows:
                    print("No matching alerts.")
                else:
                    for row in rows:
                        print(_format_alert_row(row))
            elif args.command == "compact":
                before = store.database_size_bytes()
                compacted_rows, saved = store.compact_sent_briefings()
                if not args.no_vacuum:
                    store.vacuum()
                after = store.database_size_bytes()
                print(
                    f"Compacted {compacted_rows} sent briefing(s) "
                    f"({format_bytes(saved)} payload trimmed)."
                )
                print(f"Database size: {format_bytes(before)} -> {format_bytes(after)}")
            else:
                print(store.status_text())
        finally:
            store.close()
        return 0
    except ValueError as exc:
        print(f"Configuration error: {exc}")
        return 2
    except ImportError:
        print("Dependencies are missing. Run uv sync from the project directory.")
        return 2
    except FileExistsError:
        print("Output file already exists. Choose a new output path.")
        return 2
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        # Never print exception bodies that might contain the bot token.
        print(f"Operation failed ({type(exc).__name__}). Check configuration and connectivity.")
        return 1
