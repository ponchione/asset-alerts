"""Owner-only, guild-scoped Discord slash commands and background schedulers."""

import asyncio
import io
import logging
from contextlib import suppress
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from asset_alerts.backups import DailyBackup, list_auto_backups
from asset_alerts.briefing import (
    briefing_text,
    build_briefing,
    build_chart_data,
    build_market_snapshot,
    chart_caption,
)
from asset_alerts.charts import render_alert_chart, render_briefing_chart, render_chart
from asset_alerts.cli import USER_AGENT
from asset_alerts.config import Settings
from asset_alerts.daily import DailyBriefing, next_scheduled_after
from asset_alerts.formatting import (
    discord_timestamp,
    format_duration,
    format_money,
    format_percent,
    truncate_discord,
)
from asset_alerts.models import (
    Asset,
    ChartPeriod,
    ChartTarget,
    Direction,
    MoveDirection,
    MoveWindow,
    Quote,
    matches,
    parse_user_percent,
    parse_user_price,
    utcnow,
)
from asset_alerts.monitor import Monitor, alert_message
from asset_alerts.provider import GoldAPI
from asset_alerts.storage import Store

log = logging.getLogger(__name__)


def _is_authorized(settings: Settings, interaction: discord.Interaction) -> bool:
    return (
        interaction.user.id == settings.owner_id
        and interaction.guild_id == settings.guild_id
        and interaction.channel_id == settings.channel_id
    )


class OwnerTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed = _is_authorized(self.client.settings, interaction)
        if not allowed:
            await interaction.response.send_message(
                "These commands are limited to the configured owner and alert channel.",
                ephemeral=True,
            )
        return allowed

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        original = getattr(error, "original", error)
        log.error("Command failed (%s)", type(original).__name__)
        message = "Command failed. Check the local service logs and /status."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


