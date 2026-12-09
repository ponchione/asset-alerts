"""Offline Discord command checks; require installed project dependencies."""

import asyncio
import importlib.util
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from asset_alerts.config import Settings
from asset_alerts.models import (
    Asset,
    ChartPeriod,
    ChartTarget,
    Direction,
    MoveDirection,
    MoveWindow,
    Quote,
)
from asset_alerts.storage import Store


@unittest.skipUnless(importlib.util.find_spec("discord"), "discord.py is not installed")
class DiscordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from asset_alerts.bot import PriceBot

        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "alerts.sqlite3")
        self.bot = PriceBot(Settings(owner_id=1, guild_id=2, channel_id=3), self.store)

    async def asyncTearDown(self):
        await self.bot.close()
        self.store.close()
        self.temp.cleanup()

    def interaction(self, owner=1, guild=2, channel=3):
        return SimpleNamespace(
            user=SimpleNamespace(id=owner),
            guild_id=guild,
            channel_id=channel,
            response=AsyncMock(),
            followup=AsyncMock(),
        )

    async def test_only_configured_owner_guild_and_channel_allowed(self):
        self.assertTrue(await self.bot.tree.interaction_check(self.interaction()))
        for args in ({"owner": 99}, {"guild": 99}, {"channel": 99}, {"guild": None}):
            interaction = self.interaction(**args)
            self.assertFalse(await self.bot.tree.interaction_check(interaction))
            interaction.response.send_message.assert_awaited_once()

    async def test_commands_serialize_without_privileged_intents(self):
        import discord

        guild = discord.Object(id=2)
        commands = self.bot.tree.get_commands(guild=guild)
        self.assertEqual(
            {c.name for c in commands},
            {"prices", "status", "test-alert", "alert", "briefing", "chart"},
        )
        alert_group = self.bot.tree.get_command("alert", guild=guild)
        self.assertEqual(
            {sub.name for sub in alert_group.commands},
            {"add", "move", "list", "edit", "pause", "resume", "remove", "clear"},
        )
        self.assertEqual(self.bot.tree.get_commands(), [])
        for command in commands:
            self.assertEqual(command.to_dict(self.bot.tree)["name"], command.name)
        self.assertFalse(self.bot.intents.message_content)
        self.assertFalse(self.bot.intents.members)
        self.assertFalse(self.bot.intents.presences)

    async def test_briefing_preview_is_private_and_does_not_queue_daily_delivery(self):
        import discord

        self.bot.briefing_message = AsyncMock(return_value=("Preview", None))
        interaction = self.interaction()
        command = self.bot.tree.get_command("briefing", guild=discord.Object(id=2))
        await command.callback(interaction)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        self.assertTrue(interaction.followup.send.await_args.kwargs["ephemeral"])
        self.assertEqual(self.store.pending_briefings(), [])

    async def test_chart_command_is_private_by_default_and_handles_missing_permission(self):
        import discord

        now = datetime.now(UTC)
        self.store.record_and_evaluate(
            Quote(Asset.GOLD, Decimal("3600"), now - timedelta(hours=2)),
            now - timedelta(hours=2),
            900,
        )
        self.store.record_and_evaluate(Quote(Asset.GOLD, Decimal("3700"), now), now, 900)
        self.bot.channel = SimpleNamespace(
            guild=SimpleNamespace(me=object()),
            permissions_for=lambda member: SimpleNamespace(attach_files=False),
        )
        interaction = self.interaction()
        command = self.bot.tree.get_command("chart", guild=discord.Object(id=2))
        await command.callback(interaction, ChartTarget.GOLD, ChartPeriod.D7, False)
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        args = interaction.followup.send.await_args
        self.assertTrue(args.kwargs["ephemeral"])
        self.assertIn("Attach Files", args.args[0])
        self.assertNotIn("file", args.kwargs)

    async def test_autocomplete_enforces_owner_guild_and_channel(self):
        import discord

        a1 = self.store.add(Asset.GOLD, Direction.BELOW, Decimal("3500"), note="buy dip")
        a2 = self.store.add(Asset.SILVER, Direction.ABOVE, Decimal("55"), note="paused one")
        self.store.change_state(a2, "pause")
        alert_group = self.bot.tree.get_command("alert", guild=discord.Object(id=2))

        pause_ac = alert_group.get_command("pause")._params["id"].autocomplete
        resume_ac = alert_group.get_command("resume")._params["id"].autocomplete
        edit_ac = alert_group.get_command("edit")._params["id"].autocomplete
        remove_ac = alert_group.get_command("remove")._params["id"].autocomplete

        authorized = await pause_ac(self.interaction(), "gold")
        self.assertEqual([c.value for c in authorized], [a1])
        self.assertIn("buy dip", authorized[0].name)

        resumed = await resume_ac(self.interaction(), "")
        self.assertEqual([c.value for c in resumed], [a2])
        self.assertEqual(len(await edit_ac(self.interaction(), "")), 2)
        self.assertEqual(len(await remove_ac(self.interaction(), "")), 2)

        for handler in (pause_ac, resume_ac, edit_ac, remove_ac):
            for bad in ({"owner": 99}, {"guild": 99}, {"channel": 99}, {"guild": None}):
                with self.subTest(handler=handler.__name__, bad=bad):
                    self.assertEqual(await handler(self.interaction(**bad), ""), [])

    async def test_prices_and_status_include_ratios_schedule_and_backup_state(self):
        import discord

        now = datetime.now(UTC)
        self.store.record_and_evaluate(Quote(Asset.GOLD, Decimal("3800"), now), now, 900)
        self.store.record_and_evaluate(Quote(Asset.SILVER, Decimal("45"), now), now, 900)
        self.store.record_and_evaluate(Quote(Asset.BITCOIN, Decimal("48000"), now), now, 900)

        prices_i = self.interaction()
        await self.bot.tree.get_command("prices", guild=discord.Object(id=2)).callback(prices_i)
        prices_msg = prices_i.response.send_message.await_args.args[0]
        self.assertIn("Gold / Silver:", prices_msg)
        self.assertIn("BTC / Gold:", prices_msg)

        status_i = self.interaction()
        await self.bot.tree.get_command("status", guild=discord.Object(id=2)).callback(status_i)
        status_msg = status_i.response.send_message.await_args.args[0]
        self.assertIn("Auto backups:", status_msg)
        self.assertIn("Database:", status_msg)

    async def test_alert_add_move_edit_and_clear_commands(self):
        import discord

        now = datetime.now(UTC)
        self.store.record_and_evaluate(Quote(Asset.GOLD, Decimal("3800"), now), now, 900)
        alert_group = self.bot.tree.get_command("alert", guild=discord.Object(id=2))

        add_i = self.interaction()
        await alert_group.get_command("add").callback(
            add_i, Asset.GOLD, Direction.BELOW, "$3,600.00", False, 24, "dip"
        )
        add_msg = add_i.response.send_message.await_args.args[0]
        self.assertIn("$3,600.00", add_msg)
        self.assertIn("down $200.00", add_msg)

        move_i = self.interaction()
        await alert_group.get_command("move").callback(
            move_i, Asset.BITCOIN, MoveDirection.EITHER, "5%", MoveWindow.H24, True, 12, None
        )
        self.assertIn("5.00%", move_i.response.send_message.await_args.args[0])

        edit_i = self.interaction()
        await alert_group.get_command("edit").callback(
            edit_i, 1, "$3,550", "new note", False, True, 6
        )
        self.assertIn("$3,550.00", edit_i.followup.send.await_args.args[0])

    async def test_send_alert_still_delivers_if_chart_rendering_fails(self):
        now = datetime.now(UTC)
        self.store.record_and_evaluate(
            Quote(Asset.GOLD, Decimal("3600"), now - timedelta(hours=2)),
            now - timedelta(hours=2),
            900,
        )
        self.store.add(Asset.GOLD, Direction.BELOW, Decimal("3650"))
        self.store.record_and_evaluate(Quote(Asset.GOLD, Decimal("3620"), now), now, 900)
        delivery = self.store.pending()[0]

        self.bot.channel = SimpleNamespace(
            guild=SimpleNamespace(me=object()),
            permissions_for=lambda member: SimpleNamespace(attach_files=True),
            send=AsyncMock(return_value=SimpleNamespace(id=77)),
        )
        with patch("asset_alerts.bot.render_alert_chart", side_effect=RuntimeError("boom")):
            msg_id = await self.bot.send_alert(delivery)
        self.assertEqual(msg_id, 77)
        self.assertNotIn("file", self.bot.channel.send.await_args.kwargs)

    async def test_missing_attachment_permission_keeps_text_briefing_available(self):
        from asset_alerts.briefing import build_briefing
        from asset_alerts.models import utcnow

        self.bot.channel = SimpleNamespace(
            guild=SimpleNamespace(me=object()),
            permissions_for=lambda member: SimpleNamespace(attach_files=False),
            send=AsyncMock(return_value=SimpleNamespace(id=42)),
        )
        payload = build_briefing(self.store, utcnow(), 900, "America/New_York")
        self.assertEqual(await self.bot.send_briefing(payload), 42)
        args = self.bot.channel.send.await_args
        self.assertIn("Attach Files", args.args[0])
        self.assertNotIn("file", args.kwargs)
        self.assertFalse(args.kwargs["allowed_mentions"].everyone)

    async def test_slow_briefing_upload_does_not_lock_price_monitor_or_commands(self):
        sending, release = asyncio.Event(), asyncio.Event()

        async def deliver():
            sending.set()
            await release.wait()

        self.bot.daily_briefing = SimpleNamespace(prepare=AsyncMock(), deliver=deliver)
        task = asyncio.create_task(self.bot.briefings.coro(self.bot))
        try:
            await asyncio.wait_for(sending.wait(), timeout=1)
            await asyncio.wait_for(self.bot.operation_lock.acquire(), timeout=1)
            self.bot.operation_lock.release()
        finally:
            release.set()
            await task


if __name__ == "__main__":
    unittest.main()
