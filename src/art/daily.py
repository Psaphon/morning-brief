"""Art of the day: one public-domain work a day, hosted with the page.

* **themed**: with the Claude writer available, a theme call reads today's written
  sections, both museums are searched for its terms, and a second call picks a work
  and writes a note. A failed note is dropped and the picked work is shown with the
  theme. Each call is preceded by the monthly spend-cap check; at most
  ``MAX_CALLS_PER_DAY`` calls a day, no retries.
* **plain**: otherwise (local writer, no key, cap reached, no valid theme, no candidate)
  a date-seeded public-domain work from the general and ceramics searches, with no
  theme and no note.
* **none**: nothing could be shown; the page is built without art.

The image is downloaded and re-encoded (``image.py``); when it fails the next candidate
is tried, at most ``MAX_IMAGE_TRIES``. The chosen work is stored in ``artworks`` with its
art block, so a same-day re-run reuses it with no new calls. Nothing here raises:
:func:`build_daily_art` logs any exception and returns no art. Three ``none`` runs in a
row log one ERROR.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from ..config import Config
from ..fetchers.art import MUSEUM_NAMES, RequestBudget, gather_candidates
from ..http import make_client
from ..summarizers.claude_writer import (
    WriterError,
    WriterRun,
    load_api_key,
    post_messages,
    prices_configured,
)
from ..summarizers.writer import _cap_reached, _record_usage
from ..validators.attribution import people_from
from ..validators.grounding import ValidatorRun, load_banned_phrases, load_name_allowlist
from .image import ArtImageError, host_image
from .theme import (
    Theme,
    build_note_request,
    build_theme_request,
    check_note,
    check_theme,
    parse_pick,
    parse_theme,
)

logger = logging.getLogger(__name__)

MAX_CALLS_PER_DAY = 2
MAX_IMAGE_TRIES = 3
REPEAT_DAYS = 60
NONE_ALERT_RUNS = 3
STREAK_KEY = "art_none_streak"

PlainFetcher = Callable[..., Awaitable[list[dict[str, Any]]]]


@dataclass
class ArtRun:
    """What ``last_run.json`` reports under ``art``."""

    status: str = "none"  # themed | plain | none
    museum: str | None = None
    calls: int = 0
    reason: str = ""

    def metadata(self) -> dict:
        return {
            "status": self.status,
            "museum": self.museum,
            "calls": self.calls,
            "reason": self.reason,
        }


def _calls_key(today: str) -> str:
    return f"art_calls_{today}"


def _art_block(cand: dict, hosted, theme: Theme | None, note: str | None, status: str) -> dict:
    """The stored and rendered art block for *cand* with its hosted image."""
    return {
        "status": status,
        "museum": cand["museum"],
        "object_id": cand["object_id"],
        "credit": MUSEUM_NAMES.get(cand["museum"], ""),
        "title": cand.get("title") or "Untitled",
        "artist": cand.get("artist") or "",
        "date": cand.get("date") or "",
        "medium": cand.get("medium") or "",
        "tags": list(cand.get("tags") or []),
        "alt": cand.get("alt") or "",
        "source_url": cand.get("source_url") or "",
        "image_url": cand.get("image_url") or "",
        "image_file": hosted.file,
        "width": hosted.width,
        "height": hosted.height,
        "theme": theme.theme if theme else "",
        "why": theme.why if theme else "",
        "note": note or "",
    }


def _texts_for_theme(db: Any, today: str) -> list[str]:
    """Today's written sections and stories (titled), from the stored briefing."""
    record = db.get_briefing(today)
    segments = (record or {}).get("segment_map") or []
    texts = []
    for seg in segments:
        if not isinstance(seg, dict) or not seg.get("text"):
            continue
        heading = seg.get("title") if seg.get("kind") == "story" else seg.get("topic")
        texts.append(f"{heading}\n{seg['text']}" if heading else seg["text"])
    if not texts and record and record.get("content"):
        texts.append(record["content"])
    return texts


def _people_today(db: Any) -> list[str]:
    """Names of the people in today's extractions."""
    ids = [a["id"] for a in db.get_todays_articles() if a.get("id") is not None]
    attribution = db.get_extraction_attribution(ids) if ids else {}
    return [p.name for a in attribution.values() for p in people_from(a.get("people"))]