class PriceBot(discord.Client):
    def __init__(self, settings: Settings, store: Store):
        super().__init__(
            intents=discord.Intents(guilds=True),
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=[discord.Object(id=settings.owner_id)]
            ),
        )
        self.settings = settings
        self.store = store
        self.tree = OwnerTree(self)
        self.operation_lock = asyncio.Lock()
        self.session = None
        self.channel = None
        self.monitor = None
        self.daily_briefing = None
        self.daily_backup = DailyBackup(self.store, self.settings)
        register_commands(self)

    def _can_attach_files(self) -> bool:
        channel = self.get_channel(self.settings.channel_id) or self.channel
        member = channel.guild.me if channel else None
        return bool(member and channel.permissions_for(member).attach_files)

    async def setup_hook(self) -> None:
        self.channel = await self.fetch_channel(self.settings.channel_id)
        if (
            not isinstance(self.channel, discord.TextChannel)
            or self.channel.guild.id != self.settings.guild_id
        ):
            raise ValueError("DISCORD_CHANNEL_ID must identify a text channel in DISCORD_GUILD_ID.")
        self.session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=20),
            headers={"User-Agent": USER_AGENT},
        )
        self.monitor = Monitor(
            self.store,
            GoldAPI(self.session),
            self.send_alert,
            self.settings.max_quote_age_seconds,
            poll_seconds=self.settings.poll_seconds,
        )

        async def refresh_and_deliver() -> None:
            await self.monitor.check_prices()
            await self.monitor.deliver()

        self.daily_briefing = DailyBriefing(
            self.store, self.settings, refresh_and_deliver, self.send_briefing
        )
        await self.tree.sync(guild=discord.Object(id=self.settings.guild_id))
        self.poll.change_interval(seconds=self.settings.poll_seconds)
        self.poll.start()
        if self.settings.briefing_enabled:
            self.store.briefing_started_at(utcnow())
            self.briefings.start()
        if self.settings.backup_enabled:
            self.backups.start()
        log.info("Commands registered; waiting for Discord connection.")

    async def _build_alert_chart(self, delivery) -> discord.File | None:
        if not self._can_attach_files():
            return None
        try:
            asset = Asset(delivery["asset"])
            quote_time = datetime.fromisoformat(delivery["quote_time"])
            price = Decimal(delivery["price"])
            rule_type = delivery["rule_type"] if "rule_type" in delivery.keys() else "price"
            gap_seconds = max(self.settings.max_quote_age_seconds, 2 * self.settings.poll_seconds)
            if rule_type == "move":
                win_sec = int(delivery["window_seconds"] or 86400)
                lookback = timedelta(seconds=max(win_sec, 86400))
                points = self.store.history(asset, quote_time - lookback, quote_time)
                if len(points) < 2:
                    return None
                baseline = None
                if delivery["baseline_price"] and delivery["baseline_time"]:
                    baseline = Quote(
                        asset,
                        Decimal(delivery["baseline_price"]),
                        datetime.fromisoformat(delivery["baseline_time"]),
                    )
                pct = (
                    format_percent(delivery["change_percent"]) if delivery["change_percent"] else ""
                )
                win_label = MoveWindow.from_seconds(win_sec).value
                png = await asyncio.to_thread(
                    render_alert_chart,
                    asset,
                    price,
                    None,
                    delivery["direction"],
                    points,
                    timezone_name=self.settings.briefing_timezone,
                    gap_seconds=gap_seconds,
                    title_detail=f"{pct} in {win_label}",
                    baseline=baseline,
                )
            else:
                points = self.store.history(asset, quote_time - timedelta(hours=24), quote_time)
                if len(points) < 2:
                    points = self.store.history(asset, quote_time - timedelta(days=7), quote_time)
                if len(points) < 2:
                    return None
                threshold = Decimal(delivery["threshold"])
                png = await asyncio.to_thread(
                    render_alert_chart,
                    asset,
                    price,
                    threshold,
                    delivery["direction"],
                    points,
                    timezone_name=self.settings.briefing_timezone,
                    gap_seconds=gap_seconds,
                    title_detail=f"Target: {delivery['direction']} {format_money(threshold)}",
                )
            return discord.File(io.BytesIO(png), filename=f"alert-{delivery['alert_id']}.png")
        except Exception as exc:
            # Never block or fail an alert delivery because of chart rendering.
            log.warning(
                "Alert chart skipped for alert %s (%s)", delivery["alert_id"], type(exc).__name__
            )
            return None

    async def send_alert(self, delivery) -> int:
        text = alert_message(delivery, self.settings.owner_id)
        chart = await self._build_alert_chart(delivery)
        try:
            kwargs = {"file": chart} if chart else {}
            message = await self.channel.send(text, **kwargs)
            return message.id
        finally:
            if chart:
                chart.close()

    async def briefing_message(self, payload) -> tuple[str, discord.File | None]:
        text = briefing_text(payload)
        if not self._can_attach_files():
            return text + "\nChart unavailable: the bot needs Attach Files permission.", None
        png = await asyncio.to_thread(render_briefing_chart, payload)
        return text, discord.File(io.BytesIO(png), filename="market-briefing.png")

    async def send_briefing(self, payload) -> int:
        text, chart = await self.briefing_message(payload)
        try:
            kwargs = {"file": chart} if chart else {}
            message = await self.channel.send(
                text, allowed_mentions=discord.AllowedMentions.none(), **kwargs
            )
            return message.id
        finally:
            if chart:
                chart.close()

    @tasks.loop(seconds=30)
    async def briefings(self) -> None:
        try:
            async with self.operation_lock:
                await self.daily_briefing.prepare()
            await self.daily_briefing.deliver()
        except Exception as exc:
            log.error("Briefing cycle failed (%s); retrying next cycle.", type(exc).__name__)

    @briefings.before_loop
    async def before_briefings(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=300)
    async def poll(self) -> None:
        try:
            async with self.operation_lock:
                await self.monitor.check_prices()
                await self.monitor.deliver()
        except Exception as exc:
            log.error("Monitor cycle failed (%s); retrying next cycle.", type(exc).__name__)

    @poll.before_loop
    async def before_poll(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(hours=1)
    async def backups(self) -> None:
        try:
            async with self.operation_lock:
                self.daily_backup.run_if_due()
        except Exception as exc:
            log.error("Backup cycle failed (%s); retrying next cycle.", type(exc).__name__)

    @backups.before_loop
    async def before_backups(self) -> None:
        await self.wait_until_ready()

    async def close(self) -> None:
        for loop in (self.poll, self.briefings, self.backups):
            loop.cancel()
        for loop in (self.poll, self.briefings, self.backups):
            task = loop.get_task()
            if task:
                with suppress(asyncio.CancelledError):
                    await task
        if self.session:
            await self.session.close()
        await super().close()


def _format_alert_line(row, quotes: dict[Asset, Quote], now: datetime, max_age: int) -> str:
    asset = Asset(row["asset"])
    rule_type = row["rule_type"] if "rule_type" in row.keys() else "price"
    if rule_type == "move":
        win = MoveWindow.from_seconds(int(row["window_seconds"])).value
        spec = f"{row['direction']} ≥ {Decimal(row['threshold']):.2f}% / {win}"
    else:
        spec = f"{row['direction']} {format_money(row['threshold'])}"

    distance_note = ""
    if row["state"] == "active" and rule_type == "price":
        quote = quotes.get(asset)
        if quote is not None and quote.is_fresh(now, max_age):
            threshold = Decimal(row["threshold"])
            if matches(Direction(row["direction"]), threshold, quote.price):
                distance_note = " · met now"
            else:
                diff = abs(threshold - quote.price)
                pct = diff / quote.price * Decimal(100)
                arrow = "↑" if threshold > quote.price else "↓"
                distance_note = f" · {arrow} {format_money(diff)} ({pct:.1f}%)"

    cadence = f" · every {format_duration(int(row['cooldown_seconds']))}" if row["repeat"] else ""
    delivery = f" / {row['delivery_status']}" if row["delivery_status"] else ""
    note = f' · "{row["note"]}"' if row["note"] else ""
    return (
        f"#{row['id']} **{row['asset']}** {spec} — "
        f"{row['state']}{delivery}{cadence}{distance_note}{note}"
    )


def _alert_autocomplete_choices(
    bot: PriceBot, interaction: discord.Interaction, current: str, *, state: str | None = None
) -> list[app_commands.Choice[int]]:
    if not _is_authorized(bot.settings, interaction):
        return []
    rows = bot.store.alerts(limit=50, offset=0, state=state)
    needle = current.strip().lower()
    choices: list[app_commands.Choice[int]] = []
    for row in rows:
        rule_type = row["rule_type"] if "rule_type" in row.keys() else "price"
        if rule_type == "move":
            win = MoveWindow.from_seconds(int(row["window_seconds"])).value
            spec = f"{row['direction']} {Decimal(row['threshold']):.1f}%/{win}"
        else:
            spec = f"{row['direction']} {format_money(row['threshold'])}"
        note = f" ({row['note']})" if row["note"] else ""
        label = f"#{row['id']} · {row['asset']} {spec} [{row['state']}]{note}"[:95]
        if not needle or needle in label.lower() or needle == str(row["id"]):
            choices.append(app_commands.Choice(name=label, value=int(row["id"])))
        if len(choices) >= 25:
            break
    return choices


def register_commands(bot: PriceBot) -> None:
    guild = discord.Object(id=bot.settings.guild_id)

    @bot.tree.command(
        name="briefing", description="Preview your market briefing privately", guild=guild
    )
    async def briefing(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        async with bot.operation_lock:
            payload = build_briefing(
                bot.store,
                utcnow(),
                bot.settings.max_quote_age_seconds,
                bot.settings.briefing_timezone,
                bot.settings.poll_seconds,
            )
        text, chart = await bot.briefing_message(payload)
        try:
            kwargs = {"file": chart} if chart else {}
            await interaction.followup.send(
                text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs
            )
        finally:
            if chart:
                chart.close()

    @bot.tree.command(
        name="chart",
        description="Render a dark-theme price, comparison, or gold/silver ratio chart",
        guild=guild,
    )
    @app_commands.describe(
        asset="gold, silver, bitcoin, compare (% return), or gold-silver (ratio)",
        period="Time window from local history (default: 7d)",
        public="Post visibly in this channel instead of a private reply (default: False)",
    )
    async def chart(
        interaction: discord.Interaction,
        asset: ChartTarget,
        period: ChartPeriod = ChartPeriod.D7,
        public: bool = False,
    ):
        await interaction.response.defer(ephemeral=not public)
        async with bot.operation_lock:
            data = build_chart_data(
                bot.store,
                asset,
                period,
                utcnow(),
                bot.settings.max_quote_age_seconds,
                bot.settings.briefing_timezone,
                bot.settings.poll_seconds,
            )
        caption = chart_caption(data)
        has_points = (
            len(data["history"]) >= 2
            if data["kind"] == "asset"
            else data["has_chartable_data"]
            if data["kind"] == "compare"
            else data["point_count"] >= 2
        )
        file_obj: discord.File | None = None
        if has_points:
            if not bot._can_attach_files():
                caption += "\nChart unavailable: the bot needs Attach Files permission."
            else:
                png = await asyncio.to_thread(render_chart, data)
                file_obj = discord.File(
                    io.BytesIO(png), filename=f"{asset.value}-{period.value}.png"
                )
        try:
            kwargs = {"file": file_obj} if file_obj else {}
            await interaction.followup.send(
                truncate_discord(caption),
                ephemeral=not public,
                allowed_mentions=discord.AllowedMentions.none(),
                **kwargs,
            )
        finally:
            if file_obj:
                file_obj.close()

    @bot.tree.command(
        name="prices", description="Show latest prices, changes, and ratios", guild=guild
    )
    async def prices(interaction: discord.Interaction):
        snapshot = build_market_snapshot(
            bot.store,
            utcnow(),
            bot.settings.max_quote_age_seconds,
            bot.settings.poll_seconds,
        )
        blocks = []
        for entry in snapshot["assets"]:
            if entry["price"] is None:
                blocks.append(
                    f"**{entry['name']}**\nNo price available yet.\n-# Check /status for details."
                )
                continue
            lines = [
                f"**{entry['name']}**",
                f"**{format_money(entry['price'])}** USD / {entry['unit']}",
            ]
            meta_parts = []
            for label in ("24h", "7d"):
                chg = entry["changes"][label]
                if chg["percent"] is not None:
                    meta_parts.append(f"{label}: {format_percent(chg['percent'])}")
            if entry["low_24h"] and entry["high_24h"] and entry["low_24h"] != entry["high_24h"]:
                lo_24h = format_money(entry["low_24h"])
                hi_24h = format_money(entry["high_24h"])
                meta_parts.append(f"24h range: {lo_24h} – {hi_24h}")
            if meta_parts:
                lines.append(" · ".join(meta_parts))
            nearest = entry["nearest_alert"]
            if nearest:
                if nearest["move_direction"] == "met":
                    lines.append(
                        f"Alert #{nearest['id']} {nearest['direction']} "
                        f"{format_money(nearest['threshold'])} · met now"
                    )
                else:
                    pct = Decimal(nearest["distance_percent"])
                    lines.append(
                        f"Nearest alert: #{nearest['id']} {nearest['direction']} "
                        f"{format_money(nearest['threshold'])} "
                        f"({nearest['move_direction']} {format_money(nearest['distance_usd'])} / "
                        f"{pct:.2f}%)"
                    )
            lines.append(f"-# Updated {discord_timestamp(entry['quote_time'])}")
            if entry["status"] == "stale":
                lines.append("⚠️ **Stale quote — waiting for a fresh price.**")
            elif entry["status"] == "future":
                lines.append("⚠️ **Future-dated quote — alerts skipped.**")
            blocks.append("\n".join(lines))

        ratios = snapshot["ratios"]
        ratio_bits = []
        if "gold_silver" in ratios:
            ratio_bits.append(f"Gold / Silver: **{Decimal(ratios['gold_silver']['value']):.2f}x**")
        if "btc_gold" in ratios:
            ratio_bits.append(f"BTC / Gold: **{Decimal(ratios['btc_gold']['value']):.2f} oz**")
        if ratio_bits:
            blocks.append("**Ratios**\n" + " · ".join(ratio_bits))

        await interaction.response.send_message(
            truncate_discord("\n\n".join(blocks)), ephemeral=True
        )

    @bot.tree.command(
        name="status",
        description="Show price checks, schedule, backups, and delivery health",
        guild=guild,
    )
    async def status(interaction: discord.Interaction):
        now = utcnow()
        running = "running" if bot.poll.is_running() else "STOPPED"
        if bot.settings.briefing_enabled:
            next_due = next_scheduled_after(
                now, bot.settings.briefing_time, bot.settings.briefing_timezone
            )
            schedule = (
                f"Daily briefing: {bot.settings.briefing_time} {bot.settings.briefing_timezone} "
                f"({'running' if bot.briefings.is_running() else 'STOPPED'}) · "
                f"next {discord_timestamp(next_due)}\n"
            )
        else:
            schedule = "Daily briefing: disabled\n"

        if bot.settings.backup_enabled:
            managed = list_auto_backups(bot.settings.backup_dir)
            latest_note = f", last {discord_timestamp(managed[-1][1])}" if managed else ", none yet"
            backup_line = (
                f"Auto backups: enabled ({len(managed)}/{bot.settings.backup_keep} kept"
                f"{latest_note})\n"
            )
        else:
            backup_line = "Auto backups: disabled\n"

        text = (
            f"Monitor: {running}; checks every {bot.settings.poll_seconds}s\n"
            + schedule
            + backup_line
            + bot.store.status_text(format_time=discord_timestamp)
        )
        await interaction.response.send_message(truncate_discord(text), ephemeral=True)

    @bot.tree.command(
        name="test-alert", description="Send a test alert to this channel", guild=guild
    )
    async def test_alert(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        await bot.channel.send(
            f"<@{bot.settings.owner_id}> **Asset Alerts test** — Discord delivery is working."
        )
        await interaction.followup.send(
            "Test sent. Check your device notifications.", ephemeral=True
        )

    alerts = app_commands.Group(name="alert", description="Manage price and percentage-move alerts")

    @alerts.command(name="add", description="Alert when a price reaches your USD threshold")
    @app_commands.describe(
        price="USD price, e.g. 3000.50 or $3,000.50",
        repeat="Keep alert active after firing with a cooldown (default: False = one-time)",
        cooldown_hours="Hours between repeated notifications when repeat=True (default: 24)",
        note="Optional short label, e.g. 'buy dip'",
    )
    async def add(
        interaction: discord.Interaction,
        asset: Asset,
        direction: Direction,
        price: str,
        repeat: bool = False,
        cooldown_hours: app_commands.Range[int, 1, 720] = 24,
        note: str | None = None,
    ):
        try:
            threshold = parse_user_price(price)
            alert_id = bot.store.add(
                asset,
                direction,
                threshold,
                repeat=repeat,
                cooldown_seconds=cooldown_hours * 3600 if repeat else 0,
                note=note,
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        cadence = f"Recurring alert (cooldown: {cooldown_hours}h)." if repeat else "One-time alert."
        lines = [
            f"Created alert #{alert_id}: **{asset.value}** {direction.value} or equal to "
            f"**{format_money(threshold)}** USD / {asset.unit}."
        ]
        if note and note.strip():
            lines.append(f"Note: {' '.join(note.split())}")
        quote = bot.store.latest(asset)
        now = utcnow()
        if quote is not None and quote.is_fresh(now, bot.settings.max_quote_age_seconds):
            if matches(direction, threshold, quote.price):
                lines.append(
                    f"⚠️ Current {asset.value.title()} ({format_money(quote.price)}) already meets "
                    "this target — it will trigger on the next fresh quote."
                )
            else:
                diff = abs(threshold - quote.price)
                pct = diff / quote.price * Decimal(100)
                move = "up" if threshold > quote.price else "down"
                lines.append(
                    f"Current {asset.value.title()}: {format_money(quote.price)} "
                    f"(target is {move} {format_money(diff)} / {pct:.2f}% away)."
                )
        else:
            lines.append(
                f"{cadence} If the next fresh quote already meets the target, it fires then."
            )
            await interaction.response.send_message("\n".join(lines), ephemeral=True)
            return
        lines.append(cadence)
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @alerts.command(
        name="move",
        description="Alert when an asset moves by a percentage over 1h, 24h, or 7d",
    )
    @app_commands.describe(
        asset="Asset to watch",
        direction="up, down, or either (up or down)",
        percent="Percentage move threshold, e.g. 5 or 2.5%",
        window="Lookback window: 1h, 24h, or 7d",
        repeat="Keep firing after cooldown (default: True)",
        cooldown_hours="Minimum hours between repeated notifications (default: 24)",
        note="Optional short label",
    )
    async def move(
        interaction: discord.Interaction,
        asset: Asset,
        direction: MoveDirection,
        percent: str,
        window: MoveWindow = MoveWindow.H24,
        repeat: bool = True,
        cooldown_hours: app_commands.Range[int, 1, 720] = 24,
        note: str | None = None,
    ):
        try:
            pct = parse_user_percent(percent)
            alert_id = bot.store.add_move(
                asset,
                direction,
                pct,
                window,
                repeat=repeat,
                cooldown_seconds=cooldown_hours * 3600 if repeat else 0,
                note=note,
            )
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        dir_label = {"up": "up", "down": "down", "either": "up or down"}[direction.value]
        cadence = (
            f"Recurring alert (cooldown: {cooldown_hours}h)." if repeat else "One-time move alert."
        )
        lines = [
            f"Created move alert #{alert_id}: **{asset.value}** {dir_label} ≥ "
            f"**{pct:.2f}%** in **{window.value}**."
        ]
        if note and note.strip():
            lines.append(f"Note: {' '.join(note.split())}")
        lines.append(f"{cadence} Uses locally observed history; gaps are not filled.")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @alerts.command(name="list", description="List your alerts, newest first")
    @app_commands.describe(
        state="Filter by state (default: all)",
        asset="Optional asset filter",
        page="Page number (10 alerts per page)",
    )
    async def list_alerts(
        interaction: discord.Interaction,
        state: Literal["all", "active", "paused", "triggered"] = "all",
        asset: Asset | None = None,
        page: app_commands.Range[int, 1] = 1,
    ):
        total = bot.store.alert_count(state=state, asset=asset)
        rows = bot.store.alerts(limit=10, offset=(page - 1) * 10, state=state, asset=asset)
        now = utcnow()
        quotes = {a: q for a in Asset if (q := bot.store.latest(a)) is not None}
        lines = [
            _format_alert_line(row, quotes, now, bot.settings.max_quote_age_seconds) for row in rows
        ]
        total_pages = max(1, (total + 9) // 10)
        filters = []
        if state != "all":
            filters.append(state)
        if asset is not None:
            filters.append(asset.value)
        filter_suffix = f" ({', '.join(filters)})" if filters else ""
        header = f"Alerts · Page {page} of {total_pages}{filter_suffix} ({total} total)"
        body = "\n".join(lines) or "No alerts on this page."
        await interaction.response.send_message(
            truncate_discord(f"{header}\n{body}"), ephemeral=True
        )

    @alerts.command(name="edit", description="Update the target, note, or cooldown of an alert")
    @app_commands.describe(
        id="Alert ID to edit",
        price="New target (USD price for price alerts, or % for move alerts)",
        note="New note label",
        clear_note="Remove the existing note",
        repeat="Switch between one-time (False) and recurring (True)",
        cooldown_hours="New cooldown in hours (applies when recurring)",
    )
    async def edit(
        interaction: discord.Interaction,
        id: app_commands.Range[int, 1],
        price: str | None = None,
        note: str | None = None,
        clear_note: bool = False,
        repeat: bool | None = None,
        cooldown_hours: app_commands.Range[int, 1, 720] | None = None,
    ):
        await interaction.response.defer(ephemeral=True)
        async with bot.operation_lock:
            existing = bot.store.get_alert(id)
            if existing is None or existing["state"] not in ("active", "paused"):
                await interaction.followup.send(
                    "No editable alert found with that ID "
                    "(only active or paused alerts can be edited).",
                    ephemeral=True,
                )
                return
            try:
                threshold = None
                if price is not None:
                    threshold = (
                        parse_user_percent(price)
                        if existing["rule_type"] == "move"
                        else parse_user_price(price)
                    )
                changed = bot.store.edit(
                    id,
                    threshold=threshold,
                    note=note,
                    clear_note=clear_note,
                    repeat=repeat,
                    cooldown_seconds=cooldown_hours * 3600 if cooldown_hours is not None else None,
                )
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
            updated = bot.store.get_alert(id) if changed else None
        if not changed or updated is None:
            await interaction.followup.send(
                "No changes made. Provide at least one field to update.", ephemeral=True
            )
            return
        now = utcnow()
        quotes = {a: q for a in Asset if (q := bot.store.latest(a)) is not None}
        summary = _format_alert_line(updated, quotes, now, bot.settings.max_quote_age_seconds)
        await interaction.followup.send(f"Updated alert:\n{summary}", ephemeral=True)

    @edit.autocomplete("id")
    async def edit_autocomplete(interaction: discord.Interaction, current: str):
        active = _alert_autocomplete_choices(bot, interaction, current, state="active")
        paused = _alert_autocomplete_choices(bot, interaction, current, state="paused")
        return (active + paused)[:25]

    async def change(interaction: discord.Interaction, alert_id: int, action: str):
        await interaction.response.defer(ephemeral=True)
        async with bot.operation_lock:
            changed = (
                bot.store.remove(alert_id)
                if action == "remove"
                else bot.store.change_state(alert_id, action)
            )
        await interaction.followup.send(
            f"Alert #{alert_id}: {action} completed."
            if changed
            else "No change: check the alert ID and state with /alert list.",
            ephemeral=True,
        )

    @alerts.command(name="pause", description="Pause an active alert")
    async def pause(interaction: discord.Interaction, id: app_commands.Range[int, 1]):
        await change(interaction, id, "pause")

    @pause.autocomplete("id")
    async def pause_autocomplete(interaction: discord.Interaction, current: str):
        return _alert_autocomplete_choices(bot, interaction, current, state="active")

    @alerts.command(name="resume", description="Resume a paused alert")
    async def resume(interaction: discord.Interaction, id: app_commands.Range[int, 1]):
        await change(interaction, id, "resume")

    @resume.autocomplete("id")
    async def resume_autocomplete(interaction: discord.Interaction, current: str):
        return _alert_autocomplete_choices(bot, interaction, current, state="paused")

    @alerts.command(name="remove", description="Remove an alert and cancel any unsent notification")
    async def remove(interaction: discord.Interaction, id: app_commands.Range[int, 1]):
        await change(interaction, id, "remove")

    @remove.autocomplete("id")
    async def remove_autocomplete(interaction: discord.Interaction, current: str):
        return _alert_autocomplete_choices(bot, interaction, current)

    @alerts.command(
        name="clear",
        description="Remove already-triggered alerts (keeps active, paused, and unsent alerts)",
    )
    async def clear(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        async with bot.operation_lock:
            removed = bot.store.clear_triggered()
        await interaction.followup.send(
            f"Cleared {removed} triggered alert(s)."
            if removed
            else "No completed triggered alerts to clear.",
            ephemeral=True,
        )

    bot.tree.add_command(alerts, guild=guild)
