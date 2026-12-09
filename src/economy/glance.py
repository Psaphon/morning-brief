"""Economy at a glance: indicators, directions, sparklines and the read. Pure functions.

Input is the stored observations (``Database.economy_observations``), the config
(``config/economy.toml``) and today's date. No model is called: the read is 2 or 3
sentences from fixed templates, each chosen by the computed direction.

Rules:
- Treasury yields change in percentage points; the dollar and gasoline in percent.
  A change compares the latest observation with the one nearest to 7 and 30 days
  before it, within 4 days; with none in reach there is no change figure.
- Inflation (12-month change of the unadjusted CPI, stored as ``cpi_12m``) and
  unemployment show their level
  and the previous month's, every day, marked "new" for 3 days after a new month
  first arrives.
- A direction is up, down or flat; flat when the change is within the series' band.
- An indicator whose latest observation is older than its frequency's limit is left
  out; the block is hidden with fewer than 2 indicators.
"""

from __future__ import annotations

import calendar
import logging
from datetime import date, timedelta
from typing import Any

from .sources import EconomyConfig

logger = logging.getLogger(__name__)

MIN_INDICATORS = 2
NEW_FOR_DAYS = 3
COMPARE_WITHIN_DAYS = 4
WINDOWS = {"week": 7, "month": 30}
DAILY_SPARK_DAYS = 30
SPARK_POINTS = 12
SPARK_MIN_POINTS = 5
SPARK_W, SPARK_H, SPARK_PAD = 100.0, 24.0, 2.0
INFLATION_SA_SERIES = "CUSR0000SA0"

SOURCE_LINE = (
    "Sources: U.S. Department of the Treasury (daily Treasury par yield curve), "
    "Federal Reserve Board (H.10 broad dollar index), U.S. Energy Information "
    "Administration (weekly retail gasoline prices), U.S. Bureau of Labor Statistics "
    "(consumer price index, unemployment rate). Public-domain U.S. government data."
)

ARROWS = {"up": "▲", "down": "▼", "flat": "→"}


# --- small helpers -----------------------------------------------------------------


def _d(iso: str) -> date:
    return date.fromisoformat(iso)


def _short(d: date) -> str:
    return f"{d:%b} {d.day}"


def _month(d: date) -> str:
    return f"{d:%B %Y}"


def _month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _prev_month(d: date) -> date:
    return (d.replace(day=1) - timedelta(days=1)).replace(day=1)


def direction(change: float | None, band: float) -> str | None:
    """up / down / flat, or None without a change. Flat when |change| < band."""
    if change is None:
        return None
    if abs(change) < band - 1e-9:
        return "flat"
    return "up" if change > 0 else "down"


def nearest(points: list[tuple[date, float]], target: date) -> tuple[date, float] | None:
    """The observation nearest *target* within 4 days (the earlier one on a tie)."""
    best = None
    for d, v in points:
        gap = abs((d - target).days)
        if gap <= COMPARE_WITHIN_DAYS and (best is None or gap < best[0]):
            best = (gap, d, v)
    return (best[1], best[2]) if best else None


def change_between(latest: float, earlier: float, unit: str) -> float | None:
    """Points (rounded to 0.01) or percent (rounded to 0.1)."""
    if unit == "points":
        return round(latest - earlier, 2)
    if earlier == 0:
        return None
    return round((latest / earlier - 1) * 100, 1)


def format_change(change: float | None, unit: str, decimals: int = 2) -> str:
    """Points to *decimals* places (1 for monthly figures published to one), percent to 1."""
    if change is None:
        return "—"
    if unit == "points":
        return f"{change:+.{decimals}f} pts"
    return f"{change:+.1f}%"


def stale_after(frequency: str, obs_day: date) -> date:
    """The day an observation's age is counted from (month end for monthly series)."""
    return _month_end(obs_day) if frequency == "monthly" else obs_day


