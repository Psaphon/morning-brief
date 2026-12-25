"""Filings-lane artifact emitter: ``signals-filings.json`` for atrade (SIGNAL-SCHEMA §12).

Each stored 8-K yields zero or more records: ``earnings`` (item 2.02 with extracted facts),
``guidance`` (7.01/8.01 without 2.02, with a verified guidance range) and, from the item
numbers alone, ``agreement``, ``acquisition`` and ``exec_change``. EDGAR only for now, so
every record has ``origin = "edgar"``, an accession and ``wire_id = null``.

Rules this module protects:
  - ``knowable_at`` is the filing's EDGAR acceptance time, never fetch, run or emit time (§12.5).
  - No free text: only enums, numbers, booleans, timestamps, dates, tickers and IDs (§12.6).
  - The whole document is validated against the committed JSON schema before it is written;
    on failure nothing is written.
  - The file is written atomically: .tmp, fsync, os.replace (§12.2).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from ..config import Config
from ..db import Database
from ..processors.filing_events import event_types, is_guidance_candidate
from ..timeutil import parse_timestamp, to_utc_z
from .signals import TickerMap

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.1.0"
FILENAME = "signals-filings.json"
SCHEMA_PATH = (
    Path(__file__).resolve().parents[2] / "docs" / "schemas" / "signals-filings.schema.json"
)
COMPONENT_KEYS = ("eps_yoy", "rev_yoy", "rev_accel", "guidance_change")
EVENT_NAMES = ("earnings", "guidance", "agreement", "acquisition", "exec_change")


def parse_model_cutoff(raw: str | None) -> datetime | None:
    """Parse FILINGS_MODEL_CUTOFF (ISO date or datetime) to an aware UTC datetime.

    A bare date means 00:00 UTC that day. Returns None when unset or unparseable.
    """
    value = (raw or "").strip()
    if not value:
        return None
    try:
        if len(value) == 10:
            return datetime.combine(date.fromisoformat(value), datetime.min.time(), timezone.utc)
    except ValueError:
        pass
    parsed = parse_timestamp(value)
    if parsed is None:
        logger.warning("FILINGS_MODEL_CUTOFF %r is not an ISO date; treating it as unset", value)
    return parsed


def _components(row: Any) -> dict[str, float | int | None]:
    """The four stored components; NULL columns stay null. guidance_change is an int."""
    out: dict[str, float | int | None] = {}
    for key in COMPONENT_KEYS:
        value = row[key]
        out[key] = (
            None if value is None else (int(value) if key == "guidance_change" else float(value))
        )
    return out


def _record(
    row: sqlite3.Row,
    event: str,
    knowable: datetime,
    cutoff: datetime | None,
    *,
    direction: float | None = None,
    direction_n: int = 0,
    components: dict[str, float | int | None] | None = None,
) -> dict[str, Any]:
    """One §12.4 record; the defaults are those of an event with no direction."""
    return {
        "ticker": row["ticker"],
        "cik": row["cik"],
        "event": event,
        "origin": "edgar",
        "accession": row["accession"],
        "wire_id": None,
        "knowable_at": to_utc_z(knowable),
        # Not extracted yet; the schema allows null for period_end.
        "period_end": None,
        "direction": None if direction_n == 0 or direction is None else float(direction),
        "direction_n": direction_n,
        "components": dict.fromkeys(COMPONENT_KEYS) if components is None else components,
        "in_model_window": True if cutoff is None else knowable < cutoff,
    }


def build_events(
    db: Database,
    ticker_map: TickerMap,
    config: Config,
    now: datetime,
    *,
    windowed: bool = True,
) -> list[dict[str, Any]]:
    """Event records for every stored filing inside the emit window.

    ``earnings`` and ``guidance`` need a facts row; the item-only events do not.
    ``windowed=False`` drops the emit-day window (the history file wants every stored event);
    nothing later than *now* is ever included.
    """
    cutoff = parse_model_cutoff(config.filings_model_cutoff)
    if cutoff is None:
        logger.warning(
            "FILINGS_MODEL_CUTOFF is not set; every filings record is emitted with "
            "in_model_window=true (the model may have seen the outcome)"
        )
    window_start = now - timedelta(days=config.filings_emit_days) if windowed else None

    rows = db.conn.execute(
        """SELECT f.accession, f.cik, f.ticker, f.items, f.accepted_at, f.fetched_at,
                  ff.accession AS facts_accession,
                  ff.direction, ff.direction_n, ff.status,
                  ff.eps_diluted_current, ff.revenue_current,
                  ff.guidance_low, ff.guidance_high,
                  ff.eps_yoy, ff.rev_yoy, ff.rev_accel, ff.guidance_change
           FROM filings f LEFT JOIN filing_facts ff ON ff.accession = f.accession
           ORDER BY f.accepted_at, f.ticker, f.accession"""
    ).fetchall()

    events: list[dict[str, Any]] = []
    not_earnings = 0
    guidance_with_figures = 0
    for row in rows:
        items = str(row["items"])
        has_facts = row["facts_accession"] is not None
        earnings = has_facts and "2.02" in items.split(",")
        guidance = (
            has_facts
            and is_guidance_candidate(items)
            and row["status"] != "failed"
            and row["guidance_low"] is not None
            and row["guidance_high"] is not None
        )
        item_events = event_types(items)
        if not (earnings or guidance or item_events):
            continue

        entry = ticker_map.tickers.get(row["ticker"])
        if entry is None or entry.asset_class != "stock":
            logger.warning("Skipping %s: ticker is not a stock in the universe", row["accession"])
            continue
        knowable = parse_timestamp(row["accepted_at"])
        if knowable is None:
            logger.error(
                "Skipping %s: unparseable accepted_at %r", row["accession"], row["accepted_at"]
            )
            continue
        fetched = parse_timestamp(row["fetched_at"])
        if fetched is not None and knowable > fetched:
            logger.error("Skipping %s: accepted_at is later than fetch time", row["accession"])
            continue
        if (window_start is not None and knowable < window_start) or knowable > now:
            continue

        no_figures = row["eps_diluted_current"] is None and row["revenue_current"] is None
        if earnings:
            if row["status"] != "failed" and no_figures:
                # Item 2.02 also covers non-earnings results, e.g. quarterly production and
                # delivery reports. The model read the release and found no current EPS or
                # revenue, so it is not an earnings event. A failed extraction is still
                # emitted: there it is unknown what the filing held.
                not_earnings += 1
            else:
                events.append(
                    _record(
                        row,
                        "earnings",
                        knowable,
                        cutoff,
                        direction=row["direction"],
                        direction_n=int(row["direction_n"] or 0),
                        components=_components(row),
                    )
                )
        if guidance:
            if not no_figures:
                # A release with current results is not a standalone guidance update.
                guidance_with_figures += 1
            else:
                components = dict.fromkeys(COMPONENT_KEYS)
                components["guidance_change"] = _components(row)["guidance_change"]
                events.append(
                    _record(
                        row,
                        "guidance",
                        knowable,
                        cutoff,
                        direction=row["direction"],
                        direction_n=int(row["direction_n"] or 0),
                        components=components,
                    )
                )
        events.extend(_record(row, event, knowable, cutoff) for event in item_events)

    events.sort(key=lambda e: (e["knowable_at"], e["ticker"], e["event"]))
    if not_earnings:
        logger.info("Skipped %d item 2.02 filing(s) with no earnings figures", not_earnings)
    if guidance_with_figures:
        logger.info(
            "Skipped %d guidance candidate(s) that also report current EPS or revenue",
            guidance_with_figures,
        )
    counts = Counter(e["event"] for e in events)
    logger.info("Filings events: %s", ", ".join(f"{name}={counts[name]}" for name in EVENT_NAMES))
    return events


def emit_filings_signals(
    db: Database,
    signals_dir: Path,
    ticker_map: TickerMap,
    config: Config,
    now: datetime | None = None,
) -> Path | None:
    """Write ``signals_dir/signals-filings.json``; returns its path, or None if not written.

    Validation or I/O failures are logged at ERROR and write nothing (never raises for them).
    """
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    document = {
        "schema_version": SCHEMA_VERSION,
        "emitted_at": to_utc_z(now),
        "universe_ref": ticker_map.universe_ref,
        "lane": "filings",
        "events": build_events(db, ticker_map, config, now),
    }

    try:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        errors = sorted(
            Draft202012Validator(schema).iter_errors(document), key=lambda e: list(e.path)
        )
    except (OSError, ValueError) as exc:
        logger.error("Cannot load filings schema %s: %s; nothing written", SCHEMA_PATH, exc)
        return None
    if errors:
        for err in errors[:5]:
            logger.error(
                "signals-filings.json failed schema validation at %s: %s",
                "/".join(str(p) for p in err.path) or "<root>",
                err.message,
            )
        logger.error("Filings signals not written (%d validation error(s))", len(errors))
        return None

    target = signals_dir / FILENAME
    tmp = signals_dir / f"{FILENAME}.tmp"
    payload = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    try:
        signals_dir.mkdir(parents=True, exist_ok=True)
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except OSError as exc:
        logger.error("Failed to write %s: %s", target, exc)
        return None

    logger.info("Emitted %d filings event(s) to %s", len(document["events"]), target)
    return target
