"""Museum searches for the art of the day: The Met and the Art Institute of Chicago.

Two entry points, both keyless:

* :func:`gather_candidates` (themed day): searches both museums for each search term and
  returns at most ``MAX_CANDIDATES`` public-domain works with an image, taken round-robin
  over the terms (so at least two terms when they have results), with no artist twice.
* :func:`fetch_daily_artwork` (plain day): a date-seeded public-domain Met work from the
  general and ceramics searches, plus up to two date-seeded alternatives for when an
  image fails.

The Met retired ``/v1/search`` on 2026-10-01 (HTTP 410); searches use ``/v1.1/search``
and objects still come from ``/v1/objects/{id}``. Its ``isPublicDomain`` search filter
does not narrow the results, so every object's own flag is checked. The AIC search
requires the text match (an Elasticsearch ``bool``/``must``): with a plain ``q`` the match
is optional and every public-domain work comes back at a low score. Low scores are
dropped as well.

All requests of a run share one :class:`RequestBudget` (``MAX_REQUESTS`` requests,
``TIME_LIMIT_S`` seconds). Works shown in the last 60 days are passed in as *exclude*.
The same date and the same replies always give the same candidates.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Collection
from datetime import datetime, timezone
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MET_API_BASE = "https://collectionapi.metmuseum.org/public/collection/v1"
MET_SEARCH_URL = "https://collectionapi.metmuseum.org/public/collection/v1.1/search"
MET_OBJECT_PAGE = "https://www.metmuseum.org/art/collection/search/{id}"
AIC_SEARCH_URL = "https://api.artic.edu/api/v1/artworks/search"
AIC_IMAGE_URL = "https://www.artic.edu/iiif/2/{image_id}/full/{width},/0/default.jpg"
AIC_OBJECT_PAGE = "https://www.artic.edu/artworks/{id}"
AIC_IMAGE_WIDTH = 843  # the AIC's recommended size; never more than the original (403)

MUSEUM_NAMES = {"met": "The Metropolitan Museum of Art", "aic": "Art Institute of Chicago"}

MAX_REQUESTS = 30
TIME_LIMIT_S = 60.0
MAX_CANDIDATES = 8
SEARCH_LIMIT = 20  # results read per search
AIC_MIN_SCORE = 20.0  # a non-match scored about 5 and a real match above 50 (2026-12-08)
PLAIN_RESERVE = 6  # requests a themed search leaves for the plain fallback
REQUEST_TIMEOUT_S = 15.0
MAX_TAGS = 8
MAX_FIELD_CHARS = 300

# The plain day's searches: one general, one ceramics.
SEARCH_QUERIES = ["painting", "ceramics"]
PLAIN_PICKS = 3

_AIC_FIELDS = [
    "id",
    "title",
    "artist_title",
    "date_display",
    "medium_display",
    "image_id",
    "is_public_domain",
    "term_titles",
    "subject_titles",
    "thumbnail",
]
_IMAGE_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
_UNNAMED_ARTISTS = {"", "unknown", "anonymous", "unidentified artist"}


class RequestBudget:
    """At most *max_requests* museum requests within *seconds*, shared by one run."""

    def __init__(
        self,
        max_requests: int = MAX_REQUESTS,
        seconds: float = TIME_LIMIT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_requests = max_requests
        self.used = 0
        self._clock = clock
        self._deadline = clock() + seconds
        self._logged = False

    @property
    def remaining(self) -> int:
        return max(0, self.max_requests - self.used)

    def time_left(self) -> float:
        return self._deadline - self._clock()

    def _spend(self) -> bool:
        if self.used >= self.max_requests or self.time_left() <= 0:
            if not self._logged:
                logger.warning(
                    "Art: museum request budget used up (%d requests, %d s); stopping",
                    self.max_requests,
                    TIME_LIMIT_S,
                )
                self._logged = True
            return False
        self.used += 1
        return True

    async def get_json(
        self, client: httpx.AsyncClient, url: str, params: dict | None = None
    ) -> Any | None:
        """The JSON reply of one GET, or None (budget, HTTP error, bad JSON): logged."""
        if not self._spend():
            return None
        try:
            resp = await client.get(
                url, params=params, timeout=max(0.1, min(REQUEST_TIMEOUT_S, self.time_left()))
            )
            if resp.status_code == 410:
                logger.error("Art: %s answered HTTP 410 (endpoint retired)", url)
                return None
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as e:
            logger.warning("Art: request to %s failed (%s)", url, type(e).__name__)
        except ValueError:
            logger.warning("Art: reply from %s is not JSON", url)
        return None


def _date_seed(date_str: str, salt: str = "") -> int:
    """A deterministic seed from a date string."""
    return int(hashlib.md5(f"{date_str}{salt}".encode()).hexdigest(), 16)


def _pick_object_id(object_ids: list[int], date_str: str, salt: str = "") -> int:
    """A deterministic-random object id for the date."""
    return object_ids[_date_seed(date_str, salt) % len(object_ids)]


def _rotate(items: list, date_str: str, salt: str) -> list:
    """*items* rotated by a date seed: a different start each day, same order each run."""
    if not items:
        return []
    start = _date_seed(date_str, salt) % len(items)
    return items[start:] + items[:start]


def _text(value: Any) -> str:
    return " ".join(str(value).split())[:MAX_FIELD_CHARS] if value is not None else ""


def _met_candidate(data: Any, term: str = "") -> dict[str, Any] | None:
    """A candidate from a Met object, or None unless it is public domain with an image."""
    if not isinstance(data, dict) or data.get("isPublicDomain") is not True:
        return None
    oid = data.get("objectID")
    image = data.get("primaryImageSmall") or data.get("primaryImage")
    if not isinstance(oid, int) or isinstance(oid, bool) or not isinstance(image, str) or not image:
        return None
    tags = [
        _text(t["term"])
        for t in data.get("tags") or []
        if isinstance(t, dict) and isinstance(t.get("term"), str)
    ]
    return {
        "id": f"met:{oid}",
        "museum": "met",
        "object_id": str(oid),
        "title": _text(data.get("title")) or "Untitled",
        "artist": _text(data.get("artistDisplayName")),
        "date": _text(data.get("objectDate")),
        "medium": _text(data.get("medium")),
        "tags": [t for t in tags if t][:MAX_TAGS],
        "image_url": image,
        "source_url": MET_OBJECT_PAGE.format(id=oid),
        "alt": "",
        "term": term,
    }


def _aic_candidate(hit: Any, term: str = "") -> dict[str, Any] | None:
    """A candidate from an AIC search hit, or None (not public domain, no image, low score)."""
    if not isinstance(hit, dict) or hit.get("is_public_domain") is not True:
        return None
    score = hit.get("_score")
    if not isinstance(score, (int, float)) or score < AIC_MIN_SCORE:
        return None
    aid, image_id = hit.get("id"), hit.get("image_id")
    if not isinstance(aid, int) or isinstance(aid, bool):
        return None
    if not isinstance(image_id, str) or not _IMAGE_ID_RE.match(image_id):
        return None
    thumb = hit.get("thumbnail") if isinstance(hit.get("thumbnail"), dict) else {}
    width = thumb.get("width")
    width = min(AIC_IMAGE_WIDTH, width) if isinstance(width, int) and width > 0 else AIC_IMAGE_WIDTH
    tags: list[str] = []
    for key in ("subject_titles", "term_titles"):
        for t in hit.get(key) or []:
            if isinstance(t, str) and _text(t) and _text(t) not in tags:
                tags.append(_text(t))
    return {
        "id": f"aic:{aid}",
        "museum": "aic",
        "object_id": str(aid),
        "title": _text(hit.get("title")) or "Untitled",
        "artist": _text(hit.get("artist_title")),
        "date": _text(hit.get("date_display")),
        "medium": _text(hit.get("medium_display")),
        "tags": tags[:MAX_TAGS],
        "image_url": AIC_IMAGE_URL.format(image_id=image_id, width=width),
        "source_url": AIC_OBJECT_PAGE.format(id=aid),
        "alt": _text(thumb.get("alt_text")),
        "term": term,
    }


async def _met_search(client: httpx.AsyncClient, budget: RequestBudget, query: str) -> list[int]:
    data = await budget.get_json(
        client,
        MET_SEARCH_URL,
        {
            "q": query,
            "hasImages": "true",
            "isPublicDomain": "true",
            "offset": 0,
            "limit": SEARCH_LIMIT,
        },
    )
    ids = data.get("objectIDs") if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return []
    return [i for i in ids if isinstance(i, int) and not isinstance(i, bool)][:SEARCH_LIMIT]


async def _met_object(client: httpx.AsyncClient, budget: RequestBudget, object_id: int) -> Any:
    return await budget.get_json(client, f"{MET_API_BASE}/objects/{object_id}")


def aic_query(term: str) -> dict:
    """The AIC search body: the text match is required, public domain is a filter."""
    return {
        "query": {
            "bool": {
                "must": [
                    {
                        "multi_match": {
                            "query": term,
                            # All words of a 1-2 word term, all but one of a longer one:
                            # "harbor at dusk" matched "Plan of Chicago" on "at" alone.
                            "minimum_should_match": "2<-1",
                            "fields": [
                                "title",
                                "term_titles",
                                "subject_titles",
                                "classification_titles",
                            ],
                        }
                    }
                ],
                "filter": [{"term": {"is_public_domain": True}}],
            }
        },
        "fields": _AIC_FIELDS,
        "limit": SEARCH_LIMIT,
    }


async def _aic_search(
    client: httpx.AsyncClient, budget: RequestBudget, term: str
) -> list[dict[str, Any]]:
    data = await budget.get_json(
        client, AIC_SEARCH_URL, {"params": json.dumps(aic_query(term), sort_keys=True)}
    )
    hits = data.get("data") if isinstance(data, dict) else None
    if not isinstance(hits, list):
        return []
    found = [c for h in hits if (c := _aic_candidate(h, term))]
    if len(found) < len(hits):
        logger.info("Art: AIC %r kept %d of %d results", term, len(found), len(hits))
    return found


def _artist_key(artist: str) -> str | None:
    """Artist identity for the no-repeat rule; None for unnamed works (never a repeat)."""
    key = " ".join(artist.lower().split())
    return None if key in _UNNAMED_ARTISTS else key


async def gather_candidates(
    client: httpx.AsyncClient,
    terms: list[str],
    date_str: str,
    *,
    exclude: Collection[tuple[str, str]] = (),
    budget: RequestBudget | None = None,
    limit: int = MAX_CANDIDATES,
) -> list[dict[str, Any]]:
    """Up to *limit* public-domain works with an image for *terms*, round-robin by term.

    Each term is searched in both museums. Its queue alternates AIC hits and Met ids,
    each rotated by a date seed. Each round takes at most one work per term. A work in
    *exclude* (``(museum, object_id)``) or by an artist already taken is skipped.
    """
    budget = budget or RequestBudget()
    queues: list[tuple[str, list[tuple[str, Any]]]] = []
    for term in terms:
        aic = _rotate(await _aic_search(client, budget, term), date_str, f"aic:{term}")
        met = _rotate(await _met_search(client, budget, term), date_str, f"met:{term}")
        queue: list[tuple[str, Any]] = []
        for i in range(max(len(aic), len(met))):
            if i < len(aic):
                queue.append(("aic", aic[i]))
            if i < len(met):
                queue.append(("met", met[i]))
        queues.append((term, queue))

    chosen: list[dict[str, Any]] = []
    seen: set[str] = set()
    artists: set[str] = set()

    async def resolve(kind: str, item: Any, term: str) -> dict[str, Any] | None:
        if kind == "aic":
            return item
        if ("met", str(item)) in exclude or f"met:{item}" in seen:
            return None
        if budget.remaining <= PLAIN_RESERVE:
            return None
        return _met_candidate(await _met_object(client, budget, item), term)

    while len(chosen) < limit and any(q for _, q in queues):
        for term, queue in queues:
            while queue and len(chosen) < limit:
                kind, item = queue.pop(0)
                if kind == "met" and budget.remaining <= PLAIN_RESERVE:
                    queue.clear()  # no budget left for Met objects
                    break
                cand = await resolve(kind, item, term)
                if cand is None or cand["id"] in seen:
                    continue
                seen.add(cand["id"])
                if (cand["museum"], cand["object_id"]) in exclude:
                    continue
                artist = _artist_key(cand["artist"])
                if artist is not None and artist in artists:
                    continue
                if artist is not None:
                    artists.add(artist)
                chosen.append(cand)
                break
    logger.info(
        "Art: %d candidates from %d terms (%d museum requests)",
        len(chosen),
        len({c["term"] for c in chosen}),
        budget.used,
    )
    return chosen


async def fetch_daily_artwork(
    client: httpx.AsyncClient,
    date: datetime | None = None,
    *,
    exclude: Collection[tuple[str, str]] = (),
    budget: RequestBudget | None = None,
) -> list[dict[str, Any]]:
    """The plain day's work: a date-seeded public-domain Met work, then alternatives.

    The general and ceramics searches are tried in a date-seeded order; up to
    ``PLAIN_PICKS`` date-seeded objects are returned in order (the caller shows the
    first whose image works). Works in *exclude* are skipped. Never raises.
    """
    date = date or datetime.now(timezone.utc)
    date_str = date.strftime("%Y-%m-%d")
    budget = budget or RequestBudget()
    queries = _rotate(list(SEARCH_QUERIES), date_str, "plain")
    picks: list[dict[str, Any]] = []
    for query in queries:
        ids = await _met_search(client, budget, query)
        if not ids:
            logger.warning("Art: no Met results for %r", query)
            continue
        for oid in _rotate(ids, date_str, f"plain:{query}"):
            if len(picks) >= PLAIN_PICKS or budget.remaining == 0:
                break
            if ("met", str(oid)) in exclude:
                continue
            cand = _met_candidate(await _met_object(client, budget, oid), query)
            if cand is not None:
                picks.append(cand)
        if picks:
            break
    return picks
