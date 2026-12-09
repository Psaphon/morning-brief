"""Fetchers for the economy block: U.S. Treasury, Federal Reserve H.10, EIA and BLS.

All four answer without a key and publish public-domain data. Each fetcher is
independent and never raises: a failed request, a changed format or an implausible
value drops only the series concerned, with a warning, and the caller falls back to
the stored value while it is fresh enough.

Every request is guarded the same way (:func:`get_limited`): 20 s, 2 MB, https only,
and redirects are followed by hand and only to the same host. Parsing is strict and
by name (a CSV column header, a BLS series id, the "U.S." row of the regular gasoline
table), never by position. Regular expressions on fetched text are linear.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx

logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "config" / "economy.toml"

TIMEOUT_S = 20.0
MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 5

TREASURY_HOST = "home.treasury.gov"
FED_HOST = "www.federalreserve.gov"
EIA_HOST = "www.eia.gov"
BLS_HOST = "api.bls.gov"

FED_H10_URL = (
    "https://www.federalreserve.gov/datadownload/Output.aspx?rel=H10"
    "&series=122e3bcb627e8e53f1bf72a1a09cfb81&lastobs=40&from=&to=&filetype=csv"
    "&label=include&layout=seriescolumn"
)
EIA_GAS_URL = "https://www.eia.gov/petroleum/gasdiesel/includes/gas_diesel_rss.xml"
BLS_URL = "https://api.bls.gov/publicAPI/v2/timeseries/data/{series}"

# Days into January (and early February) during which the previous year's Treasury
# file is fetched too, so the 1-month change has a comparison point.
TREASURY_PREVIOUS_YEAR_DAYS = 45

# Linear: no nested or overlapping quantifiers.
_TAG_RE = re.compile(r"<[^<>]*>")


class SourceError(Exception):
    """A source answered with something we refuse to use."""


@dataclass
class SeriesSpec:
    name: str
    source: str
    frequency: str
    min: float
    max: float
    column: str = ""
    derived_from: str = ""


@dataclass
class EconomyConfig:
    series: dict[str, SeriesSpec]
    indicators: dict[str, dict[str, Any]]
    limits: dict[str, int]


def load_economy_config(path: Path = CONFIG_PATH) -> EconomyConfig:
    """Read ``config/economy.toml``. Raises OSError / ValueError / KeyError if unusable."""
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    series = {
        name: SeriesSpec(
            name=name,
            source=str(s["source"]),
            frequency=str(s["frequency"]),
            min=float(s["min"]),
            max=float(s["max"]),
            column=str(s.get("column", "")),
            derived_from=str(s.get("from", "")),
        )
        for name, s in raw["series"].items()
    }
    for spec in series.values():
        if spec.source == "derived" and spec.derived_from not in series:
            raise ValueError(f"series {spec.name} is derived from unknown {spec.derived_from}")
    indicators = {k: dict(v) for k, v in raw["indicators"].items()}
    for key, ind in indicators.items():
        if ind["series"] not in series:
            raise ValueError(f"indicator {key} names unknown series {ind['series']}")
        if ind["change_unit"] not in ("points", "percent"):
            raise ValueError(f"indicator {key}: change_unit must be points or percent")
        ind["flat_band"] = float(ind["flat_band"])
    limits = {k: int(v) for k, v in raw["limits"].items()}
    return EconomyConfig(series=series, indicators=indicators, limits=limits)


Observations = dict[str, list[tuple[str, float]]]


@dataclass
class FetchResult:
    """Observations per series fetched today, plus the series that failed."""

    observations: Observations = field(default_factory=dict)
    failed: list[str] = field(default_factory=list)

    def merge(self, other: FetchResult) -> None:
        self.observations.update(other.observations)
        self.failed.extend(other.failed)


# --- guarded HTTP ------------------------------------------------------------------


def _check_url(url: str, host: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or (parts.hostname or "").lower() != host:
        raise SourceError(f"refusing {parts.scheme}://{parts.hostname} (expected https://{host})")


async def get_limited(client: httpx.AsyncClient, url: str, host: str) -> bytes:
    """GET *url*; https and *host* only, redirects included; at most 2 MB in 20 s."""
    for _ in range(MAX_REDIRECTS + 1):
        _check_url(url, host)
        async with client.stream("GET", url, timeout=TIMEOUT_S, follow_redirects=False) as resp:
            if resp.is_redirect:
                location = resp.headers.get("location", "")
                if not location:
                    raise SourceError("redirect without a location")
                url = urljoin(url, location)
                continue
            if resp.status_code != 200:
                raise SourceError(f"HTTP {resp.status_code}")
            declared = resp.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > MAX_BYTES:
                raise SourceError(f"reply of {declared} bytes is over {MAX_BYTES}")
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise SourceError(f"reply is over {MAX_BYTES} bytes")
            return bytes(body)
    raise SourceError("too many redirects")


def _text(body: bytes, encoding: str = "utf-8") -> str:
    text = body.decode(encoding, errors="replace").lstrip("﻿")
    head = text.lstrip()[:200].lower()
    if head.startswith("<!doctype html") or head.startswith("<html"):
        raise SourceError("an HTML page, not data")
    return text


def _number(cell: str | None) -> float | None:
    """A numeric cell, or None for empty / ND / '-' / anything else non-numeric."""
    s = (cell or "").strip()
    if not s:
        return None
    try:
        value = float(s)
    except ValueError:
        return None
    return value if value == value and abs(value) != float("inf") else None


def check_plausible(spec: SeriesSpec, points: list[tuple[str, float]]) -> None:
    """Raise SourceError if any value lies outside the series' configured range."""
    for day, value in points:
        if not spec.min <= value <= spec.max:
            raise SourceError(f"{spec.name} {value} on {day} is outside [{spec.min}, {spec.max}]")


