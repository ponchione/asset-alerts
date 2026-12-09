"""Local PNG charts for briefings, /chart queries, and triggered alerts."""

from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from threading import Lock
from zoneinfo import ZoneInfo

from asset_alerts.formatting import format_money, format_percent
from asset_alerts.models import Asset, Quote

_RENDER_LOCK = Lock()

_BG = "#101722"
_PANEL = "#172231"
_FG = "#eff4fc"
_MUTED = "#b0bfd0"
_SPINE = "#2d3d52"
_POSITIVE = "#4ade80"
_NEGATIVE = "#f87171"
_ASSET_COLORS = {"gold": "#f4ca69", "silver": "#c0d2e3", "bitcoin": "#f59b59"}
_RATIO_COLOR = "#7dd3fc"


def _segments(points: list[dict], gap_seconds: int) -> list[list[dict]]:
    """Split observed points so lines cannot bridge a collection outage."""
    segments: list[list[dict]] = []
    for point in points:
        if (
            not segments
            or (
                datetime.fromisoformat(point["time"])
                - datetime.fromisoformat(segments[-1][-1]["time"])
            ).total_seconds()
            > gap_seconds
        ):
            segments.append([])
        segments[-1].append(point)
    return segments


def _usd_tick_formatter(span: float, max_val: float):
    def fmt(value: float, _pos: int) -> str:
        if max_val >= 1000 and span >= 20 and abs(value - round(value)) < 1e-6:
            return f"${value:,.0f}"
        if max_val >= 1 or value == 0:
            return f"${value:,.2f}"
        return f"${value:.4g}"

    return fmt


def _date_format(span: timedelta) -> str:
    if span <= timedelta(hours=36):
        return "%b %d\n%-I:%M %p"
    if span <= timedelta(days=2):
        return "%b %d\n%-I:%M %p"
    return "%b %d"


def _compute_ylim(values: list[float], extra_values: list[float], margin: float = 0.16):
    combined = values + extra_values
    if not combined:
        return 0.0, 1.0
    lo, hi = min(combined), max(combined)
    span = hi - lo
    if span <= 0:
        pad = max(abs(hi) * 0.02, 0.5)
    else:
        pad = span * margin
    return lo - pad, hi + pad


def _split_alerts_by_scale(
    active_alerts: list[dict], prices: list[float]
) -> tuple[list[tuple[tuple[str, str], list[dict]]], list[dict]]:
    """Group active alerts and keep distant targets from squashing the price curve."""
    grouped: dict[tuple[str, str], list[dict]] = {}
    for rule in active_alerts:
        key = (rule["direction"], rule["threshold"])
        grouped.setdefault(key, []).append(rule)

    if len(prices) < 2:
        return list(grouped.items()), []

    lo, hi = min(prices), max(prices)
    span = hi - lo
    mid = (lo + hi) / 2
    # Allow alerts within 45% of the visible span or 8% of price around the range.
    buffer = max(span * 0.45, abs(mid) * 0.08, 1e-6)
    visible: list[tuple[tuple[str, str], list[dict]]] = []
    offscale: list[dict] = []
    for key, rules in grouped.items():
        val = float(Decimal(key[1]))
        if lo - buffer <= val <= hi + buffer:
            visible.append((key, rules))
        else:
            offscale.extend(rules)
    return visible, offscale


def _draw_alert_lines(
    axis,
    visible_alerts: list[tuple[tuple[str, str], list[dict]]],
    *,
    show_notes: bool = False,
) -> None:
    for (direction, threshold), rules in visible_alerts:
        value = float(Decimal(threshold))
        line_color = _POSITIVE if direction == "above" else _NEGATIVE
        axis.axhline(value, color=line_color, linewidth=0.95, linestyle="--", alpha=0.65)
        if len(visible_alerts) <= 4:
            first = rules[0]
            extra = f" (+{len(rules) - 1})" if len(rules) > 1 else ""
            note = f" · {first['note'][:24]}" if show_notes and first.get("note") else ""
            label = f"#{first['id']}{extra} {direction} {format_money(threshold)}{note}"
            axis.text(
                0.99,
                value,
                label,
                transform=axis.get_yaxis_transform(),
                ha="right",
                va="bottom",
                color=line_color,
                size=8,
                alpha=0.92,
                clip_on=True,
                parse_math=False,
                bbox={"facecolor": _PANEL, "edgecolor": "none", "alpha": 0.72, "pad": 1.2},
            )


