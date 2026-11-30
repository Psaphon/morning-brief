"""Reading section: a light-touch, interest-matched list of blogs, essays and newsletters.

The pool is every article from a ``reading``-lane feed plus every reader-lane article
whose extraction routed it to the Reading section. Items must match the operator's
interests (and pass any per-feed ``min_interest``). ``select_reading`` then draws N
items weighted by interest score, with a random generator seeded from the date, at most
``MAX_PER_SOURCE`` per source. Popularity (HN points, rank, comment counts) is never an
input: the weight reads only ``title``, ``full_text`` and ``source``.
"""

from __future__ import annotations

import hashlib
import logging
import random
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config import OllamaConfig
from ..http import make_client
from ..summarizers.schema import trim_words
from .interest import Interests, interest_score, passes_feed_minimum
from .lanes import FeedLanes

logger = logging.getLogger(__name__)

READING_LANE = "reading"
READING_CATEGORY = "Reading"
DEFAULT_COUNT = 6
MAX_PER_SOURCE = 2
WHY_MAX_WORDS = 25
WHY_TIMEOUT = 60.0

WHY_PROMPT = """Below are notes on a post. In one sentence of at most {words} words, say why \
it might interest a reader who cares about: {topics}. Use only the notes. No quotes, no \
hype, no summary of the post.

Title: {title}
Notes: {notes}

Reply with the sentence only."""


def in_reading_lane(article: dict[str, Any], feed_lanes: FeedLanes) -> bool:
    return READING_LANE in feed_lanes.lanes_for(article.get("source") or "")


def reading_weight(article: dict[str, Any], interests: Interests) -> float:
    """Sampling weight: the interest score, or 1 when no keywords are configured.

    Reads only ``title``, ``full_text`` and ``source`` (never popularity fields).
    """
    if not interests.keywords:
        return 1.0
    return interest_score(article, interests)


def build_pool(
    reader_articles: list[dict[str, Any]],
    reading_articles: list[dict[str, Any]],
    interests: Interests,
) -> list[dict[str, Any]]:
    """Reading-lane articles plus routed ones, each passing the interest filter.

    *reader_articles* must already be routed (``category`` set from the extraction);
    only those in the Reading section join the pool. Duplicates (by id) are removed.
    """
    candidates = list(reading_articles) + [
        a for a in reader_articles if a.get("category") == READING_CATEGORY
    ]
    pool: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for article in candidates:
        key = article.get("id", article.get("url"))
        if key in seen or article.get("duplicate_of") is not None:
            continue
        seen.add(key)
        if not passes_feed_minimum(article, interests):
            continue
        if reading_weight(article, interests) <= 0:
            continue
        pool.append(article)
    return pool


def _rng(date: str) -> random.Random:
    return random.Random(int.from_bytes(hashlib.sha256(date.encode()).digest()[:8], "big"))


def select_reading(
    pool: list[dict[str, Any]],
    interests: Interests,
    date: str,
    count: int = DEFAULT_COUNT,
    max_per_source: int = MAX_PER_SOURCE,
) -> list[dict[str, Any]]:
    """Weighted sample without replacement, seeded by *date*, capped per source.

    The same date and pool give the same picks; pool order does not matter.
    """
    rng = _rng(date)
    keyed: list[tuple[float, str, dict[str, Any]]] = []
    for article in sorted(pool, key=lambda a: (a.get("url") or "", str(a.get("id")))):
        weight = reading_weight(article, interests)
        if weight <= 0:
            continue
        # Efraimidis-Spirakis: a larger weight makes a larger key more likely.
        key = rng.random() ** (1.0 / weight)
        keyed.append((key, article.get("url") or "", article))
    keyed.sort(key=lambda t: (-t[0], t[1]))
    picked: list[dict[str, Any]] = []
    per_source: dict[str, int] = {}
    for _, _, article in keyed:
        source = article.get("source") or ""
        if per_source.get(source, 0) >= max_per_source:
            continue
        per_source[source] = per_source.get(source, 0) + 1
        picked.append(article)
        if len(picked) >= count:
            break
    return picked


def source_domain(url: str | None) -> str:
    host = urlsplit(url or "").hostname or ""
    return host.removeprefix("www.")


def trim_why(text: str) -> str:
    """One sentence of at most ``WHY_MAX_WORDS`` words, no surrounding quotes."""
    return trim_words(text.strip().strip("\"'“”"), WHY_MAX_WORDS, max_sentences=1)


async def generate_why(
    config: OllamaConfig, article: dict[str, Any], interests: Interests
) -> str | None:
    """The "why it might interest you" line from the article's extraction, or None.

    Never raises: any model failure just leaves the item without the line.
    """
    notes = " ".join(
        s for s in [article.get("summary"), *(article.get("details") or [])] if s
    ).strip()
    if not notes:
        return None
    topics = ", ".join(sorted(interests.keywords, key=lambda k: -interests.keywords[k])[:8])
    prompt = WHY_PROMPT.format(
        words=WHY_MAX_WORDS,
        topics=topics or "technology and culture",
        title=article.get("title") or "",
        notes=notes[:1500],
    )
    try:
        async with make_client() as client:
            resp = await client.post(
                f"{config.host}/api/generate",
                json={
                    "model": config.model,
                    "prompt": prompt,
                    "stream": False,
                    "think": False,
                    "options": {"temperature": 0.3, "num_predict": 80, "num_ctx": config.num_ctx},
                },
                timeout=WHY_TIMEOUT,
            )
            resp.raise_for_status()
            raw = str(resp.json().get("response", ""))
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("Reading: why-line failed for article %s: %s", article.get("id"), e)
        return None
    return trim_why(raw) or None


async def build_reading(
    pool: list[dict[str, Any]],
    interests: Interests,
    date: str,
    ollama: OllamaConfig,
    count: int = DEFAULT_COUNT,
) -> list[dict[str, Any]]:
    """Render-ready Reading items: title, source domain, why line and link."""
    items: list[dict[str, Any]] = []
    for article in select_reading(pool, interests, date, count):
        items.append(
            {
                "title": article.get("title") or article.get("url") or "",
                "domain": source_domain(article.get("url")),
                "why": await generate_why(ollama, article, interests),
                "url": article.get("url") or "",
            }
        )
    return items