# --- parsers (pure) ----------------------------------------------------------------


def parse_treasury_csv(text: str, columns: list[str]) -> dict[str, list[tuple[str, float]]]:
    """Treasury daily yield-curve CSV -> {column: [(YYYY-MM-DD, value), ...]}.

    Header ``Date,"1 Mo",...``; dates MM/DD/YYYY, newest first. Every requested
    column must be present by name. Empty cells are skipped.
    """
    reader = csv.DictReader(io.StringIO(text))
    header = [h.strip() for h in reader.fieldnames or []]
    if "Date" not in header:
        raise SourceError("Treasury CSV has no Date column")
    missing = [c for c in columns if c not in header]
    if missing:
        raise SourceError(f"Treasury CSV lacks column(s) {missing}")
    reader.fieldnames = header
    out: dict[str, list[tuple[str, float]]] = {c: [] for c in columns}
    for row in reader:
        try:
            day = datetime.strptime((row.get("Date") or "").strip(), "%m/%d/%Y").date()
        except ValueError as exc:
            raise SourceError(f"Treasury CSV date {row.get('Date')!r}") from exc
        for c in columns:
            value = _number(row.get(c))
            if value is not None:
                out[c].append((day.isoformat(), value))
    return out


def parse_fed_h10_csv(text: str, column: str) -> list[tuple[str, float]]:
    """Fed H.10 CSV: label rows, then a ``Time Period`` header naming the series."""
    rows = list(csv.reader(io.StringIO(text)))
    for i, row in enumerate(rows):
        if row and row[0].strip() == "Time Period":
            header = [h.strip() for h in row]
            break
    else:
        raise SourceError("H.10 CSV has no 'Time Period' header row")
    if column not in header:
        raise SourceError(f"H.10 CSV lacks column {column}")
    idx = header.index(column)
    out = []
    for row in rows[i + 1 :]:
        if not row or not row[0].strip():
            continue
        try:
            day = date.fromisoformat(row[0].strip())
        except ValueError as exc:
            raise SourceError(f"H.10 date {row[0]!r}") from exc
        value = _number(row[idx]) if idx < len(row) else None
        if value is not None:
            out.append((day.isoformat(), value))
    return out