def _briefing_banner(local_now: datetime) -> str:
    hour = local_now.hour
    if 5 <= hour < 12:
        return "YOUR MORNING MARKETS"
    if 12 <= hour < 17:
        return "YOUR AFTERNOON MARKETS"
    if 17 <= hour < 21:
        return "YOUR EVENING MARKETS"
    return "MARKET BRIEFING"


def render_briefing_chart(payload: dict) -> bytes:
    """Render without pyplot/global styling; serialize Matplotlib's shared font machinery."""
    with _RENDER_LOCK:
        return _render_briefing(payload)


def render_chart(chart_data: dict) -> bytes:
    """Render a standalone PNG chart for an asset, performance comparison, or ratio."""
    with _RENDER_LOCK:
        kind = chart_data["kind"]
        if kind == "asset":
            return _render_asset(chart_data)
        if kind == "compare":
            return _render_compare(chart_data)
        if kind == "ratio":
            return _render_ratio(chart_data)
        raise ValueError(f"Unknown chart kind: {kind}")


def render_alert_chart(
    asset: Asset,
    price: Decimal,
    threshold: Decimal | None,
    direction: str,
    points: list[Quote],
    *,
    timezone_name: str,
    gap_seconds: int,
    title_detail: str = "",
    baseline: Quote | None = None,
) -> bytes:
    """Render a compact dark-theme PNG chart for a triggered alert notification."""
    with _RENDER_LOCK:
        return _render_alert(
            asset,
            price,
            threshold,
            direction,
            points,
            timezone_name=timezone_name,
            gap_seconds=gap_seconds,
            title_detail=title_detail,
            baseline=baseline,
        )


def _style_axis(axis, timezone: ZoneInfo, axis_start: datetime, axis_end: datetime) -> None:
    from matplotlib.dates import AutoDateLocator, DateFormatter

    axis.set_xlim(axis_start, axis_end)
    axis.xaxis.set_major_locator(AutoDateLocator(tz=timezone, minticks=3, maxticks=6))
    axis.xaxis.set_major_formatter(DateFormatter(_date_format(axis_end - axis_start), tz=timezone))
    axis.tick_params(colors=_MUTED, labelsize=8.5)
    axis.grid(alpha=0.14, color=_MUTED, linestyle="-", linewidth=0.6)
    for spine in axis.spines.values():
        spine.set_color(_SPINE)


