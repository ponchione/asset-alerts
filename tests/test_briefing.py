import importlib.util
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from asset_alerts.briefing import (
    briefing_text,
    build_briefing,
    build_chart_data,
    build_market_snapshot,
    chart_caption,
)
from asset_alerts.charts import (
    _segments,
    render_alert_chart,
    render_briefing_chart,
    render_chart,
)
from asset_alerts.models import Asset, ChartPeriod, ChartTarget, Direction, Quote
from asset_alerts.storage import Store

NOW = datetime(2026, 10, 3, 12, tzinfo=UTC)


class BriefingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "alerts.sqlite3")

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def record(self, price, when=NOW, asset=Asset.GOLD, collected_at=None):
        self.store.record_and_evaluate(
            Quote(asset, Decimal(price), when), collected_at or when, 900
        )

    def snapshot(self):
        return build_briefing(self.store, NOW, 900, "America/New_York")

    def test_decimal_changes_use_nearby_observation_at_or_before_each_cutoff(self):
        self.record("80", NOW - timedelta(days=7, minutes=10))
        self.record("100.0000000001", NOW - timedelta(days=1, minutes=5))
        self.record("500", NOW - timedelta(days=1) + timedelta(minutes=1))
        self.record("110.0000000001")
        gold = self.snapshot()["assets"][0]
        self.assertEqual(
            Decimal(gold["changes"]["24h"]["percent"]),
            Decimal("10") / Decimal("100.0000000001") * Decimal(100),
        )
        self.assertEqual(
            Decimal(gold["changes"]["7d"]["percent"]),
            (Decimal("110.0000000001") - Decimal(80)) / Decimal(80) * Decimal(100),
        )
        self.assertEqual(
            gold["changes"]["24h"]["baseline_at"],
            (NOW - timedelta(days=1, minutes=5)).isoformat(),
        )
        self.assertEqual(len(gold["history"]), 3)

    def test_old_or_after_cutoff_observations_do_not_stand_in_for_a_missing_baseline(self):
        self.record("80", NOW - timedelta(days=1, seconds=901))
        self.record("100", NOW - timedelta(days=1) + timedelta(seconds=1))
        self.record("110")
        gold = self.snapshot()["assets"][0]
        self.assertIsNone(gold["changes"]["24h"]["percent"])
        self.assertIsNone(gold["changes"]["7d"]["percent"])
        self.assertIn("insufficient history", briefing_text(self.snapshot()))

    def test_tolerance_includes_longer_poll_interval(self):
        self.record("100", NOW - timedelta(days=1, seconds=1200))
        self.record("110")
        payload = build_briefing(self.store, NOW, 900, "America/New_York", poll_seconds=600)
        self.assertEqual(Decimal(payload["assets"][0]["changes"]["24h"]["percent"]), 10)

    def test_new_history_and_missing_assets_are_explicit(self):
        self.record("3000")
        payload = self.snapshot()
        gold, silver, bitcoin = payload["assets"]
        self.assertEqual(gold["history_count"], 1)
        self.assertEqual(gold["history_start"], NOW.isoformat())
        self.assertIsNone(gold["changes"]["24h"]["percent"])
        for asset in (silver, bitcoin):
            self.assertEqual(asset["status"], "missing")
            self.assertEqual(asset["history"], [])
            self.assertIsNone(asset["price"])
        text = briefing_text(payload)
        self.assertIn("8:00 AM EDT", text)
        self.assertIn("No quote yet", text)
        self.assertIn("24h: insufficient history", text)

    def test_stale_latest_price_never_produces_current_changes_or_alert_distances(self):
        self.record("100", NOW - timedelta(days=7))
        self.record("100", NOW - timedelta(days=1))
        self.record("110", NOW - timedelta(seconds=901))
        self.store.add(Asset.GOLD, Direction.ABOVE, Decimal("120"))
        gold = self.snapshot()["assets"][0]
        self.assertEqual(gold["status"], "stale")
        self.assertTrue(all(change["percent"] is None for change in gold["changes"].values()))
        self.assertIsNone(gold["nearest_alert"])
        self.assertIn("STALE", briefing_text(self.snapshot()))
        self.assertIn("waiting for a fresh quote", briefing_text(self.snapshot()))

    def test_small_future_clock_tolerance_does_not_become_briefing_evidence(self):
        self.record("100", NOW - timedelta(days=1))
        self.record("110", NOW + timedelta(seconds=30), collected_at=NOW)
        gold = self.snapshot()["assets"][0]
        self.assertEqual(gold["status"], "future")
        self.assertIsNone(gold["changes"]["24h"]["percent"])
        self.assertEqual(len(gold["history"]), 1)
        self.assertIn("FUTURE-DATED", briefing_text(self.snapshot()))

    def test_nearest_active_alert_has_direction_dollars_and_percent(self):
        self.record("100")
        self.store.add(Asset.GOLD, Direction.ABOVE, Decimal("125"))
        nearest_id = self.store.add(Asset.GOLD, Direction.BELOW, Decimal("95"))
        paused = self.store.add(Asset.GOLD, Direction.BELOW, Decimal("99"))
        self.store.change_state(paused, "pause")
        removed = self.store.add(Asset.GOLD, Direction.ABOVE, Decimal("101"))
        self.store.remove(removed)
        nearest = self.snapshot()["assets"][0]["nearest_alert"]
        self.assertEqual(nearest["id"], nearest_id)
        self.assertEqual(nearest["direction"], "below")
        self.assertEqual(nearest["move_direction"], "down")
        self.assertEqual(Decimal(nearest["distance_usd"]), 5)
        self.assertEqual(Decimal(nearest["distance_percent"]), 5)
        self.assertIn("down $5.00 (5.00%) away", briefing_text(self.snapshot()))

    def test_already_matching_new_alert_requires_no_further_price_movement(self):
        self.record("100")
        self.store.add(Asset.GOLD, Direction.ABOVE, Decimal("90"))
        nearest = self.snapshot()["assets"][0]["nearest_alert"]
        self.assertEqual(nearest["move_direction"], "met")
        self.assertEqual(Decimal(nearest["distance_usd"]), 0)
        self.assertIn("condition currently met", briefing_text(self.snapshot()))

    def test_serialized_snapshot_is_stable_after_new_quotes_and_rule_changes(self):
        self.record("100")
        target = self.store.add(Asset.GOLD, Direction.ABOVE, Decimal("120"))
        payload = self.snapshot()
        serialized = json.dumps(payload)
        text = briefing_text(payload)
        self.record("130", NOW + timedelta(minutes=5))
        self.store.remove(target)
        self.assertEqual(json.dumps(payload), serialized)
        self.assertEqual(briefing_text(json.loads(serialized)), text)
        self.assertIn("$100.00/troy oz", text)

    def test_text_stays_within_limit_with_many_alerts_and_large_prices(self):
        for asset in Asset:
            self.record("999999999999.999", asset=asset)
            for index in range(40):
                self.store.add(asset, Direction.BELOW, Decimal(index + 1))
        text = briefing_text(self.snapshot())
        self.assertLessEqual(len(text), 1850)
        for label in ("Gold", "Silver", "Bitcoin"):
            self.assertIn(label, text)

    def test_naive_snapshot_timestamp_is_rejected(self):
        with self.assertRaises(ValueError):
            build_briefing(self.store, NOW.replace(tzinfo=None), 900, "America/New_York")

    def test_chart_gaps_split_at_actual_observation_gap(self):
        points = [
            {"time": (NOW + timedelta(seconds=offset)).isoformat(), "price": "100"}
            for offset in (0, 300, 1200, 2101, 2401)
        ]
        parts = _segments(points, 900)
        self.assertEqual([len(part) for part in parts], [3, 2])
        self.assertEqual(parts[0][-1], points[2])
        self.assertEqual(parts[1][0], points[3])

    @unittest.skipUnless(importlib.util.find_spec("matplotlib"), "matplotlib is optional offline")
    def test_png_handles_single_point_empty_flat_gapped_history_and_active_targets(self):
        self.record("3000", NOW - timedelta(hours=2))
        self.record("3000", NOW - timedelta(hours=2) + timedelta(minutes=5))
        self.record("3000")
        self.record("30", asset=Asset.SILVER)
        self.store.add(Asset.GOLD, Direction.ABOVE, Decimal("3200"))
        self.store.add(Asset.GOLD, Direction.ABOVE, Decimal("9000"))  # off-scale alert
        data = render_briefing_chart(self.snapshot())
        self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(data), 10000)

    def test_briefing_includes_30d_change_7d_range_and_asset_ratios(self):
        self.record("3000", NOW - timedelta(days=30, minutes=5), asset=Asset.GOLD)
        self.record("3500", NOW - timedelta(days=7, minutes=5), asset=Asset.GOLD)
        self.record("3600", NOW - timedelta(days=1, minutes=5), asset=Asset.GOLD)
        self.record("3780", NOW, asset=Asset.GOLD)
        self.record("40", NOW - timedelta(days=7, minutes=5), asset=Asset.SILVER)
        self.record("45", NOW, asset=Asset.SILVER)
        self.record("50000", NOW - timedelta(days=7, minutes=5), asset=Asset.BITCOIN)
        self.record("56700", NOW, asset=Asset.BITCOIN)

        payload = self.snapshot()
        gold = payload["assets"][0]
        self.assertEqual(Decimal(gold["changes"]["30d"]["percent"]), Decimal("26"))
        self.assertEqual(gold["high_7d"], "3780")
        self.assertEqual(gold["low_7d"], "3600")
        self.assertEqual(Decimal(payload["ratios"]["gold_silver"]["value"]), Decimal("84"))
        self.assertEqual(Decimal(payload["ratios"]["btc_gold"]["value"]), Decimal("15"))
        text = briefing_text(payload)
        self.assertIn("30d: +26.00%", text)
        self.assertIn("Gold/Silver: 84.00x", text)
        self.assertIn("BTC/Gold: 15.00 oz", text)

        market = build_market_snapshot(self.store, NOW, 900)
        self.assertEqual(Decimal(market["ratios"]["gold_silver"]["value"]), Decimal("84"))

    def test_chart_data_builders_and_captions_for_asset_compare_and_ratio(self):
        for offset, g, s, b in (
            (timedelta(days=5), "3500", "40", "60000"),
            (timedelta(days=2), "3700", "44", "55000"),
            (timedelta(0), "3850", "45", "54000"),
        ):
            when = NOW - offset
            self.record(g, when, asset=Asset.GOLD)
            self.record(s, when, asset=Asset.SILVER)
            self.record(b, when, asset=Asset.BITCOIN)

        gold_data = build_chart_data(
            self.store, ChartTarget.GOLD, ChartPeriod.D7, NOW, 900, "America/New_York"
        )
        self.assertEqual(gold_data["point_count"], 3)
        self.assertEqual(Decimal(gold_data["change_percent"]), Decimal("10"))
        self.assertIn("+10.00%", chart_caption(gold_data))

        cmp_data = build_chart_data(
            self.store, ChartTarget.COMPARE, ChartPeriod.ALL, NOW, 900, "America/New_York"
        )
        self.assertTrue(cmp_data["has_chartable_data"])
        self.assertIn("Gold", chart_caption(cmp_data))

        ratio_data = build_chart_data(
            self.store, ChartTarget.GOLD_SILVER, ChartPeriod.D30, NOW, 900, "America/New_York"
        )
        self.assertEqual(ratio_data["point_count"], 3)
        self.assertIn("Gold / Silver Ratio", chart_caption(ratio_data))

    @unittest.skipUnless(importlib.util.find_spec("matplotlib"), "matplotlib is optional offline")
    def test_standalone_and_alert_png_charts_render_cleanly(self):
        for offset, g, s, b in (
            (timedelta(hours=12), "3500", "40", "60000"),
            (timedelta(hours=6), "3650", "42", "58000"),
            (timedelta(0), "3700", "44", "56000"),
        ):
            when = NOW - offset
            self.record(g, when, asset=Asset.GOLD)
            self.record(s, when, asset=Asset.SILVER)
            self.record(b, when, asset=Asset.BITCOIN)
        self.store.add(Asset.GOLD, Direction.BELOW, Decimal("3600"), note="buy")
        self.store.add(Asset.GOLD, Direction.ABOVE, Decimal("9000"), note="far")

        for target in (ChartTarget.GOLD, ChartTarget.COMPARE, ChartTarget.GOLD_SILVER):
            data = build_chart_data(
                self.store, target, ChartPeriod.H24, NOW, 900, "America/New_York"
            )
            png = render_chart(data)
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertGreater(len(png), 5000)

        points = self.store.history(Asset.GOLD, NOW - timedelta(hours=24), NOW)
        alert_png = render_alert_chart(
            Asset.GOLD,
            Decimal("3700"),
            Decimal("3680"),
            "above",
            points,
            timezone_name="America/New_York",
            gap_seconds=900,
            title_detail="Target: above $3,680.00",
        )
        self.assertTrue(alert_png.startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertGreater(len(alert_png), 5000)


if __name__ == "__main__":
    unittest.main()