def _description_lines(html: str) -> list[str]:
    return [" ".join(line.split()) for line in _TAG_RE.sub("\n", html).splitlines()]


def parse_eia_gasoline(body: bytes) -> list[tuple[str, float]]:
    """EIA gas/diesel RSS -> [(YYYY-MM-DD, U.S. regular price)] for the one week given.

    The item title is ``Data For MM/DD/YY``; its description holds a "Regular
    Gasoline Retail Price" table whose ``.. U.S.`` row is the national average.
    """
    head = body[:2048].lower()
    if b"<!doctype" in head or b"<!entity" in head:
        raise SourceError("EIA reply has a DOCTYPE; not the RSS feed")
    feed = feedparser.parse(body)
    entries = [e for e in feed.entries if (e.get("title") or "").startswith("Data For ")]
    if len(entries) != 1:
        raise SourceError(f"EIA feed has {len(entries)} 'Data For' items, expected 1")
    entry = entries[0]
    try:
        day = datetime.strptime(entry["title"].removeprefix("Data For ").strip(), "%m/%d/%y")
    except ValueError as exc:
        raise SourceError(f"EIA title {entry['title']!r}") from exc
    lines = _description_lines(entry.get("description") or entry.get("summary") or "")
    in_regular = False
    for line in lines:
        if line.startswith("Regular Gasoline Retail Price"):
            in_regular = True
            continue
        if in_regular and "Diesel" in line:
            break
        if not in_regular:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[1].lstrip(".").strip() == "U.S.":
            value = _number(parts[0])
            if value is None:
                raise SourceError(f"EIA U.S. row {line!r}")
            return [(day.date().isoformat(), value)]
    raise SourceError("EIA description has no regular gasoline U.S. row")


def parse_bls(text: str, series_id: str) -> list[tuple[str, float]]:
    """BLS v2 JSON for one series -> [(YYYY-MM-01, value)]; M13 and '-' are skipped."""
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise SourceError("BLS reply is not JSON") from exc
    if not isinstance(payload, dict) or payload.get("status") != "REQUEST_SUCCEEDED":
        status = payload.get("status") if isinstance(payload, dict) else None
        message = payload.get("message") if isinstance(payload, dict) else None
        raise SourceError(f"BLS status {status!r}: {message!r}")
    series = (payload.get("Results") or {}).get("series") or []
    match = [s for s in series if isinstance(s, dict) and s.get("seriesID") == series_id]
    if len(match) != 1:
        raise SourceError(f"BLS reply does not carry series {series_id}")
    out = []
    for item in match[0].get("data") or []:
        period = str(item.get("period", ""))
        if not (len(period) == 3 and period[0] == "M" and period[1:].isdigit()):
            continue
        month = int(period[1:])
        if not 1 <= month <= 12:
            continue  # M13 is the annual average
        value = _number(str(item.get("value", "")))
        if value is None:
            continue
        try:
            day = date(int(item["year"]), month, 1)
        except (KeyError, TypeError, ValueError) as exc:
            raise SourceError(f"BLS year {item.get('year')!r}") from exc
        out.append((day.isoformat(), value))
    if not out:
        raise SourceError(f"BLS series {series_id} has no values")
    return out


