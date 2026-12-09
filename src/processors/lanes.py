"""Feed lanes: which parts of the pipeline may use each feed.

* ``reader``  — the briefing and the dashboard.
* ``signals`` — the per-ticker signals.
* ``rnd``     — stored in the DB only; never shown in the briefing or on the page.
* ``reading`` — the Reading section only; a feed in this lane is kept out of the news
  sections (see ``src/processors/reading.py``).

Lanes are per feed (keyed by the feed's ``source`` name), declared in
``config/feed_lanes.toml``. A per-host overlay file (``$MORNING_BRIEF_FEEDS_OVERLAY``)
uses the same shape and merges over it by feed id; it may also add new feeds.

Each feed also has a ``kind``: ``article`` (default), ``post`` (a Bluesky or Mastodon
profile feed) or ``newsletter``. A ``post`` feed with no explicit lanes is reader-only.
"""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

VALID_LANES = frozenset({"reader", "signals", "rnd", "reading"})
BUILTIN_DEFAULT = frozenset({"reader", "signals"})
VALID_KINDS = frozenset({"article", "post", "newsletter"})
DEFAULT_KIND = "article"
# Posts are short and personal: they never feed the per-ticker signals unless asked to.
POST_DEFAULT_LANES = frozenset({"reader"})
# Anchored to the repo root so the lookup does not depend on the working directory.
DEFAULT_LANES_PATH = Path(__file__).resolve().parents[2] / "config" / "feed_lanes.toml"
DEFAULT_SECTIONS_PATH = Path(__file__).resolve().parents[2] / "config" / "sections.toml"
DROP = "drop"


@dataclass(frozen=True)
class FeedLanes:
    """Lane assignments by feed id, plus feeds added by the overlay."""

    default: frozenset[str] = BUILTIN_DEFAULT
    feeds: dict[str, frozenset[str]] = field(default_factory=dict)
    extra_feeds: list[dict[str, str]] = field(default_factory=list)
    kinds: dict[str, str] = field(default_factory=dict)
    max_age_days: dict[str, int] = field(default_factory=dict)

    def lanes_for(self, source: str) -> frozenset[str]:
        return self.feeds.get(source, self.default)

    def kind_for(self, source: str) -> str:
        """``article`` (default), ``post`` or ``newsletter``."""
        return self.kinds.get(source, DEFAULT_KIND)


@dataclass(frozen=True)
class Sections:
    """The closed reader-section list from ``config/sections.toml``, in page order."""

    names: dict[str, str]  # id -> name (the key everything uses), in page order
    collapsed: frozenset[str] = frozenset()
    allow_opinion: frozenset[str] = frozenset()
    titles: dict[str, str] = field(default_factory=dict)  # id -> optional reader title
    # id -> id of the section its articles join after extraction (``into``). Such a
    # section is not a page section: e.g. art's articles join the Reading pool.
    into: dict[str, str] = field(default_factory=dict)

    def title_of(self, name: str) -> str:
        """The reader title for section *name*; the name itself when it has none.

        Titles are for rendering only: models, routing and stored briefings keep the name.
        """
        return self.display_titles().get(name, name)

    def display_titles(self) -> dict[str, str]:
        """Section name -> title, for the sections that set one."""
        return {self.names[sid]: title for sid, title in self.titles.items()}

    def default_for(self, category: str) -> str | None:
        """Id of the section a feed *category* belongs to, or None if it matches none."""
        for sid, name in self.names.items():
            if sid != DROP and category.startswith(name):
                return sid
        return None

    def resolve(self, sid: str | None) -> str | None:
        """The section an article named *sid* ends up in (``into`` followed once)."""
        return self.into.get(sid, sid) if sid is not None else None

    def display_order(self) -> list[str]:
        return [name for sid, name in self.names.items() if sid != DROP and sid not in self.into]


