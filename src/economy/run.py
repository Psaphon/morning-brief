"""Pipeline glue for the economy block: fetch, store, build. Never raises.

BLS keyless use is limited to 25 requests a day, so each BLS series is requested at
most once per UTC day: the day is recorded in ``meta`` before the request, and a
same-day re-run uses the stored values.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx

from .glance import build_glance
from .sources import (
    EconomyConfig,
    FetchResult,
    add_derived,
    fetch_bls,
    fetch_eia_gasoline,
    fetch_fed_h10,
    fetch_treasury,
    load_economy_config,
)

logger = logging.getLogger(__name__)

KEEP_DAYS = 400
BLS_META_PREFIX = "economy:bls_day:"


@dataclass
class EconomyRun:
    shown: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)

    def metadata(self) -> dict[str, list[str]]:
        return {"shown": list(self.shown), "failed": sorted(set(self.failed))}


def _by_source(cfg: EconomyConfig, source: str):
    return [s for s in cfg.series.values() if s.source == source]


def _claim_bls(db, series: str, today: date) -> bool:
    """True if *series* has not been requested from BLS today; records today if so."""
    key = BLS_META_PREFIX + series
    if db.get_meta(key) == today.isoformat():
        logger.info("Economy: BLS %s already requested today; using stored values", series)
        return False
    db.set_meta(key, today.isoformat())
    return True


async def fetch_and_store(
    db, client: httpx.AsyncClient, cfg: EconomyConfig, today: date
) -> FetchResult:
    """Fetch every source concurrently and store what passed. Never raises."""
    tasks = [
        fetch_treasury(client, _by_source(cfg, "treasury"), today),
        fetch_fed_h10(client, _by_source(cfg, "fed_h10")),
        fetch_eia_gasoline(client, _by_source(cfg, "eia_gasoline")),
    ]
    tasks += [fetch_bls(client, s) for s in _by_source(cfg, "bls") if _claim_bls(db, s.name, today)]
    result = FetchResult()
    for outcome in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(outcome, FetchResult):
            result.merge(outcome)
        else:
            logger.warning("Economy fetch error: %r", outcome)
    add_derived(result, list(cfg.series.values()))
    try:
        new = db.upsert_economy_observations(result.observations, today.isoformat())
        db.prune_economy_observations(today.isoformat(), KEEP_DAYS)
        logger.info(
            "Economy: stored %d new observation(s) from %d series; %d failed",
            new,
            len(result.observations),
            len(result.failed),
        )
    except Exception:
        logger.exception("Economy: observations not stored")
    return result


def build_from_db(db, today: date, cfg: EconomyConfig | None = None) -> dict[str, Any] | None:
    """The glance from stored observations only (for the CLI). Never raises."""
    try:
        cfg = cfg or load_economy_config()
        return build_glance(db.economy_observations(), cfg, today)
    except Exception:
        logger.exception("Economy: block not built")
        return None


async def run_economy(
    db, client: httpx.AsyncClient, today: date, run: EconomyRun
) -> dict[str, Any] | None:
    """Fetch, store and build. Records shown and failed series on *run*. Never raises."""
    try:
        cfg = load_economy_config()
    except Exception:
        logger.exception("Economy: config/economy.toml unusable; block skipped")
        run.failed.append("config")
        return None
    try:
        result = await fetch_and_store(db, client, cfg, today)
        run.failed.extend(result.failed)
    except Exception:
        logger.exception("Economy: fetch failed; using stored values")
        run.failed.append("fetch")
    glance = build_from_db(db, today, cfg)
    if glance:
        run.shown = [i["key"] for i in glance["indicators"]]
    return glance