def is_new(rows: list[dict[str, Any]], obs_iso: str, today: date) -> bool:
    """True for 3 days after *obs_iso* first arrived, unless it came in the series'
    first load (then every stored row arrived the same day and nothing is new)."""
    row = next((r for r in rows if r["date"] == obs_iso), None)
    if row is None:
        return False
    first = _d(row["first_seen"])
    if not 0 <= (today - first).days < NEW_FOR_DAYS:
        return False
    return any(_d(r["first_seen"]) < first for r in rows)


def sparkline(values: list[float], label: str) -> dict[str, Any] | None:
    """Geometry for an inline SVG sparkline, or None with fewer than 5 points."""
    if len(values) < SPARK_MIN_POINTS:
        return None
    lo, hi = min(values), max(values)
    span = hi - lo or 1.0
    step = (SPARK_W - 2 * SPARK_PAD) / (len(values) - 1)
    coords = [
        (
            round(SPARK_PAD + i * step, 2),
            round(SPARK_H - SPARK_PAD - (v - lo) / span * (SPARK_H - 2 * SPARK_PAD), 2),
        )
        for i, v in enumerate(values)
    ]
    return {
        "width": int(SPARK_W),
        "height": int(SPARK_H),
        "points": " ".join(f"{x},{y}" for x, y in coords),
        "end_x": coords[-1][0],
        "end_y": coords[-1][1],
        "label": label,
    }


# --- indicators --------------------------------------------------------------------


def _value_label(kind: str, value: float) -> str:
    if kind == "rate":
        return f"{value:.2f}%"
    if kind == "price":
        return f"${value:.2f}"
    if kind == "index":
        return f"{value:.2f}"
    return f"{value:.1f}%"


def _base(key: str, ind: dict[str, Any], frequency: str) -> dict[str, Any]:
    return {
        "key": key,
        "label": ind["label"],
        "kind": ind["kind"],
        "frequency": frequency,
        "change_unit": ind["change_unit"],
        "flat_band": ind["flat_band"],
        "is_new": False,
        "week_change": None,
        "month_change": None,
        "previous": None,
        "sparkline": None,
    }