def _render_briefing(payload: dict) -> bytes:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FuncFormatter, MaxNLocator

    timezone = ZoneInfo(payload["timezone"])
    generated = datetime.fromisoformat(payload["generated_at"])
    requested_start = datetime.fromisoformat(payload["window_start"])
    observed_times = [
        datetime.fromisoformat(point["time"])
        for asset in payload["assets"]
        for point in asset["history"]
    ]
    start = min(observed_times, default=generated)
    # A single observation still needs a useful time axis, without inventing earlier data.
    axis_start = min(start, generated - timedelta(hours=1))
    right_pad = max(timedelta(minutes=5), (generated - axis_start) * 0.025)
    axis_end = generated + right_pad
    partial = start > requested_start + timedelta(seconds=payload["gap_seconds"])

    figure = Figure(figsize=(10, 9.2), dpi=135, facecolor=_BG)
    canvas = FigureCanvasAgg(figure)
    figure.subplots_adjust(left=0.125, right=0.955, top=0.815, bottom=0.13, hspace=0.62)

    local_now = generated.astimezone(timezone)
    figure.text(
        0.125,
        0.945,
        _briefing_banner(local_now),
        color=_FG,
        size=19,
        weight="bold",
        parse_math=False,
    )
    figure.text(
        0.125,
        0.908,
        f"{local_now:%b %-d, %Y · %-I:%M %p %Z}",
        color=_MUTED,
        size=11,
        parse_math=False,
    )

    ratios = payload.get("ratios") or {}
    ratio_bits = []
    if "gold_silver" in ratios:
        ratio_bits.append(f"Au/Ag {Decimal(ratios['gold_silver']['value']):.2f}x")
    if "btc_gold" in ratios:
        ratio_bits.append(f"BTC/Au {Decimal(ratios['btc_gold']['value']):.2f} oz")
    if ratio_bits:
        figure.text(
            0.955,
            0.912,
            "  ·  ".join(ratio_bits),
            color=_MUTED,
            size=9.5,
            ha="right",
            weight="bold",
            parse_math=False,
        )

    coverage = "Partial 7-day history" if partial else "Past 7 days"
    observed_range = (
        f"{coverage} · Observations: {start.astimezone(timezone):%b %-d, %-I:%M %p}"
        f" to {max(observed_times).astimezone(timezone):%b %-d, %-I:%M %p %Z}"
        if observed_times
        else "History collection is starting · No observations available"
    )
    figure.text(0.125, 0.878, observed_range, color=_MUTED, size=9, parse_math=False)

    for index, asset in enumerate(payload["assets"], start=1):
        axis = figure.add_subplot(3, 1, index, facecolor=_PANEL)
        color = _ASSET_COLORS[asset["asset"]]
        points = asset["history"]
        prices = [float(Decimal(point["price"])) for point in points]
        visible_alerts, offscale_alerts = _split_alerts_by_scale(asset["active_alerts"], prices)
        visible_thresholds = [float(Decimal(key[1])) for key, _ in visible_alerts]
        y_lo, y_hi = _compute_ylim(prices, visible_thresholds, margin=0.18)

        for segment in _segments(points, payload["gap_seconds"]):
            times = [datetime.fromisoformat(point["time"]) for point in segment]
            vals = [float(Decimal(point["price"])) for point in segment]
            axis.plot(
                times,
                vals,
                color=color,
                linewidth=1.9,
                marker="." if len(segment) < 12 else None,
                markersize=5.5,
                zorder=3,
            )
            if len(segment) >= 2:
                axis.fill_between(times, vals, y_lo, color=color, alpha=0.09, zorder=2)

        if points:
            last_t = datetime.fromisoformat(points[-1]["time"])
            last_v = float(Decimal(points[-1]["price"]))
            axis.scatter(
                [last_t], [last_v], color=color, s=28, zorder=5, edgecolors=_BG, linewidths=0.8
            )

        _draw_alert_lines(axis, visible_alerts)

        title = asset["name"]
        if asset["price"]:
            title += f" · {format_money(asset['price'])}"
        if asset["status"] != "fresh":
            title += " · " + asset["status"].upper().replace("MISSING", "NO QUOTE")
        if len(visible_alerts) > 4:
            title += f" · {len(asset['active_alerts'])} active targets"
        axis.set_title(
            title, loc="left", color=_FG, fontsize=12, weight="bold", pad=10, parse_math=False
        )

        # Right-side change summary on panel header
        badge_parts = []
        badge_color = _MUTED
        for label in ("24h", "7d"):
            chg = asset.get("changes", {}).get(label)
            if chg and chg.get("percent") is not None:
                pct = Decimal(chg["percent"])
                badge_parts.append(f"{label} {format_percent(pct)}")
                badge_color = _POSITIVE if pct >= 0 else _NEGATIVE
        if badge_parts:
            axis.set_title(
                "  ·  ".join(badge_parts),
                loc="right",
                color=badge_color,
                fontsize=9.5,
                weight="bold",
                pad=10,
                parse_math=False,
            )

        if len(points) < 2:
            message = "Collecting history · one observation" if points else "No observations yet"
            axis.text(
                0.5,
                0.5,
                message,
                transform=axis.transAxes,
                ha="center",
                color=_MUTED,
                fontsize=10,
                parse_math=False,
            )
        else:
            annotations = []
            if datetime.fromisoformat(points[0]["time"]) > requested_start + timedelta(
                seconds=payload["gap_seconds"]
            ):
                first = datetime.fromisoformat(points[0]["time"]).astimezone(timezone)
                annotations.append(f"Since {first:%b %-d, %-I:%M %p %Z}")
            high_7d = asset.get("high_7d")
            low_7d = asset.get("low_7d")
            if high_7d and low_7d and high_7d != low_7d:
                annotations.append(f"7d range {format_money(low_7d)}–{format_money(high_7d)}")
            if offscale_alerts:
                off_list = ", ".join(
                    f"#{r['id']} {r['direction']} {format_money(r['threshold'])}"
                    for r in offscale_alerts[:2]
                )
                extra = f" +{len(offscale_alerts) - 2}" if len(offscale_alerts) > 2 else ""
                annotations.append(f"Off-scale: {off_list}{extra}")
            if annotations:
                axis.text(
                    0.012,
                    0.07,
                    " · ".join(annotations),
                    transform=axis.transAxes,
                    color=_MUTED,
                    size=7.8,
                    parse_math=False,
                    bbox={"facecolor": _PANEL, "edgecolor": "none", "alpha": 0.72, "pad": 1.2},
                )

        axis.set_ylabel(f"USD / {asset['unit']}", color=_MUTED, fontsize=9)
        if prices or visible_thresholds:
            axis.set_ylim(y_lo, y_hi)
            axis.yaxis.set_major_formatter(
                FuncFormatter(_usd_tick_formatter(y_hi - y_lo, max(abs(y_hi), abs(y_lo))))
            )
        axis.yaxis.set_major_locator(MaxNLocator(nbins=4))
        _style_axis(axis, timezone, axis_start, axis_end)

    figure.text(
        0.125,
        0.04,
        f"Times: {payload['timezone']} · Locally observed spot prices · "
        "Dashed lines: nearby active alerts\n"
        f"Line breaks mark gaps over {payload['gap_seconds'] // 60} min; no missing prices filled.",
        color=_MUTED,
        size=8,
        linespacing=1.7,
        parse_math=False,
    )
    output = BytesIO()
    canvas.print_png(output)
    return output.getvalue()