class _Calls:
    """Claude calls for today's art: cap check before each, usage recorded, counted."""

    def __init__(self, db, config: Config, api_key: str, writer_run: WriterRun, run: ArtRun):
        self.db, self.config, self.api_key = db, config, api_key
        self.writer_run, self.run = writer_run, run
        self.today_used = 0

    def available(self, today: str) -> str | None:
        """None if one more call may be made now; else the reason it may not."""
        used = int(self.db.get_meta(_calls_key(today)) or 0)
        if used >= MAX_CALLS_PER_DAY:
            return f"{MAX_CALLS_PER_DAY} Claude calls already made today"
        if _cap_reached(self.db, self.config, self.writer_run):
            return "spend cap reached"
        return None

    async def call(self, client: httpx.AsyncClient, today: str, body: dict) -> str | None:
        """The reply text, or None (logged). Counts the call whatever happens."""
        used = int(self.db.get_meta(_calls_key(today)) or 0)
        self.db.set_meta(_calls_key(today), str(used + 1))
        self.run.calls += 1
        try:
            reply = await post_messages(client, self.config.writer, self.api_key, body)
        except WriterError as e:
            logger.warning("Art: Claude call failed (%s)", e)
            _record_usage(self.db, self.config.writer, self.writer_run, e.tokens_in, e.tokens_out)
            return None
        _record_usage(
            self.db, self.config.writer, self.writer_run, reply.tokens_in, reply.tokens_out
        )
        return reply.text


async def _host_first(
    client: httpx.AsyncClient, config: Config, candidates: list[dict]
) -> tuple[dict, Any] | None:
    """The first of at most ``MAX_IMAGE_TRIES`` candidates whose image could be hosted."""
    for cand in candidates[:MAX_IMAGE_TRIES]:
        try:
            hosted = await host_image(
                client,
                cand["image_url"],
                config.output_dir,
                config.art.max_edge,
                config.art.max_kb,
            )
        except ArtImageError as e:
            logger.warning("Art: image for %s refused (%s); trying the next", cand["id"], e)
            continue
        return cand, hosted
    return None


async def _themed(
    client: httpx.AsyncClient,
    config: Config,
    db: Any,
    today: str,
    calls: _Calls,
    validator: ValidatorRun | None,
    exclude: set[tuple[str, str]],
    budget: RequestBudget,
) -> tuple[dict | None, str]:
    """``(art block, "")`` for a themed day, or ``(None, reason to go plain)``."""
    texts = _texts_for_theme(db, today)
    if not texts:
        return None, "no written sections today"
    if (why := calls.available(today)) is not None:
        return None, why
    reply = await calls.call(client, today, build_theme_request(config.writer, texts, today))
    if reply is None:
        return None, "theme call failed"
    theme = parse_theme(reply)
    if theme is None:
        logger.warning("Art: theme reply is not the JSON asked for: %s", reply[:200])
        return None, "theme reply unusable"
    if (problem := check_theme(theme, _people_today(db))) is not None:
        logger.warning("Art: theme %r rejected (%s)", theme.theme, problem)
        return None, f"theme rejected ({problem})"
    logger.info("Art: theme %r, terms %s", theme.theme, theme.search_terms)

    candidates = await gather_candidates(
        client, theme.search_terms, today, exclude=exclude, budget=budget
    )
    if not candidates:
        return None, "no candidates for the theme"

    chosen, note = candidates[0], None
    if (why := calls.available(today)) is not None:
        logger.info("Art: no note call (%s); first candidate, no note", why)
    else:
        body = build_note_request(config.writer, theme, candidates)
        reply = await calls.call(client, today, body)
        picked = parse_pick(reply) if reply is not None else None
        by_id = {c["id"]: c for c in candidates}
        if picked is None:
            logger.warning("Art: pick reply unusable; first candidate, no note")
        elif picked[0] not in by_id:
            logger.warning("Art: picked id %r is not a candidate; first, no note", picked[0])
        else:
            chosen = by_id[picked[0]]
            validator = validator or ValidatorRun()
            allowlist = validator.allowlist or load_name_allowlist()
            phrases = validator.phrases or load_banned_phrases()
            problem = check_note(picked[1], chosen, theme, allowlist=allowlist, phrases=phrases)
            if problem is None:
                note = picked[1]
            else:
                # The pick still stands: it was chosen for the theme.
                logger.warning("Art: note dropped (%s): %s", problem, picked[1][:300])

    order = [chosen] + [c for c in candidates if c is not chosen]
    hosted = await _host_first(client, config, order)
    if hosted is None:
        return None, "no candidate image could be hosted"
    cand, image = hosted
    if cand is not chosen:
        note = None  # the note was about the work whose image failed
    return _art_block(cand, image, theme, note, "themed"), ""


