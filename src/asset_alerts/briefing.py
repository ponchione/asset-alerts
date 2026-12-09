"""Market briefings, ratios, and chart data builders; independent of Discord and Matplotlib."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from asset_alerts.formatting import format_duration, format_money, format_percent
from asset_alerts.models import (
    Asset,
    ChartPeriod,
    ChartTarget,
    Direction,
    MoveWindow,
    Quote,
    matches,
)

if TYPE_CHECKING:
    from asset_alerts.storage import Store


def _point(quote: Quote) -> dict:
    return {"time": quote.updated_at.astimezone(UTC).isoformat(), "price": str(quote.price)}


def _quote_status(latest: Quote | None, now: datetime, max_age: int) -> str:
    if latest is None:
        return "missing"
    age = (now - latest.updated_at).total_seconds()
    return "future" if age < 0 else "stale" if age > max_age else "fresh"


def _change_from_baseline(
    baseline: Quote | None, latest: Quote | None, status: str, cutoff: datetime, tolerance: int
) -> dict:
    result = {"percent": None, "baseline_at": None, "baseline_price": None, "reason": None}
    if status != "fresh":
        result["reason"] = {
            "missing": "no current quote",
            "stale": "latest quote is stale",
            "future": "latest quote is future-dated",
        }[status]
        return result
    if baseline is None or (cutoff - baseline.updated_at).total_seconds() > tolerance:
        result["reason"] = "insufficient history near baseline"
        return result
    result["percent"] = str((latest.price - baseline.price) / baseline.price * Decimal(100))
    result["baseline_at"] = baseline.updated_at.astimezone(UTC).isoformat()
    result["baseline_price"] = str(baseline.price)
    return result


def _change(
    history: list[Quote], latest: Quote | None, status: str, cutoff: datetime, tolerance: int
) -> dict:
    # Never use a point after the target time, or a much older point, as its baseline.
    baseline = next((point for point in reversed(history) if point.updated_at <= cutoff), None)
    return _change_from_baseline(baseline, latest, status, cutoff, tolerance)


def _nearest_price_alert(latest: Quote | None, status: str, rules: list[dict]) -> dict | None:
    if status != "fresh" or latest is None:
        return None
    nearest = None
    for rule in rules:
        threshold = Decimal(rule["threshold"])
        met = matches(Direction(rule["direction"]), threshold, latest.price)
        distance = Decimal(0) if met else abs(threshold - latest.price)
        movement = "met" if met else "up" if threshold > latest.price else "down"
        candidate = {
            **rule,
            "move_direction": movement,
            "distance_usd": str(distance),
            "distance_percent": str(distance / latest.price * Decimal(100)),
        }
        if nearest is None or distance < Decimal(nearest["distance_usd"]):
            nearest = candidate
    return nearest


def _compute_ratios(asset_entries: dict[str, dict]) -> dict:
    ratios: dict[str, dict] = {}
    gold = asset_entries.get(Asset.GOLD.value)
    silver = asset_entries.get(Asset.SILVER.value)
    bitcoin = asset_entries.get(Asset.BITCOIN.value)

    def pair_ratio(num: dict | None, den: dict | None) -> dict | None:
        if not num or not den or num["status"] != "fresh" or den["status"] != "fresh":
            return None
        num_price = Decimal(num["price"])
        den_price = Decimal(den["price"])
        current = num_price / den_price
        change_7d = None
        num_7d = num["changes"].get("7d", {}).get("baseline_price")
        den_7d = den["changes"].get("7d", {}).get("baseline_price")
        if num_7d and den_7d:
            prev_ratio = Decimal(num_7d) / Decimal(den_7d)
            if prev_ratio > 0:
                change_7d = str((current - prev_ratio) / prev_ratio * Decimal(100))
        return {"value": str(current), "change_7d_percent": change_7d}

    gs = pair_ratio(gold, silver)
    if gs is not None:
        ratios["gold_silver"] = gs
    bg = pair_ratio(bitcoin, gold)
    if bg is not None:
        ratios["btc_gold"] = bg
    return ratios


def build_briefing(
    store: "Store", now: datetime, max_age: int, timezone_name: str, poll_seconds: int = 300
) -> dict:
    """Capture prices, comparisons, ratios, and chart points for durable, repeatable delivery."""
    if now.utcoffset() is None:
        raise ValueError("Briefing timestamps must include a timezone.")
    ZoneInfo(timezone_name)
    now = now.astimezone(UTC)
    window_start = now - timedelta(days=7)
    tolerance = max(max_age, 2 * poll_seconds)
    payload = {
        "version": 2,
        "generated_at": now.isoformat(),
        "timezone": timezone_name,
        "window_start": window_start.isoformat(),
        "gap_seconds": tolerance,
        "assets": [],
        "ratios": {},
    }
    by_asset: dict[str, dict] = {}
    for asset in Asset:
        latest = store.latest(asset)
        if latest is not None and (not latest.price.is_finite() or latest.price <= 0):
            latest = None
        status = _quote_status(latest, now, max_age)
        history = sorted(
            (
                point
                for point in store.history(asset, window_start - timedelta(seconds=tolerance), now)
                if point.updated_at <= now and point.price.is_finite() and point.price > 0
            ),
            key=lambda point: point.updated_at,
        )
        window_points = [point for point in history if point.updated_at >= window_start]
        high_7d = str(max(p.price for p in window_points)) if window_points else None
        low_7d = str(min(p.price for p in window_points)) if window_points else None
        first, _last, count = store.history_bounds(asset)
        price_rules = [
            {
                "id": int(rule["id"]),
                "direction": rule["direction"],
                "threshold": rule["threshold"],
                "repeat": bool(rule["repeat"]),
                "note": rule["note"],
            }
            for rule in store.active_alerts(asset, rule_type="price")
        ]
        move_rules = [
            {
                "id": int(rule["id"]),
                "direction": rule["direction"],
                "threshold": rule["threshold"],
                "window_seconds": int(rule["window_seconds"]),
                "repeat": bool(rule["repeat"]),
                "note": rule["note"],
            }
            for rule in store.active_alerts(asset, rule_type="move")
        ]
        nearest = _nearest_price_alert(latest, status, price_rules)
        cutoff_30d = now - timedelta(days=30)
        baseline_30d = store.observation_before(asset, cutoff_30d, tolerance)
        entry = {
            "asset": asset.value,
            "name": asset.value.title(),
            "unit": asset.unit,
            "price": str(latest.price) if latest else None,
            "quote_time": latest.updated_at.astimezone(UTC).isoformat() if latest else None,
            "status": status,
            "changes": {
                "24h": _change(history, latest, status, now - timedelta(days=1), tolerance),
                "7d": _change(history, latest, status, now - timedelta(days=7), tolerance),
                "30d": _change_from_baseline(baseline_30d, latest, status, cutoff_30d, tolerance),
            },
            "high_7d": high_7d,
            "low_7d": low_7d,
            "nearest_alert": nearest,
            "active_alerts": price_rules,
            "active_move_alerts": move_rules,
            "history": [_point(point) for point in window_points],
            "history_start": first.astimezone(UTC).isoformat() if first else None,
            "history_count": count,
        }
        payload["assets"].append(entry)
        by_asset[asset.value] = entry
    payload["ratios"] = _compute_ratios(by_asset)
    return payload


def build_market_snapshot(
    store: "Store", now: datetime, max_age: int, poll_seconds: int = 300
) -> dict:
    """Lightweight read-only snapshot for /prices: latest quotes, 24h/7d changes, ranges, ratios."""
    if now.utcoffset() is None:
        raise ValueError("Snapshot timestamps must include a timezone.")
    now = now.astimezone(UTC)
    tolerance = max(max_age, 2 * poll_seconds)
    by_asset: dict[str, dict] = {}
    assets_list: list[dict] = []
    for asset in Asset:
        latest = store.latest(asset)
        if latest is not None and (not latest.price.is_finite() or latest.price <= 0):
            latest = None
        status = _quote_status(latest, now, max_age)
        cutoff_24h = now - timedelta(hours=24)
        cutoff_7d = now - timedelta(days=7)
        base_24h = store.observation_before(asset, cutoff_24h, tolerance)
        base_7d = store.observation_before(asset, cutoff_7d, tolerance)
        points_24h = [
            p for p in store.history(asset, cutoff_24h, now) if p.price.is_finite() and p.price > 0
        ]
        high_24h = str(max(p.price for p in points_24h)) if len(points_24h) >= 2 else None
        low_24h = str(min(p.price for p in points_24h)) if len(points_24h) >= 2 else None
        price_rules = [
            {
                "id": int(rule["id"]),
                "direction": rule["direction"],
                "threshold": rule["threshold"],
                "note": rule["note"],
            }
            for rule in store.active_alerts(asset, rule_type="price")
        ]
        move_count = len(store.active_alerts(asset, rule_type="move"))
        entry = {
            "asset": asset.value,
            "name": asset.value.title(),
            "unit": asset.unit,
            "price": str(latest.price) if latest else None,
            "quote_time": latest.updated_at.astimezone(UTC).isoformat() if latest else None,
            "status": status,
            "changes": {
                "24h": _change_from_baseline(base_24h, latest, status, cutoff_24h, tolerance),
                "7d": _change_from_baseline(base_7d, latest, status, cutoff_7d, tolerance),
            },
            "high_24h": high_24h,
            "low_24h": low_24h,
            "nearest_alert": _nearest_price_alert(latest, status, price_rules),
            "active_price_alert_count": len(price_rules),
            "active_move_alert_count": move_count,
        }
        assets_list.append(entry)
        by_asset[asset.value] = entry
    return {
        "generated_at": now.isoformat(),
        "assets": assets_list,
        "ratios": _compute_ratios(by_asset),
    }


def briefing_heading(local_time: datetime) -> str:
    hour = local_time.hour
    if 5 <= hour < 12:
        return "Morning market briefing"
    if 12 <= hour < 17:
        return "Afternoon market briefing"
    if 17 <= hour < 21:
        return "Evening market briefing"
    return "Market briefing"


def briefing_text(payload: dict) -> str:
    """Render one compact Discord message from a stored snapshot (no live lookups)."""
    timezone = ZoneInfo(payload["timezone"])
    generated = datetime.fromisoformat(payload["generated_at"]).astimezone(timezone)
    lines = [f"**{briefing_heading(generated)} · {generated:%b %-d, %Y · %-I:%M %p %Z}**"]
    for asset in payload["assets"]:
        price = (
            f"{format_money(asset['price'])}/{asset['unit']}" if asset["price"] else "No quote yet"
        )
        status = {"fresh": "", "stale": " · STALE", "future": " · FUTURE-DATED", "missing": ""}
        lines.extend(["", f"**{asset['name']}** · {price}{status[asset['status']]}"])
        if asset["quote_time"]:
            quote_time = datetime.fromisoformat(asset["quote_time"]).astimezone(timezone)
            lines.append(f"Quote: {quote_time:%b %-d, %-I:%M %p %Z}")
        changes = []
        for label in ("24h", "7d", "30d"):
            change = asset["changes"].get(label)
            if change is None:
                continue
            if label == "30d" and change["percent"] is None:
                # Only display 30d once enough history exists, keeping warmup concise.
                continue
            if change["percent"] is not None:
                text = format_percent(change["percent"])
            elif change["reason"] == "insufficient history near baseline":
                text = "insufficient history"
            else:
                text = "unavailable (no fresh quote)"
            changes.append(f"{label}: {text}")
        if changes:
            lines.append(" · ".join(changes))
        high_7d = asset.get("high_7d")
        low_7d = asset.get("low_7d")
        if high_7d and low_7d and high_7d != low_7d:
            lines.append(f"7d range: {format_money(low_7d)} – {format_money(high_7d)}")
        nearest = asset["nearest_alert"]
        move_alerts = asset.get("active_move_alerts", [])
        move_suffix = (
            f" · +{len(move_alerts)} move alert{'s' if len(move_alerts) != 1 else ''}"
            if move_alerts
            else ""
        )
        if nearest:
            target = (
                f"Nearest: #{nearest['id']} {nearest['direction']} "
                f"{format_money(nearest['threshold'])}"
            )
            note = f" ({nearest['note']})" if nearest.get("note") else ""
            if nearest["move_direction"] == "met":
                lines.append(f"{target}{note} · condition currently met{move_suffix}")
            else:
                percent = Decimal(nearest["distance_percent"])
                lines.append(
                    f"{target}{note} · {nearest['move_direction']} "
                    f"{format_money(nearest['distance_usd'])} ({percent:.2f}%) away{move_suffix}"
                )
        elif asset["active_alerts"]:
            lines.append(f"Nearest alert: waiting for a fresh quote.{move_suffix}")
        elif move_alerts:
            first_move = move_alerts[0]
            win = MoveWindow.from_seconds(int(first_move["window_seconds"])).value
            lines.append(
                f"Move alerts: {len(move_alerts)} active "
                f"(#{first_move['id']} {first_move['direction']} "
                f"{Decimal(first_move['threshold']):.2f}% / {win})"
            )
        else:
            lines.append("No active alerts.")

    ratios = payload.get("ratios") or {}
    ratio_parts = []
    if "gold_silver" in ratios:
        gs = ratios["gold_silver"]
        delta = (
            f" ({format_percent(gs['change_7d_percent'])} 7d)"
            if gs.get("change_7d_percent") is not None
            else ""
        )
        ratio_parts.append(f"Gold/Silver: {Decimal(gs['value']):.2f}x{delta}")
    if "btc_gold" in ratios:
        bg = ratios["btc_gold"]
        delta = (
            f" ({format_percent(bg['change_7d_percent'])} 7d)"
            if bg.get("change_7d_percent") is not None
            else ""
        )
        ratio_parts.append(f"BTC/Gold: {Decimal(bg['value']):.2f} oz{delta}")
    if ratio_parts:
        lines.extend(["", "**Ratios** · " + " · ".join(ratio_parts)])

    lines.extend(
        ["", "USD spot prices · Changes use locally observed history; gaps are not filled."]
    )
    text = "\n".join(lines)
    # Leave room for a short attachment-permission notice in Discord's 2,000-character limit.
    return text if len(text) <= 1850 else text[:1849] + "…"


def _pair_ratio_points(
    gold_points: list[Quote], silver_points: list[Quote], max_skew_seconds: int
) -> list[dict]:
    """Pair gold and silver observations whose timestamps are within max_skew_seconds."""
    paired: list[dict] = []
    j = 0
    count_s = len(silver_points)
    for g in gold_points:
        while j + 1 < count_s and abs(
            (silver_points[j + 1].updated_at - g.updated_at).total_seconds()
        ) <= abs((silver_points[j].updated_at - g.updated_at).total_seconds()):
            j += 1
        if j >= count_s:
            break
        s = silver_points[j]
        if abs((s.updated_at - g.updated_at).total_seconds()) <= max_skew_seconds:
            ratio = g.price / s.price
            paired.append(
                {
                    "time": g.updated_at.astimezone(UTC).isoformat(),
                    "ratio": str(ratio),
                    "gold": str(g.price),
                    "silver": str(s.price),
                }
            )
    return paired


def build_chart_data(
    store: "Store",
    target: ChartTarget,
    period: ChartPeriod,
    now: datetime,
    max_age: int,
    timezone_name: str,
    poll_seconds: int = 300,
) -> dict:
    """Build pure domain chart payload for single asset, comparison, or gold/silver ratio."""
    if now.utcoffset() is None:
        raise ValueError("Chart timestamps must include a timezone.")
    ZoneInfo(timezone_name)
    now = now.astimezone(UTC)
    tolerance = max(max_age, 2 * poll_seconds)

    if period.timedelta is not None:
        requested_start = now - period.timedelta
    else:
        firsts = [
            first
            for asset in Asset
            if (first := store.history_bounds(asset)[0]) is not None and first <= now
        ]
        requested_start = min(firsts) if firsts else now - timedelta(hours=24)

    base_meta = {
        "target": target.value,
        "period": period.value,
        "period_label": period.label,
        "generated_at": now.isoformat(),
        "timezone": timezone_name,
        "requested_start": requested_start.isoformat(),
        "gap_seconds": tolerance,
    }

    if target in (ChartTarget.GOLD, ChartTarget.SILVER, ChartTarget.BITCOIN):
        asset = Asset(target.value)
        latest = store.latest(asset)
        if latest is not None and (not latest.price.is_finite() or latest.price <= 0):
            latest = None
        status = _quote_status(latest, now, max_age)
        points = [
            p
            for p in store.history(asset, requested_start, now)
            if p.updated_at <= now and p.price.is_finite() and p.price > 0
        ]
        first_all, _last_all, total_count = store.history_bounds(asset)
        partial = (
            period.timedelta is not None
            and bool(points)
            and points[0].updated_at > requested_start + timedelta(seconds=tolerance)
        )
        start_price = points[0].price if points else None
        end_price = points[-1].price if points else None
        change_usd = (end_price - start_price) if len(points) >= 2 else None
        change_pct = (
            (change_usd / start_price * Decimal(100))
            if change_usd is not None and start_price
            else None
        )
        high_point = max(points, key=lambda p: p.price) if points else None
        low_point = min(points, key=lambda p: p.price) if points else None
        price_rules = [
            {
                "id": int(rule["id"]),
                "direction": rule["direction"],
                "threshold": rule["threshold"],
                "repeat": bool(rule["repeat"]),
                "note": rule["note"],
            }
            for rule in store.active_alerts(asset, rule_type="price")
        ]
        return {
            **base_meta,
            "kind": "asset",
            "asset": asset.value,
            "name": asset.value.title(),
            "unit": asset.unit,
            "price": str(latest.price) if latest else None,
            "quote_time": latest.updated_at.astimezone(UTC).isoformat() if latest else None,
            "status": status,
            "partial": partial,
            "point_count": len(points),
            "total_history_count": total_count,
            "history_start": first_all.astimezone(UTC).isoformat() if first_all else None,
            "start_price": str(start_price) if start_price is not None else None,
            "end_price": str(end_price) if end_price is not None else None,
            "change_usd": str(change_usd) if change_usd is not None else None,
            "change_percent": str(change_pct) if change_pct is not None else None,
            "high_price": str(high_point.price) if high_point else None,
            "high_at": high_point.updated_at.astimezone(UTC).isoformat() if high_point else None,
            "low_price": str(low_point.price) if low_point else None,
            "low_at": low_point.updated_at.astimezone(UTC).isoformat() if low_point else None,
            "active_alerts": price_rules,
            "history": [_point(p) for p in points],
        }

    if target == ChartTarget.COMPARE:
        series = []
        for asset in Asset:
            points = [
                p
                for p in store.history(asset, requested_start, now)
                if p.updated_at <= now and p.price.is_finite() and p.price > 0
            ]
            if len(points) >= 2:
                base_price = points[0].price
                norm_points = [
                    {
                        "time": p.updated_at.astimezone(UTC).isoformat(),
                        "percent": str((p.price - base_price) / base_price * Decimal(100)),
                    }
                    for p in points
                ]
                end_pct = norm_points[-1]["percent"]
            else:
                norm_points = []
                end_pct = None
            series.append(
                {
                    "asset": asset.value,
                    "name": asset.value.title(),
                    "point_count": len(points),
                    "start_price": str(points[0].price) if points else None,
                    "end_price": str(points[-1].price) if points else None,
                    "start_at": points[0].updated_at.astimezone(UTC).isoformat()
                    if points
                    else None,
                    "return_percent": end_pct,
                    "points": norm_points,
                }
            )
        any_points = [
            datetime.fromisoformat(s["start_at"]) for s in series if s["start_at"] is not None
        ]
        partial = (
            period.timedelta is not None
            and bool(any_points)
            and min(any_points) > requested_start + timedelta(seconds=tolerance)
        )
        return {
            **base_meta,
            "kind": "compare",
            "partial": partial,
            "series": series,
            "has_chartable_data": any(len(s["points"]) >= 2 for s in series),
        }

    # Gold / Silver ratio
    gold_points = [
        p
        for p in store.history(Asset.GOLD, requested_start, now)
        if p.updated_at <= now and p.price.is_finite() and p.price > 0
    ]
    silver_points = [
        p
        for p in store.history(Asset.SILVER, requested_start, now)
        if p.updated_at <= now and p.price.is_finite() and p.price > 0
    ]
    paired = _pair_ratio_points(gold_points, silver_points, min(tolerance, 900))
    ratios_dec = [Decimal(p["ratio"]) for p in paired]
    high_entry = max(paired, key=lambda p: Decimal(p["ratio"])) if paired else None
    low_entry = min(paired, key=lambda p: Decimal(p["ratio"])) if paired else None
    avg_ratio = (sum(ratios_dec) / Decimal(len(ratios_dec))) if ratios_dec else None
    change_pct = (
        (ratios_dec[-1] - ratios_dec[0]) / ratios_dec[0] * Decimal(100)
        if len(ratios_dec) >= 2 and ratios_dec[0] > 0
        else None
    )
    partial = (
        period.timedelta is not None
        and bool(paired)
        and datetime.fromisoformat(paired[0]["time"])
        > requested_start + timedelta(seconds=tolerance)
    )
    return {
        **base_meta,
        "kind": "ratio",
        "partial": partial,
        "point_count": len(paired),
        "current_ratio": paired[-1]["ratio"] if paired else None,
        "start_ratio": paired[0]["ratio"] if paired else None,
        "avg_ratio": str(avg_ratio) if avg_ratio is not None else None,
        "high_ratio": high_entry["ratio"] if high_entry else None,
        "high_at": high_entry["time"] if high_entry else None,
        "low_ratio": low_entry["ratio"] if low_entry else None,
        "low_at": low_entry["time"] if low_entry else None,
        "change_percent": str(change_pct) if change_pct is not None else None,
        "points": paired,
    }


def chart_caption(chart_data: dict) -> str:
    """Build a concise summary caption for /chart and CLI output."""
    tz = ZoneInfo(chart_data["timezone"])
    period_label = chart_data["period_label"]
    kind = chart_data["kind"]

    if kind == "asset":
        name = chart_data["name"]
        points = chart_data["history"]
        if len(points) < 2:
            obs = "1 observation" if len(points) == 1 else "no observations"
            return (
                f"**{name} ({period_label})**\n"
                f"History is still warming up ({obs} in this window; "
                "need at least 2 to draw a chart)."
            )
        price_str = (
            f"{format_money(chart_data['price'])} / {chart_data['unit']}"
            if chart_data["price"]
            else format_money(chart_data["end_price"])
        )
        status_note = ""
        if chart_data["status"] == "stale":
            status_note = " · ⚠️ STALE"
        elif chart_data["status"] == "future":
            status_note = " · ⚠️ FUTURE-DATED"
        change_usd = Decimal(chart_data["change_usd"])
        sign = "+" if change_usd >= 0 else "-"
        lo_str = format_money(chart_data["low_price"])
        hi_str = format_money(chart_data["high_price"])
        change_line = (
            f"Change: **{sign}{format_money(abs(change_usd))} "
            f"({format_percent(chart_data['change_percent'])})** · "
            f"Range: {lo_str} – {hi_str}"
        )
        first_t = datetime.fromisoformat(points[0]["time"]).astimezone(tz)
        last_t = datetime.fromisoformat(points[-1]["time"]).astimezone(tz)
        coverage = "Partial coverage · " if chart_data["partial"] else ""
        lines = [
            f"**{name} · {period_label}** — **{price_str}**{status_note}",
            change_line,
            (
                f"-# {coverage}{chart_data['point_count']:,} observations · "
                f"{first_t:%b %-d, %-I:%M %p} to {last_t:%b %-d, %-I:%M %p %Z}"
            ),
        ]
        if chart_data["active_alerts"]:
            alert_bits = ", ".join(
                f"#{a['id']} {a['direction']} {format_money(a['threshold'])}"
                for a in chart_data["active_alerts"][:4]
            )
            extra = (
                f" (+{len(chart_data['active_alerts']) - 4} more)"
                if len(chart_data["active_alerts"]) > 4
                else ""
            )
            lines.append(f"-# Active alerts: {alert_bits}{extra}")
        return "\n".join(lines)

    if kind == "compare":
        if not chart_data["has_chartable_data"]:
            return (
                f"**Performance Comparison ({period_label})**\n"
                "Not enough local observations yet (need at least 2 observations for an asset)."
            )
        lines = [f"**Performance Comparison · {period_label}** (normalized % return)"]
        parts = []
        for s in chart_data["series"]:
            if s["return_percent"] is not None:
                parts.append(f"**{s['name']}**: {format_percent(s['return_percent'])}")
            else:
                parts.append(f"**{s['name']}**: warming up")
        lines.append(" · ".join(parts))
        if chart_data["partial"]:
            lines.append("-# Partial coverage based on locally observed history.")
        return "\n".join(lines)

    # Gold / Silver ratio
    if chart_data["point_count"] < 2:
        return (
            f"**Gold / Silver Ratio ({period_label})**\n"
            "Not enough paired Gold and Silver observations in this window yet."
        )
    current = Decimal(chart_data["current_ratio"])
    avg = Decimal(chart_data["avg_ratio"])
    low = Decimal(chart_data["low_ratio"])
    high = Decimal(chart_data["high_ratio"])
    lines = [
        f"**Gold / Silver Ratio · {period_label}** — **{current:.2f}x** "
        f"({format_percent(chart_data['change_percent'])})",
        f"Range: {low:.2f}x – {high:.2f}x · Period avg: {avg:.2f}x",
        f"-# {chart_data['point_count']:,} paired observations · gap breaks over "
        f"{format_duration(chart_data['gap_seconds'])}",
    ]
    return "\n".join(lines)