def load_sections(path: Path = DEFAULT_SECTIONS_PATH) -> Sections:
    """Load the section list; it must include ``drop`` and have unique ids and names."""
    entries = _read(path).get("sections")
    if not isinstance(entries, list) or not entries:
        raise ValueError(f"{path}: needs a non-empty [[sections]] list")
    names: dict[str, str] = {}
    collapsed: set[str] = set()
    allow_opinion: set[str] = set()
    titles: dict[str, str] = {}
    into: dict[str, str] = {}
    for entry in entries:
        sid, name = entry.get("id"), entry.get("name")
        if not (isinstance(sid, str) and sid and isinstance(name, str) and name):
            raise ValueError(f"{path}: each section needs an id and a name, got {entry!r}")
        if sid in names:
            raise ValueError(f"{path}: duplicate section id {sid!r}")
        names[sid] = name
        if "title" in entry:
            title = entry["title"]
            if not (isinstance(title, str) and title.strip()):
                raise ValueError(f"{path}: section {sid!r} has an empty or non-string title")
            titles[sid] = title.strip()
        if entry.get("collapsed"):
            collapsed.add(sid)
        if entry.get("allow_opinion") is True:
            allow_opinion.add(sid)
        if "into" in entry:
            if not (isinstance(entry["into"], str) and entry["into"]):
                raise ValueError(f"{path}: section {sid!r} has an empty or non-string into")
            into[sid] = entry["into"]
    if DROP not in names:
        raise ValueError(f"{path}: the list must include {DROP!r}")
    for sid, target in into.items():
        if target not in names or target in (sid, DROP) or target in into:
            raise ValueError(f"{path}: section {sid!r} has into = {target!r}, not a page section")
    return Sections(
        names=names,
        collapsed=frozenset(collapsed),
        allow_opinion=frozenset(allow_opinion),
        titles=titles,
        into=into,
    )


def section_titles(path: Path = DEFAULT_SECTIONS_PATH) -> dict[str, str]:
    """Section name -> reader title from the section list; ``{}`` if it is unusable.

    For the renderers: a broken section file costs the titles (names are shown), never
    the page. The pipeline itself still fails loudly on it (see ``load_sections``).
    """
    try:
        return load_sections(path).display_titles()
    except (OSError, ValueError):
        logger.exception("Sections file unusable; section names are shown without titles")
        return {}


def route_articles(
    articles: list[dict[str, Any]],
    extracted: dict[Any, str | None],
    sections: Sections,
    kinds: dict[Any, str | None] | None = None,
) -> list[dict[str, Any]]:
    """Section each reader article by what it is about; the feed's category is the fallback.

    *extracted* maps article id to the ``section`` its extraction named. A valid id
    replaces the article's ``category`` with that section's display name; a missing or
    unknown one falls back to the section the feed's category starts with. A category
    that matches no section is left as it is. ``drop`` removes the article.

    *kinds* maps article id to the extraction's ``kind``. ``promo`` is dropped like
    ``drop``; ``opinion`` and ``essay`` are dropped from sections that do not set
    ``allow_opinion``. A missing or unknown kind counts as ``news``.

    A section with ``into`` hands its articles to that section (art joins Reading), so
    the kind rule applies to the section they end up in.
    """
    routed: list[dict[str, Any]] = []
    for article in articles:
        sid = extracted.get(article.get("id"))
        if sid not in sections.names:
            sid = sections.default_for(article.get("category") or "")
        sid = sections.resolve(sid)
        if sid == DROP:
            continue
        kind = (kinds or {}).get(article.get("id"))
        if kind == "promo":
            continue
        if kind in ("opinion", "essay") and sid is not None and sid not in sections.allow_opinion:
            continue
        if sid is not None:
            article = {**article, "category": sections.names[sid]}
        routed.append(article)
    return routed


def _parse_lanes(value: Any, where: str) -> frozenset[str]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{where}: lanes must be a non-empty list, got {value!r}")
    unknown = [v for v in value if v not in VALID_LANES]
    if unknown:
        raise ValueError(
            f"{where}: unknown lane(s) {unknown!r}; valid lanes are {sorted(VALID_LANES)}"
        )
    return frozenset(value)


def _parse_kind(value: Any, where: str) -> str:
    if value not in VALID_KINDS:
        raise ValueError(f"{where}: unknown kind {value!r}; valid kinds are {sorted(VALID_KINDS)}")
    return value


