"""Freshness gate: drop facts about events that are too old to be news.

An extraction's ``event_date`` is when the event happened, not when the article was
published, so a months-old announcement re-reported today is recognised as stale.
Future-dated facts (upcoming hearings, launches) and facts without a date are kept.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)


def is_active_story(article: dict[str, Any]) -> bool:
    """The default hook: no article belongs to an active story.

    The pipeline passes its own hook to :func:`is_fresh` (``active_story``), answered by
    the story matcher (``src/stories/match.py``) for stale facts only.
    """
    return False


def exclude_teasers(articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*articles* without the teaser-only ones (page unfetched or body too short to cite).

    The pre-writing gate: section summaries, citations and Reading never see a teaser.
    """
    kept = [a for a in articles if not a.get("teaser_only")]
    if len(kept) < len(articles):
        logger.info("Excluded %d teaser-only articles from writing", len(articles) - len(kept))
    return kept


def _parse_event_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def parse_date(value: Any) -> date | None:
    """*value* (a ``date`` or an ISO ``YYYY-MM-DD`` string) as a date, or None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return _parse_event_date(value)


def lacks_event_date(extraction: dict[str, Any]) -> bool:
    """True if *extraction* has no parseable ``event_date`` (``is_fresh`` keeps such facts)."""
    return _parse_event_date(extraction.get("event_date")) is None


def relative_when(event_date: Any, brief_date: Any) -> str | None:
    """The event date relative to the brief date, for the writer input.

    ``"yesterday (2026-12-01)"``, ``"today (2026-12-02)"``, ``"tomorrow (2026-12-03)"``,
    ``"2026-11-03 (29 days ago)"``, ``"2026-12-09 (in 7 days)"``. None when either date
    is missing or unparseable.
    """
    event, brief = parse_date(event_date), parse_date(brief_date)
    if event is None or brief is None:
        return None
    delta = (event - brief).days
    iso = event.isoformat()
    named = {-1: "yesterday", 0: "today", 1: "tomorrow"}
    if delta in named:
        return f"{named[delta]} ({iso})"
    return f"{iso} ({-delta} days ago)" if delta < 0 else f"{iso} (in {delta} days)"


def is_stale(extraction: dict[str, Any], *, freshness_days: int, today: date | None = None) -> bool:
    """True if ``event_date`` is more than *freshness_days* days before *today* (UTC)."""
    event = _parse_event_date(extraction.get("event_date"))
    if event is None:
        return False
    today = today or datetime.now(timezone.utc).date()
    return event < today - timedelta(days=freshness_days)


def is_fresh(
    extraction: dict[str, Any],
    article: dict[str, Any],
    *,
    freshness_days: int,
    today: date | None = None,
    active_story: Callable[[dict[str, Any]], bool] | None = None,
) -> bool:
    """True if the fact should be kept.

    Stale means ``event_date`` is more than *freshness_days* days before *today* (UTC
    today by default). A missing or unparseable date, a future date, or an article the
    *active_story* hook accepts (default :func:`is_active_story`) is kept. The hook is
    consulted for stale facts only.
    """
    if not is_stale(extraction, freshness_days=freshness_days, today=today):
        return True
    event = _parse_event_date(extraction.get("event_date"))
    assert event is not None
    if (active_story or is_active_story)(article):
        return True
    logger.info(
        "Dropping stale fact (event %s, more than %d days old): %s",
        event.isoformat(),
        freshness_days,
        article.get("title", "")[:60],
    )
    return False


def when_grounding(article: dict[str, Any]) -> str:
    """The event date as the writers were shown it, plus its long form, for grounding.

    The writer input carries a "When:" line, so a sentence may say "yesterday",
    "29 days ago" or "November 3"; the grounding check must see the same facts.
    Empty when the article has no usable dates.
    """
    when = relative_when(article.get("event_date"), article.get("brief_date"))
    event = parse_date(article.get("event_date"))
    if when is None or event is None:
        return ""
    return f"{when} {event.strftime('%B')} {event.day}, {event.year}"