def _render_asset(data: dict) -> bytes:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FuncFormatter, MaxNLocator

    timezone = ZoneInfo(data["timezone"])
    generated = datetime.fromisoformat(data["generated_at"])
    points = data["history"]
    color = _ASSET_COLORS[data["asset"]]

    figure = Figure(figsize=(10, 5.5), dpi=140, facecolor=_BG)
    canvas = FigureCanvasAgg(figure)
    figure.subplots_adjust(left=0.12, right=0.955, top=0.77, bottom=0.185)
    axis = figure.add_subplot(1, 1, 1, facecolor=_PANEL)

    title = f"{data['name'].upper()}  ·  {data['period_label'].upper()}"
    figure.text(0.12, 0.925, title, color=_FG, size=15, weight="bold", parse_math=False)

    price_label = (
        f"{format_money(data['price'])} / {data['unit']}"
        if data["price"]
        else format_money(data["end_price"])
        if data["end_price"]
        else "No quote yet"
    )
    if data["status"] == "stale":
        price_label += "  (STALE)"
    figure.text(0.12, 0.865, price_label, color=color, size=14, weight="bold", parse_math=False)

    if data["change_percent"] is not None:
        chg_usd = Decimal(data["change_usd"])
        chg_pct = Decimal(data["change_percent"])
        sign = "+" if chg_usd >= 0 else "-"
        chg_color = _POSITIVE if chg_usd >= 0 else _NEGATIVE
        figure.text(
            0.955,
            0.87,
            f"{sign}{format_money(abs(chg_usd))}  ({format_percent(chg_pct)})",
            color=chg_color,
            size=12.5,
            weight="bold",
            ha="right",
            parse_math=False,
        )

    if points:
        first_t = datetime.fromisoformat(points[0]["time"])
        last_t = datetime.fromisoformat(points[-1]["time"])
        coverage = "Partial coverage · " if data["partial"] else ""
        range_text = (
            f"Low {format_money(data['low_price'])} · High {format_money(data['high_price'])} · "
            if data["high_price"] and data["low_price"]
            else ""
        )
        subtitle = (
            f"{coverage}{range_text}{data['point_count']:,} obs · "
            f"{first_t.astimezone(timezone):%b %-d, %-I:%M %p} to "
            f"{last_t.astimezone(timezone):%b %-d, %-I:%M %p %Z}"
        )
        axis_start = min(first_t, generated - timedelta(hours=1))
    else:
        subtitle = "No observations in this window yet"
        axis_start = generated - timedelta(hours=1)
    figure.text(0.12, 0.818, subtitle, color=_MUTED, size=8.8, parse_math=False)

    right_pad = max(timedelta(minutes=5), (generated - axis_start) * 0.028)
    axis_end = generated + right_pad

    prices = [float(Decimal(p["price"])) for p in points]
    visible_alerts, offscale_alerts = _split_alerts_by_scale(data["active_alerts"], prices)
    visible_thresholds = [float(Decimal(key[1])) for key, _ in visible_alerts]
    y_lo, y_hi = _compute_ylim(prices, visible_thresholds, margin=0.16)

    for segment in _segments(points, data["gap_seconds"]):
        times = [datetime.fromisoformat(p["time"]) for p in segment]
        vals = [float(Decimal(p["price"])) for p in segment]
        axis.plot(
            times,
            vals,
            color=color,
            linewidth=2.0,
            marker="." if len(segment) < 12 else None,
            markersize=6,
            zorder=3,
        )
        if len(segment) >= 2:
            axis.fill_between(times, vals, y_lo, color=color, alpha=0.10, zorder=2)

    if len(points) >= 2:
        last_t = datetime.fromisoformat(points[-1]["time"])
        last_v = float(Decimal(points[-1]["price"]))
        axis.axhline(last_v, color=color, linewidth=0.7, linestyle=":", alpha=0.45, zorder=2)
        axis.scatter(
            [last_t], [last_v], color=color, s=38, zorder=5, edgecolors=_BG, linewidths=1.0
        )
        if data["high_price"] != data["low_price"]:
            total_span = max((axis_end - axis_start).total_seconds(), 1.0)

            def edge_align(moment: datetime) -> str:
                frac = (moment - axis_start).total_seconds() / total_span
                return "left" if frac < 0.16 else "right" if frac > 0.84 else "center"

            hi_t = datetime.fromisoformat(data["high_at"])
            hi_v = float(Decimal(data["high_price"]))
            lo_t = datetime.fromisoformat(data["low_at"])
            lo_v = float(Decimal(data["low_price"]))
            axis.scatter([hi_t], [hi_v], color=_POSITIVE, s=26, zorder=5)
            axis.annotate(
                f"H {format_money(data['high_price'])}",
                (hi_t, hi_v),
                xytext=(0, 7),
                textcoords="offset points",
                ha=edge_align(hi_t),
                color=_POSITIVE,
                fontsize=8,
                weight="bold",
                parse_math=False,
            )
            axis.scatter([lo_t], [lo_v], color=_NEGATIVE, s=26, zorder=5)
            axis.annotate(
                f"L {format_money(data['low_price'])}",
                (lo_t, lo_v),
                xytext=(0, -12),
                textcoords="offset points",
                ha=edge_align(lo_t),
                color=_NEGATIVE,
                fontsize=8,
                weight="bold",
                parse_math=False,
            )
    else:
        message = "Collecting history · 1 observation" if points else "No observations yet"
        axis.text(
            0.5,
            0.5,
            message,
            transform=axis.transAxes,
            ha="center",
            color=_MUTED,
            size=11,
            parse_math=False,
        )

    _draw_alert_lines(axis, visible_alerts, show_notes=True)

    axis.set_ylabel(f"USD / {data['unit']}", color=_MUTED, fontsize=9.5)
    if prices or visible_thresholds:
        axis.set_ylim(y_lo, y_hi)
        axis.yaxis.set_major_formatter(
            FuncFormatter(_usd_tick_formatter(y_hi - y_lo, max(abs(y_hi), abs(y_lo))))
        )
    axis.yaxis.set_major_locator(MaxNLocator(nbins=5))
    _style_axis(axis, timezone, axis_start, axis_end)

    footer_lines = [
        f"Times: {data['timezone']} · Source: gold-api.com · "
        f"Line breaks mark gaps over {data['gap_seconds'] // 60} min"
    ]
    if offscale_alerts:
        off_text = ", ".join(
            f"#{r['id']} {r['direction']} {format_money(r['threshold'])}"
            for r in offscale_alerts[:4]
        )
        extra = f" (+{len(offscale_alerts) - 4} more)" if len(offscale_alerts) > 4 else ""
        footer_lines.append(f"Off-scale active alerts: {off_text}{extra}")
    figure.text(
        0.12,
        0.045,
        "\n".join(footer_lines),
        color=_MUTED,
        size=8,
        linespacing=1.6,
        parse_math=False,
    )

    output = BytesIO()
    canvas.print_png(output)
    return output.getvalue()