def _claude_ready(config: Config) -> str | None:
    """None if the Claude writer can be used; else why not."""
    if config.writer.mode != "claude":
        return "local writer"
    if not prices_configured(config.writer):
        return "writer prices not set"
    return None


async def _build(
    config: Config,
    db: Any,
    today: str,
    run: ArtRun,
    plain_fetcher: PlainFetcher,
    writer_run: WriterRun,
    validator: ValidatorRun | None,
    client: httpx.AsyncClient,
) -> dict | None:
    existing = db.get_art_for(today)
    if existing is not None:
        run.status = existing.get("status") or "plain"
        run.museum = existing.get("museum")
        run.reason = "reused today's artwork"
        if (config.output_dir / str(existing.get("image_file"))).is_file():
            return existing
        hosted = await _host_first(client, config, [{**existing, "id": "today"}])
        if hosted is None:
            run.status, run.museum, run.reason = "none", None, "today's image is gone"
            return None
        return {**existing, "image_file": hosted[1].file}

    exclude = db.recent_art_keys(today, REPEAT_DAYS)
    budget = RequestBudget()
    reason = _claude_ready(config)
    api_key = load_api_key() if reason is None else None
    if reason is None and api_key is None:
        reason = "no API key"
    art: dict | None = None
    if api_key is not None:
        calls = _Calls(db, config, api_key, writer_run, run)
        art, reason = await _themed(client, config, db, today, calls, validator, exclude, budget)
    if art is None:
        logger.info("Art: plain artwork (%s)", reason)
        date = datetime.fromisoformat(today)
        picks = await plain_fetcher(client, date=date, exclude=exclude, budget=budget)
        hosted = await _host_first(client, config, list(picks or []))
        if hosted is None:
            run.status, run.reason = "none", f"{reason}; no plain artwork"
            return None
        art = _art_block(hosted[0], hosted[1], None, None, "plain")
    run.status, run.museum, run.reason = art["status"], art["museum"], reason
    db.record_art(today, art)
    return art


def _note_streak(db: Any, run: ArtRun) -> None:
    """Count consecutive ``none`` runs; the third logs one ERROR."""
    try:
        streak = int(db.get_meta(STREAK_KEY) or 0)
    except ValueError:
        streak = 0
    streak = streak + 1 if run.status == "none" else 0
    db.set_meta(STREAK_KEY, str(streak))
    if streak == NONE_ALERT_RUNS:
        logger.error(
            "Art of the day: no artwork for %d runs in a row (last reason: %s)",
            NONE_ALERT_RUNS,
            run.reason or "unknown",
        )


async def build_daily_art(
    config: Config,
    db: Any,
    today: str,
    *,
    plain_fetcher: PlainFetcher,
    writer_run: WriterRun | None = None,
    validator: ValidatorRun | None = None,
    client: httpx.AsyncClient | None = None,
) -> tuple[dict | None, ArtRun]:
    """Today's art block (None: no art) and the run report. Never raises."""
    run = ArtRun()
    if not config.art.enabled:
        run.reason = "disabled (ART_ENABLED)"
        return None, run
    art: dict | None = None
    try:
        if client is None:
            async with make_client() as own:
                art = await _build(
                    config, db, today, run, plain_fetcher, writer_run or WriterRun(), validator, own
                )
        else:
            art = await _build(
                config, db, today, run, plain_fetcher, writer_run or WriterRun(), validator, client
            )
    except Exception as e:
        logger.exception("Art of the day failed; the page is built without art")
        art = None
        run.status, run.museum, run.reason = "none", None, f"error ({type(e).__name__})"
    try:
        _note_streak(db, run)
    except Exception:
        logger.exception("Art: could not record the none streak")
    logger.info("Art: %s", run.metadata())
    return art, run