def _parse_max_age(value: Any, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{where}: max_age_days must be a whole number of days, 1 or more")
    return value


def _read(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as fh:
            return tomllib.load(fh)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{path}: invalid TOML: {e}") from e


def _entries(data: dict[str, Any], path: Path) -> dict[str, dict[str, Any]]:
    feeds = data.get("feeds", {})
    if not isinstance(feeds, dict) or not all(isinstance(v, dict) for v in feeds.values()):
        raise ValueError(f'{path}: [feeds."<name>"] must be tables')
    return feeds


def load_feed_lanes(path: Path = DEFAULT_LANES_PATH, overlay: Path | None = None) -> FeedLanes:
    """Load the committed lanes file and merge the optional overlay over it."""
    data = _read(path)
    default = (
        _parse_lanes(data["default"], f"{path}: default") if "default" in data else BUILTIN_DEFAULT
    )
    feeds: dict[str, frozenset[str]] = {}
    kinds: dict[str, str] = {}
    max_age: dict[str, int] = {}
    for name, entry in _entries(data, path).items():
        where = f"{path}: feed {name!r}"
        if "max_age_days" in entry:
            max_age[name] = _parse_max_age(entry["max_age_days"], where)
        if "kind" in entry:
            kinds[name] = _parse_kind(entry["kind"], where)
        if "lanes" in entry or "kind" not in entry:
            feeds[name] = _parse_lanes(entry.get("lanes"), where)
        else:
            # kind only: a post feed is reader-only, anything else gets the default.
            feeds[name] = POST_DEFAULT_LANES if kinds[name] == "post" else default
    extra: list[dict[str, str]] = []

    if overlay is not None:
        if not overlay.is_file():
            logger.info("Feed lanes overlay not found, skipping: %s", overlay)
        else:
            odata = _read(overlay)
            if "default" in odata:
                default = _parse_lanes(odata["default"], f"{overlay}: default")
            for name, entry in _entries(odata, overlay).items():
                where = f"{overlay}: feed {name!r}"
                if "kind" in entry:
                    kinds[name] = _parse_kind(entry["kind"], where)
                url, category = entry.get("url"), entry.get("category")
                is_new = url is not None or category is not None
                if is_new:
                    if not (
                        isinstance(url, str) and url and isinstance(category, str) and category
                    ):
                        raise ValueError(f"{where}: a new feed needs both url and category")
                    extra.append({"source": name, "url": url, "category": category})
                if "lanes" in entry:
                    feeds[name] = _parse_lanes(entry["lanes"], where)
                elif is_new or "kind" in entry:
                    # No lanes given: a post feed is reader-only, anything else the default.
                    # A kind-only change to a feed with lanes already set keeps those lanes.
                    if is_new or name not in feeds:
                        feeds[name] = POST_DEFAULT_LANES if kinds.get(name) == "post" else default
                else:
                    raise ValueError(f"{where}: lanes must be a non-empty list, got None")

    return FeedLanes(
        default=default, feeds=feeds, extra_feeds=extra, kinds=kinds, max_age_days=max_age
    )


def load_lanes_for_run(overlay: Path | None, path: Path = DEFAULT_LANES_PATH) -> FeedLanes:
    """Lanes for a pipeline run: a broken per-host overlay must not cost the day's brief.

    An invalid overlay is logged as an error and ignored, falling back to the
    committed file (which CI validates). An invalid committed file still raises.
    """
    try:
        return load_feed_lanes(path, overlay=overlay)
    except ValueError:
        logger.exception("Feed lanes overlay is invalid; using the committed lanes only")
        return load_feed_lanes(path)


def filter_lane(
    articles: list[dict[str, Any]], lane: str, feed_lanes: FeedLanes
) -> list[dict[str, Any]]:
    """Keep the articles whose source is in *lane*."""
    if lane not in VALID_LANES:
        raise ValueError(f"unknown lane {lane!r}")
    return [a for a in articles if lane in feed_lanes.lanes_for(a.get("source", ""))]


class ReaderLaneDB:
    """Database view whose ``get_todays_articles`` returns only ``reader`` articles.

    The briefing generators read summaries straight from the DB, so wrapping the
    DB keeps a previously summarized ``rnd`` article out of the briefing without
    changing their signatures. Every other attribute is delegated unchanged.
    """

    def __init__(self, db: Any, feed_lanes: FeedLanes, sections: Sections | None = None) -> None:
        self._db = db
        self._lanes = feed_lanes
        self._sections = sections

    def get_todays_articles(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        articles = filter_lane(self._db.get_todays_articles(*args, **kwargs), "reader", self._lanes)
        articles = [
            a for a in articles if "reading" not in self._lanes.lanes_for(a.get("source", ""))
        ]
        return self.route(articles)

    def route(
        self, articles: list[dict[str, Any]], include_reading: bool = False
    ) -> list[dict[str, Any]]:
        """Apply content-based sections (no-op without a section list).

        Articles routed to the Reading section belong to the Reading list, not the news
        sections, so they are dropped unless *include_reading* is set.
        """
        if self._sections is not None:
            found = self._db.get_extraction_sections([a["id"] for a in articles if "id" in a])
            kinds = self._db.get_extraction_kinds([a["id"] for a in articles if "id" in a])
            articles = route_articles(articles, found, self._sections, kinds)
        if include_reading:
            return articles
        return [a for a in articles if a.get("category") != "Reading"]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)