def _render_compare(data: dict) -> bytes:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FuncFormatter, MaxNLocator

    timezone = ZoneInfo(data["timezone"])
    generated = datetime.fromisoformat(data["generated_at"])

    figure = Figure(figsize=(10, 5.6), dpi=140, facecolor=_BG)
    canvas = FigureCanvasAgg(figure)
    figure.subplots_adjust(left=0.11, right=0.955, top=0.75, bottom=0.18)
    axis = figure.add_subplot(1, 1, 1, facecolor=_PANEL)

    figure.text(
        0.11,
        0.925,
        f"PERFORMANCE COMPARISON  ·  {data['period_label'].upper()}",
        color=_FG,
        size=15,
        weight="bold",
        parse_math=False,
    )
    figure.text(
        0.11,
        0.87,
        "Normalized % return from first local observation in window",
        color=_MUTED,
        size=9.5,
        parse_math=False,
    )

    all_times = [datetime.fromisoformat(p["time"]) for s in data["series"] for p in s["points"]]
    all_pcts = [float(Decimal(p["percent"])) for s in data["series"] for p in s["points"]]
    axis_start = min(all_times, default=generated - timedelta(hours=1))
    axis_start = min(axis_start, generated - timedelta(hours=1))
    right_pad = max(timedelta(minutes=5), (generated - axis_start) * 0.03)
    axis_end = generated + right_pad

    axis.axhline(0.0, color=_MUTED, linewidth=0.9, linestyle="--", alpha=0.45, zorder=2)

    legend_handles = []
    for series in data["series"]:
        points = series["points"]
        if len(points) < 2:
            continue
        color = _ASSET_COLORS[series["asset"]]
        ret = Decimal(series["return_percent"])
        label = f"{series['name']}  {format_percent(ret)}"
        first_seg = True
        for segment in _segments(points, data["gap_seconds"]):
            times = [datetime.fromisoformat(p["time"]) for p in segment]
            vals = [float(Decimal(p["percent"])) for p in segment]
            (line,) = axis.plot(
                times,
                vals,
                color=color,
                linewidth=2.1,
                label=label if first_seg else None,
                zorder=3,
            )
            if first_seg:
                legend_handles.append(line)
                first_seg = False
        last_t = datetime.fromisoformat(points[-1]["time"])
        last_v = float(Decimal(points[-1]["percent"]))
        axis.scatter(
            [last_t], [last_v], color=color, s=36, zorder=5, edgecolors=_BG, linewidths=0.9
        )

    if legend_handles:
        legend = axis.legend(
            loc="lower left",
            bbox_to_anchor=(0.0, 1.02),
            ncol=len(legend_handles),
            frameon=False,
            fontsize=9.5,
            labelcolor=_FG,
            columnspacing=1.8,
            handlelength=1.8,
        )
        legend.set_zorder(6)
    else:
        axis.text(
            0.5,
            0.5,
            "Not enough local observations yet",
            transform=axis.transAxes,
            ha="center",
            color=_MUTED,
            size=11,
        )

    y_lo, y_hi = _compute_ylim(all_pcts, [0.0], margin=0.16)
    axis.set_ylim(y_lo, y_hi)
    axis.yaxis.set_major_locator(MaxNLocator(nbins=5))
    axis.yaxis.set_major_formatter(FuncFormatter(lambda v, _pos: f"{v:+.1f}%"))
    axis.set_ylabel("Change (%)", color=_MUTED, fontsize=9.5)
    _style_axis(axis, timezone, axis_start, axis_end)

    coverage = "Partial coverage · " if data["partial"] else ""
    figure.text(
        0.11,
        0.05,
        f"{coverage}Times: {data['timezone']} · Source: gold-api.com · "
        f"Line breaks mark gaps over {data['gap_seconds'] // 60} min",
        color=_MUTED,
        size=8,
    )
    output = BytesIO()
    canvas.print_png(output)
    return output.getvalue()