def _periodic(
    key: str, ind: dict[str, Any], frequency: str, rows: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """A daily or weekly indicator (Treasury yields, dollar, gasoline)."""
    points = [(_d(r["date"]), r["value"]) for r in rows]
    if not points:
        return None
    latest_day, latest = points[-1]
    out = _base(key, ind, frequency)
    unit = ind["change_unit"]
    for window, days in WINDOWS.items():
        prior = nearest(points[:-1], latest_day - timedelta(days=days))
        if prior is not None:
            out[f"{window}_change"] = change_between(latest, prior[1], unit)
    window = "month" if out["month_change"] is not None else "week"
    change = out[f"{window}_change"]
    if frequency == "daily":
        spark = [v for d, v in points if (latest_day - d).days <= DAILY_SPARK_DAYS]
        span = "last 30 days"
        date_label = _short(latest_day)
    else:
        spark = [v for _, v in points[-SPARK_POINTS:]]
        span = f"last {min(len(spark), SPARK_POINTS)} weeks"
        date_label = f"week of {_short(latest_day)}"
    value_label = _value_label(ind["kind"], latest)
    out.update(
        date=latest_day.isoformat(),
        date_label=date_label,
        value=latest,
        value_label=value_label,
        change=change,
        change_window=window if change is not None else None,
        direction=direction(change, ind["flat_band"]),
        sparkline=sparkline(
            spark,
            f"{ind['label']}, {span}: from {_value_label(ind['kind'], spark[0])} to {value_label}",
        )
        if spark
        else None,
    )
    return out


def _monthly(
    key: str,
    ind: dict[str, Any],
    rows: list[dict[str, Any]],
    today: date,
    sa_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Inflation (12-month change) or unemployment: level and the previous month."""
    points = [(_d(r["date"]), round(r["value"], 1)) for r in rows]
    if not points:
        return None
    latest_day, latest = points[-1]
    out = _base(key, ind, "monthly")
    prev_day = _prev_month(latest_day)
    prev = next((v for d, v in points if d == prev_day), None)
    change = round(latest - prev, 1) if prev is not None else None
    value_label = _value_label(ind["kind"], latest)
    spark = [v for _, v in points[-SPARK_POINTS:]]
    out.update(
        date=latest_day.isoformat(),
        date_label=_month(latest_day),
        month_name=f"{latest_day:%B}",
        value=latest,
        value_label=value_label,
        previous={"value": prev, "label": f"{prev:.1f}%", "month": f"{prev_day:%B}"}
        if prev is not None
        else None,
        change=change,
        change_window="previous month" if change is not None else None,
        direction=direction(change, ind["flat_band"]),
        is_new=is_new(rows, latest_day.isoformat(), today),
        sparkline=sparkline(
            spark,
            f"{ind['label']}, last {len(spark)} months: from "
            f"{_value_label(ind['kind'], spark[0])} to {value_label}",
        ),
    )
    if ind["kind"] == "yoy" and sa_rows:
        sa = {_d(r["date"]): r["value"] for r in sa_rows}
        now, before = sa.get(latest_day), sa.get(prev_day)
        if now and before:
            out["sa_month_change"] = round((now / before - 1) * 100, 1)
    return out


def build_indicators(
    stored: dict[str, list[dict[str, Any]]], cfg: EconomyConfig, today: date
) -> list[dict[str, Any]]:
    """Every indicator with valid, fresh data, in config order."""
    out = []
    for key, ind in cfg.indicators.items():
        spec = cfg.series[ind["series"]]
        rows = sorted(stored.get(spec.name, []), key=lambda r: r["date"])
        if spec.frequency == "monthly":
            item = _monthly(key, ind, rows, today, stored.get(INFLATION_SA_SERIES))
        else:
            item = _periodic(key, ind, spec.frequency, rows)
        if item is None:
            logger.info("Economy: %s has no data", key)
            continue
        limit = cfg.limits.get(spec.frequency, 0)
        age = (today - stale_after(spec.frequency, _d(item["date"]))).days
        if age > limit:
            logger.warning("Economy: %s is %d days old (limit %d); left out", key, age, limit)
            continue
        item["arrow"] = ARROWS.get(item["direction"] or "", "")
        places = 1 if spec.frequency == "monthly" else 2
        item["change_label"] = format_change(item["change"], item["change_unit"], places)
        item["week_label"] = format_change(item["week_change"], item["change_unit"])
        item["month_label"] = format_change(item["month_change"], item["change_unit"])
        out.append(item)
    return out


# --- the read ----------------------------------------------------------------------


def _window_phrase(item: dict[str, Any], flat: bool = False) -> str:
    window = item.get("change_window") or "month"
    return f"over the past {window}" if flat else f"in a {window}"


def _abs_points(item: dict[str, Any]) -> str:
    return f"{abs(item['change']):.2f} points"


def _abs_pct(item: dict[str, Any]) -> str:
    return f"{abs(item['change']):.1f}%"


def sentence(item: dict[str, Any]) -> str:
    """The template sentence for one indicator, chosen by its direction."""
    key, d, v = item["key"], item["direction"], item["value_label"]
    w = _window_phrase(item, flat=d == "flat")
    if key == "ten_year":
        if d == "up":
            return (
                f"Borrowing costs rose: the 10-year Treasury yields {v}, "
                f"up {_abs_points(item)} {w}."
            )
        if d == "down":
            return (
                f"Borrowing costs fell: the 10-year Treasury yields {v}, "
                f"down {_abs_points(item)} {w}."
            )
        if d == "flat":
            return f"The 10-year Treasury yield held near {v}, little changed {w}."
        return f"The 10-year Treasury yield was {v} on {item['date_label']}."
    if key == "two_year":
        if d == "up":
            return f"The 2-year Treasury yield rose to {v}, up {_abs_points(item)} {w}."
        if d == "down":
            return f"The 2-year Treasury yield fell to {v}, down {_abs_points(item)} {w}."
        if d == "flat":
            return f"The 2-year Treasury yield held near {v}, little changed {w}."
        return f"The 2-year Treasury yield was {v} on {item['date_label']}."
    if key == "dollar":
        if d == "up":
            return f"The dollar strengthened: the broad dollar index rose {_abs_pct(item)} {w}."
        if d == "down":
            return f"The dollar weakened: the broad dollar index fell {_abs_pct(item)} {w}."
        if d == "flat":
            return f"The dollar was little changed {w}, with the broad index at {v}."
        return f"The broad dollar index was {v} on {item['date_label']}."
    if key == "gasoline":
        if d == "up":
            return (
                f"Gasoline got more expensive: regular averaged {v} a gallon, "
                f"up {_abs_pct(item)} {w}."
            )
        if d == "down":
            return (
                f"Gasoline got cheaper: regular averaged {v} a gallon, down {_abs_pct(item)} {w}."
            )
        if d == "flat":
            return f"Gasoline held near {v} a gallon, little changed {w}."
        return f"Regular gasoline averaged {v} a gallon in the {item['date_label']}."
    if key in ("inflation", "unemployment"):
        what = "the 12-month inflation rate" if key == "inflation" else "the unemployment rate"
        prefix = ""
        if item["is_new"]:
            prefix = "New inflation figures: " if key == "inflation" else "New jobs figures: "
        month, prev = item["month_name"], item["previous"]
        if d == "up":
            body = f"{what} rose to {v} in {month}, up from {prev['label']} in {prev['month']}."
        elif d == "down":
            body = f"{what} fell to {v} in {month}, down from {prev['label']} in {prev['month']}."
        elif d == "flat":
            body = (
                f"{what} was {v} in {month}, little changed from {prev['label']} "
                f"in {prev['month']}."
            )
        else:
            body = f"{what} was {v} in {month}."
        text = prefix + body
        return text[0].upper() + text[1:]
    return f"The {item['label'].lower()} was {v} on {item['date_label']}."


EVERYDAY = {
    # Only meanings that always hold, and only as a tendency.
    ("ten_year", "up"): "A higher Treasury yield tends to push mortgage rates up.",
    ("ten_year", "down"): "A lower Treasury yield tends to pull mortgage rates down.",
}

QUIET = "A quiet week: none of these measures moved much in the past seven days."


def _strength(item: dict[str, Any]) -> float:
    band = item["flat_band"] or 1.0
    return abs(item["change"] or 0.0) / band


def build_read(indicators: list[dict[str, Any]]) -> list[str]:
    """2 or 3 sentences: new releases first, then the largest move against its band.

    A week with no 1-week move outside any band and no new release opens by saying so.
    """
    out: list[str] = []
    used: set[str] = set()

    def add(item: dict[str, Any], with_everyday: bool = False) -> None:
        if len(out) >= 3 or item["key"] in used:
            return
        out.append(sentence(item))
        used.add(item["key"])
        extra = EVERYDAY.get((item["key"], item["direction"]))
        if with_everyday and extra and len(out) < 3:
            out.append(extra)

    for item in indicators:
        if item["is_new"]:
            add(item)
    periodic = [i for i in indicators if i["frequency"] != "monthly"]
    weekly_moves = [
        i for i in periodic if direction(i["week_change"], i["flat_band"]) in ("up", "down")
    ]
    measured = [i for i in periodic if i["week_change"] is not None]
    if not out and measured and not weekly_moves:
        out.append(QUIET)
    moves = sorted(
        (i for i in periodic if i["direction"] in ("up", "down")),
        key=_strength,
        reverse=True,
    )
    ten_year = next((i["direction"] for i in moves if i["key"] == "ten_year"), None)
    for item in moves:
        if item["key"] == "two_year" and item["direction"] == ten_year:
            continue  # the 10-year says the same and is the one tied to mortgages
        add(item, with_everyday=True)
    for item in indicators:  # top up to 2 with level sentences
        if len(out) >= 2:
            break
        add(item)
    return out[:3]


def build_glance(
    stored: dict[str, list[dict[str, Any]]], cfg: EconomyConfig, today: date
) -> dict[str, Any] | None:
    """The block for the page and terminal, or None when fewer than 2 indicators."""
    indicators = build_indicators(stored, cfg, today)
    if len(indicators) < MIN_INDICATORS:
        logger.info("Economy: %d indicator(s) with data; block hidden", len(indicators))
        return None
    return {"indicators": indicators, "read": build_read(indicators), "source": SOURCE_LINE}