def twelve_month_changes(points: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """Percent change on the same month a year earlier (0.1), for every month that has
    one. A month whose year-earlier value is missing (BLS '-') gets no figure."""
    by_month = {date.fromisoformat(d): v for d, v in points}
    out = []
    for d, v in sorted(by_month.items()):
        base = by_month.get(d.replace(year=d.year - 1))
        if base:
            out.append((d.isoformat(), round((v / base - 1) * 100, 1)))
    return out


def add_derived(result: FetchResult, specs: list[SeriesSpec]) -> None:
    """Compute derived series from series fetched today (checked like any other)."""
    for spec in specs:
        if spec.source != "derived" or spec.derived_from not in result.observations:
            continue
        _accept(result, spec, twelve_month_changes(result.observations[spec.derived_from]))


# --- fetchers (async, never raise) -------------------------------------------------


def _accept(result: FetchResult, spec: SeriesSpec, points: list[tuple[str, float]]) -> None:
    try:
        if not points:
            raise SourceError(f"{spec.name}: no values")
        check_plausible(spec, points)
    except SourceError as exc:
        logger.warning("Economy: dropping %s today: %s", spec.name, exc)
        result.failed.append(spec.name)
        return
    result.observations[spec.name] = sorted(points)


def _fail_all(result: FetchResult, specs: list[SeriesSpec], source: str, exc: object) -> None:
    logger.warning("Economy: %s failed: %s", source, exc)
    result.failed.extend(s.name for s in specs)


def treasury_url(year: int) -> str:
    return (
        "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/"
        f"daily-treasury-rates.csv/{year}/all?type=daily_treasury_yield_curve"
        f"&field_tdr_date_value={year}&page&_format=csv"
    )


def treasury_years(today: date) -> list[int]:
    """This year's file; early in the year the previous year's too."""
    years = [today.year]
    if (today - date(today.year, 1, 1)).days < TREASURY_PREVIOUS_YEAR_DAYS:
        years.append(today.year - 1)
    return years


async def fetch_treasury(
    client: httpx.AsyncClient, specs: list[SeriesSpec], today: date
) -> FetchResult:
    result = FetchResult()
    if not specs:
        return result
    columns = [s.column for s in specs]
    merged: dict[str, list[tuple[str, float]]] = {c: [] for c in columns}
    errors = []
    for year in treasury_years(today):
        try:
            text = _text(await get_limited(client, treasury_url(year), TREASURY_HOST))
            for column, points in parse_treasury_csv(text, columns).items():
                merged[column].extend(points)
        except (httpx.HTTPError, SourceError, csv.Error, UnicodeError) as exc:
            errors.append(f"{year}: {exc}")
    if len(errors) == len(treasury_years(today)):
        _fail_all(result, specs, "Treasury", "; ".join(errors))
        return result
    for err in errors:
        logger.warning("Economy: Treasury file %s", err)
    for spec in specs:
        _accept(result, spec, merged[spec.column])
    return result


async def fetch_fed_h10(client: httpx.AsyncClient, specs: list[SeriesSpec]) -> FetchResult:
    result = FetchResult()
    if not specs:
        return result
    try:
        text = _text(await get_limited(client, FED_H10_URL, FED_HOST))
        parsed = {s.name: parse_fed_h10_csv(text, s.column) for s in specs}
    except (httpx.HTTPError, SourceError, csv.Error, UnicodeError) as exc:
        _fail_all(result, specs, "Federal Reserve H.10", exc)
        return result
    for spec in specs:
        _accept(result, spec, parsed[spec.name])
    return result


async def fetch_eia_gasoline(client: httpx.AsyncClient, specs: list[SeriesSpec]) -> FetchResult:
    result = FetchResult()
    if not specs:
        return result
    try:
        points = parse_eia_gasoline(await get_limited(client, EIA_GAS_URL, EIA_HOST))
    except (httpx.HTTPError, SourceError) as exc:
        _fail_all(result, specs, "EIA gasoline", exc)
        return result
    for spec in specs:
        _accept(result, spec, points)
    return result


async def fetch_bls(client: httpx.AsyncClient, spec: SeriesSpec) -> FetchResult:
    """One BLS series. The caller enforces the once-a-day limit (keyless: 25/day)."""
    result = FetchResult()
    try:
        text = _text(await get_limited(client, BLS_URL.format(series=spec.name), BLS_HOST))
        points = parse_bls(text, spec.name)
    except (httpx.HTTPError, SourceError, UnicodeError) as exc:
        _fail_all(result, [spec], f"BLS {spec.name}", exc)
        return result
    _accept(result, spec, points)
    return result