def _render_ratio(data: dict) -> bytes:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FuncFormatter, MaxNLocator

    timezone = ZoneInfo(data["timezone"])
    generated = datetime.fromisoformat(data["generated_at"])
    points = data["points"]

    figure = Figure(figsize=(10, 5.5), dpi=140, facecolor=_BG)
    canvas = FigureCanvasAgg(figure)
    figure.subplots_adjust(left=0.11, right=0.955, top=0.77, bottom=0.185)
    axis = figure.add_subplot(1, 1, 1, facecolor=_PANEL)

    figure.text(
        0.11,
        0.925,
        f"GOLD / SILVER RATIO  ·  {data['period_label'].upper()}",
        color=_FG,
        size=15,
        weight="bold",
    )
    if data["current_ratio"] is not None:
        figure.text(
            0.11,
            0.865,
            f"{Decimal(data['current_ratio']):.2f}x  (oz silver per oz gold)",
            color=_RATIO_COLOR,
            size=13.5,
            weight="bold",
        )
    if data["change_percent"] is not None:
        pct = Decimal(data["change_percent"])
        figure.text(
            0.955,
            0.87,
            format_percent(pct),
            color=_POSITIVE if pct >= 0 else _NEGATIVE,
            size=12.5,
            weight="bold",
            ha="right",
        )

    if points:
        first_t = datetime.fromisoformat(points[0]["time"])
        last_t = datetime.fromisoformat(points[-1]["time"])
        subtitle = (
            f"Low {Decimal(data['low_ratio']):.2f}x · High {Decimal(data['high_ratio']):.2f}x · "
            f"Avg {Decimal(data['avg_ratio']):.2f}x · {data['point_count']:,} paired obs · "
            f"{first_t.astimezone(timezone):%b %-d} to {last_t.astimezone(timezone):%b %-d %Z}"
        )
        axis_start = min(first_t, generated - timedelta(hours=1))
    else:
        subtitle = "No paired Gold/Silver observations in this window yet"
        axis_start = generated - timedelta(hours=1)
    figure.text(0.11, 0.818, subtitle, color=_MUTED, size=8.8)

    right_pad = max(timedelta(minutes=5), (generated - axis_start) * 0.028)
    axis_end = generated + right_pad

    vals = [float(Decimal(p["ratio"])) for p in points]
    y_lo, y_hi = _compute_ylim(vals, [], margin=0.16)

    for segment in _segments(points, data["gap_seconds"]):
        times = [datetime.fromisoformat(p["time"]) for p in segment]
        seg_vals = [float(Decimal(p["ratio"])) for p in segment]
        axis.plot(times, seg_vals, color=_RATIO_COLOR, linewidth=2.0, zorder=3)
        if len(segment) >= 2:
            axis.fill_between(times, seg_vals, y_lo, color=_RATIO_COLOR, alpha=0.10, zorder=2)

    if len(points) >= 2:
        avg_v = float(Decimal(data["avg_ratio"]))
        axis.axhline(avg_v, color=_MUTED, linewidth=1.0, linestyle="--", alpha=0.6, zorder=2)
        axis.text(
            0.99,
            avg_v,
            f"Avg {avg_v:.2f}x",
            transform=axis.get_yaxis_transform(),
            ha="right",
            va="bottom",
            color=_MUTED,
            size=8.2,
            bbox={"facecolor": _PANEL, "edgecolor": "none", "alpha": 0.72, "pad": 1.2},
        )
        last_t = datetime.fromisoformat(points[-1]["time"])
        last_v = float(Decimal(points[-1]["ratio"]))
        axis.scatter(
            [last_t], [last_v], color=_RATIO_COLOR, s=38, zorder=5, edgecolors=_BG, linewidths=1.0
        )
    else:
        axis.text(
            0.5,
            0.5,
            "Collecting paired Gold & Silver history",
            transform=axis.transAxes,
            ha="center",
            color=_MUTED,
            size=11,
        )

    axis.set_ylim(y_lo, y_hi)
    axis.yaxis.set_major_locator(MaxNLocator(nbins=5))
    axis.yaxis.set_major_formatter(FuncFormatter(lambda v, _pos: f"{v:.1f}x"))
    axis.set_ylabel("XAU / XAG Ratio", color=_MUTED, fontsize=9.5)
    _style_axis(axis, timezone, axis_start, axis_end)

    figure.text(
        0.11,
        0.05,
        f"Times: {data['timezone']} · Higher ratio = gold pricier relative to silver · "
        f"Line breaks mark gaps over {data['gap_seconds'] // 60} min",
        color=_MUTED,
        size=8,
    )
    output = BytesIO()
    canvas.print_png(output)
    return output.getvalue()


def _render_alert(
    asset: Asset,
    price: Decimal,
    threshold: Decimal | None,
    direction: str,
    points: list[Quote],
    *,
    timezone_name: str,
    gap_seconds: int,
    title_detail: str = "",
    baseline: Quote | None = None,
) -> bytes:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FuncFormatter, MaxNLocator

    timezone = ZoneInfo(timezone_name)
    color = _ASSET_COLORS[asset.value]
    accent = _POSITIVE if direction in ("above", "up") else _NEGATIVE

    figure = Figure(figsize=(8.6, 4.3), dpi=130, facecolor=_BG)
    canvas = FigureCanvasAgg(figure)
    figure.subplots_adjust(left=0.14, right=0.955, top=0.77, bottom=0.19)
    axis = figure.add_subplot(1, 1, 1, facecolor=_PANEL)

    header = f"{asset.value.upper()} ALERT TRIGGERED"
    figure.text(0.14, 0.915, header, color=accent, size=13.5, weight="bold", parse_math=False)
    sub = f"Observed: {format_money(price)} / {asset.unit}"
    if title_detail:
        sub += f"  ·  {title_detail}"
    figure.text(0.14, 0.845, sub, color=_FG, size=10.5, parse_math=False)

    serialized = [{"time": p.updated_at.isoformat(), "price": str(p.price)} for p in points]
    prices = [float(p.price) for p in points]
    extras = [float(price)]
    if threshold is not None:
        extras.append(float(threshold))
    if baseline is not None:
        extras.append(float(baseline.price))
    y_lo, y_hi = _compute_ylim(prices, extras, margin=0.18)

    for segment in _segments(serialized, gap_seconds):
        times = [datetime.fromisoformat(p["time"]) for p in segment]
        vals = [float(Decimal(p["price"])) for p in segment]
        axis.plot(times, vals, color=color, linewidth=1.9, zorder=3)
        if len(segment) >= 2:
            axis.fill_between(times, vals, y_lo, color=color, alpha=0.10, zorder=2)

    if threshold is not None:
        t_val = float(threshold)
        axis.axhline(t_val, color=accent, linewidth=1.3, linestyle="--", alpha=0.85, zorder=4)
        axis.text(
            0.99,
            t_val,
            f"Target {direction} {format_money(threshold)}",
            transform=axis.get_yaxis_transform(),
            ha="right",
            va="bottom",
            color=accent,
            size=8.5,
            weight="bold",
            parse_math=False,
            bbox={"facecolor": _PANEL, "edgecolor": "none", "alpha": 0.78, "pad": 1.4},
        )
    elif baseline is not None:
        b_val = float(baseline.price)
        axis.axhline(b_val, color=_MUTED, linewidth=1.1, linestyle="--", alpha=0.75, zorder=4)
        axis.scatter([baseline.updated_at], [b_val], color=_MUTED, s=36, zorder=5)
        axis.text(
            0.015,
            b_val,
            f"Baseline {format_money(baseline.price)}",
            transform=axis.get_yaxis_transform(),
            ha="left",
            va="bottom",
            color=_MUTED,
            size=8.2,
            parse_math=False,
            bbox={"facecolor": _PANEL, "edgecolor": "none", "alpha": 0.78, "pad": 1.2},
        )

    if points:
        last_t = points[-1].updated_at
        axis.scatter(
            [last_t], [float(price)], color=accent, s=55, zorder=6, edgecolors=_FG, linewidths=1.1
        )
        axis_start = min(points[0].updated_at, last_t - timedelta(hours=1))
        right_pad = max(timedelta(minutes=5), (last_t - axis_start) * 0.04)
        axis_end = last_t + right_pad
        _style_axis(axis, timezone, axis_start, axis_end)

    axis.set_ylim(y_lo, y_hi)
    axis.yaxis.set_major_locator(MaxNLocator(nbins=4))
    axis.yaxis.set_major_formatter(
        FuncFormatter(_usd_tick_formatter(y_hi - y_lo, max(abs(y_hi), abs(y_lo))))
    )
    axis.set_ylabel(f"USD / {asset.unit}", color=_MUTED, fontsize=9)
    figure.text(
        0.14,
        0.05,
        f"Times: {timezone_name} · Source: gold-api.com",
        color=_MUTED,
        size=8,
    )
    output = BytesIO()
    canvas.print_png(output)
    return output.getvalue()
