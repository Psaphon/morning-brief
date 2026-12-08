"""Story matching: keyword shortlist, then one local-model yes/no on the top candidate.

``topic_keys`` name the story ("Example Bay bridge", "harbor strike"), not the subject.
Keys are compared lower-cased with whitespace collapsed, and a story is a candidate only
when it shares at least ``MIN_SHARED_KEYS`` keys with the article, so one shared generic
key never matches. The same threshold groups articles into a new story.

``ongoing_hint`` is noisy (the local model marked 53 of 76 articles ``ongoing`` on
2026-12-08), so it never creates a story alone: a new story also needs at least two
articles from two sources sharing keys.

Any Ollama failure counts as "no". Confirm calls are capped per run.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

import httpx

from ..config import Config, OllamaConfig
from ..processors.lanes import Sections
from ..summarizers.local import ollama_json
from ..summarizers.writer import _group_by_section
from ..validators.tone import normalize_section
from . import store
from .store import Story, StoryPlan, StoryRun

logger = logging.getLogger(__name__)

MIN_SHARED_KEYS = 2
MATCH_STATUSES = ("active", "dormant")

# Marks a story-confirm request (the test stub keys on it).
CONFIRM_MARKER = "decide whether a news article is part of an ongoing story"

CONFIRM_PROMPT = """You {marker}.

Answer true only if the article reports a development in this same specific story: the \
same event, case, conflict, bill or dispute. Answer false if it only shares a subject, \
place or person, or when unsure.

Story: {title}
Story keys: {story_keys}
Story so far: {background}

Article title: {article_title}
Article keys: {article_keys}
Article: {what}

Reply as JSON: {{"same_story": true}} or {{"same_story": false}}."""

CONFIRM_SCHEMA = {
    "type": "object",
    "properties": {"same_story": {"type": "boolean"}},
    "required": ["same_story"],
}
CONFIRM_TIMEOUT = 60.0


def norm_key(key: str) -> str:
    return " ".join(key.split()).lower()


def norm_keys(keys: Iterable[Any]) -> set[str]:
    """Keys lower-cased with whitespace collapsed; non-strings and blanks dropped."""
    return {k for k in (norm_key(x) for x in keys if isinstance(x, str)) if k}


def shared_keys(a: Iterable[Any], b: Iterable[Any]) -> set[str]:
    return norm_keys(a) & norm_keys(b)


def shortlist(keys: Iterable[Any], stories: Iterable[Story]) -> list[tuple[Story, int]]:
    """Stories sharing at least ``MIN_SHARED_KEYS`` keys, best first.

    Ordered by shared keys, then pinned, then most recently updated, then id.
    """
    found = [(s, len(shared_keys(keys, s.keys))) for s in stories]
    found = [(s, n) for s, n in found if n >= MIN_SHARED_KEYS]
    found.sort(key=lambda sn: sn[0].id)  # stable sorts: the last one is the primary key
    found.sort(key=lambda sn: sn[0].last_update, reverse=True)
    found.sort(key=lambda sn: (sn[1], sn[0].pinned), reverse=True)
    return found


async def confirm(config: OllamaConfig, story: Story, article: dict[str, Any]) -> bool:
    """The local model's yes/no: is *article* part of *story*? Any failure is "no"."""
    prompt = CONFIRM_PROMPT.format(
        marker=CONFIRM_MARKER,
        title=story.title,
        story_keys=", ".join(story.keys),
        background=story.background or "(no background yet)",
        article_title=article.get("title") or "",
        article_keys=", ".join(article.get("topic_keys") or []),
        what=article.get("summary") or "",
    )
    try:
        reply = await ollama_json(config, prompt, CONFIRM_SCHEMA, timeout=CONFIRM_TIMEOUT)
    except (httpx.HTTPError, ValueError) as e:
        logger.warning(
            "Stories: confirm call failed for article %s (%s); treating as no",
            article.get("id"),
            type(e).__name__,
        )
        return False
    return reply.get("same_story") is True


class StoryMatcher:
    """Matches articles to known stories for one run.

    Decisions are cached per (article, story), so the freshness hook and the story stage
    never ask twice about the same pair. With no candidate story, no model call is made.
    """

    def __init__(self, ollama: OllamaConfig, stories: list[Story], max_confirms: int) -> None:
        self._ollama = ollama
        self.stories = stories
        self.max_confirms = max_confirms
        self.confirms = 0
        self._decisions: dict[tuple[int, int], bool] = {}
        self._cap_logged = False

    @classmethod
    def load(cls, db: Any, config: Config) -> StoryMatcher:
        """A matcher over the active and dormant stories in *db*."""
        return cls(
            config.ollama, store.list_stories(db, MATCH_STATUSES), config.stories.max_confirms
        )

    @property
    def has_active(self) -> bool:
        return any(s.status == "active" for s in self.stories)

    async def match(
        self,
        article: dict[str, Any],
        section: str | None,
        statuses: tuple[str, ...] = MATCH_STATUSES,
    ) -> Story | None:
        """The story *article* belongs to, or None.

        *article* carries ``id``, ``title``, ``summary`` and ``topic_keys``. Only stories
        in *section* with one of *statuses* are considered.
        """
        if not section:
            return None
        pool = [s for s in self.stories if s.status in statuses and s.section == section]
        candidates = shortlist(article.get("topic_keys") or [], pool)
        if not candidates:
            return None
        top = candidates[0][0]
        key = (article["id"], top.id)
        if key not in self._decisions:
            if self.confirms >= self.max_confirms:
                if not self._cap_logged:
                    logger.warning(
                        "Stories: confirm cap reached (%d calls, STORY_MAX_CONFIRMS); "
                        "remaining articles stay unmatched",
                        self.max_confirms,
                    )
                    self._cap_logged = True
                return None
            self.confirms += 1
            self._decisions[key] = await confirm(self._ollama, top, article)
        return top if self._decisions[key] else None

    def add(self, story: Story) -> None:
        self.stories.append(story)


def story_sections(config: Config) -> set[str]:
    """The configured ``STORY_SECTIONS`` as section ids ("world" is an alias)."""
    return {normalize_section(s) for s in config.stories.sections}


def section_id(category: str | None, sections: Sections | None) -> str | None:
    """The section id of a routed article's category (its display name), or None."""
    if sections is None or not category:
        return None
    return sections.default_for(category)


def _title_from_keys(keys: list[str]) -> str:
    title = " · ".join(keys[:2])
    return title[:1].upper() + title[1:]


def _new_stories(
    db: Any,
    candidates: list[dict[str, Any]],
    today: str,
    allowed: int,
) -> list[tuple[Story, list[dict[str, Any]]]]:
    """Create up to *allowed* stories from unfiled *candidates* (one section each).

    A seed with ``ongoing_hint`` gathers the unfiled articles of its section sharing at
    least ``MIN_SHARED_KEYS`` keys with it; the group qualifies with 2+ articles from 2+
    sources. The story's keys are the seed's keys shared with another member.
    """
    created: list[tuple[Story, list[dict[str, Any]]]] = []
    used: set[int] = set()
    for seed in candidates:
        if len(created) >= allowed:
            break
        if not seed.get("ongoing_hint") or seed["id"] in used:
            continue
        members = [seed] + [
            a
            for a in candidates
            if a["id"] != seed["id"]
            and a["id"] not in used
            and a["_section"] == seed["_section"]
            and len(shared_keys(seed["topic_keys"], a["topic_keys"])) >= MIN_SHARED_KEYS
        ]
        sources = {(a.get("source") or "").strip().lower() for a in members}
        if len(members) < 2 or len(sources) < 2:
            continue
        others = norm_keys(k for a in members[1:] for k in a["topic_keys"])
        keys = [k for k in seed["topic_keys"] if norm_key(k) in others]
        story = store.create_story(
            db,
            title=_title_from_keys(keys),
            section=seed["_section"],
            keys=keys,
            today=today,
        )
        used.update(a["id"] for a in members)
        created.append((story, members))
    return created


async def prepare_stories(
    db: Any,
    config: Config,
    matcher: StoryMatcher,
    sections: Sections | None,
    today: str,
    run: StoryRun,
) -> StoryPlan | None:
    """Lifecycle, matching and new stories for *today*; the plan for the writer.

    *db* is the reader-lane view (routed articles). Returns None when today's briefing
    already exists: a same-day rerun reuses it, so nothing is matched or created again.
    """
    cfg = config.stories
    store.update_lifecycle(db, today, cfg.dormant_days, cfg.close_days)
    matcher.stories = store.list_stories(db, MATCH_STATUSES)
    if db.get_briefing(today):
        logger.info("Stories: briefing for %s exists; no matching on a rerun", today)
        run.active = sum(s.status == "active" for s in matcher.stories)
        return None

    groups = _group_by_section(db.get_todays_articles())
    articles: list[dict[str, Any]] = []
    for category, members in groups.items():
        sid = section_id(category, sections)
        articles.extend({**a, "_section": sid} for a in members)
    ids = [a["id"] for a in articles]
    fields = db.get_extraction_story_fields(ids)
    for a in articles:
        a.update(fields.get(a["id"], {"ongoing_hint": False, "topic_keys": []}))
    filed = store.filed_articles(db, ids)

    # Existing stories (any section that has one): reactivates dormant ones.
    for a in articles:
        if a["id"] in filed or not a["_section"]:
            continue
        story = await matcher.match(a, a["_section"])
        if story is not None and store.add_item(db, story, a, today):
            filed[a["id"]] = story.id

    # New stories, only in STORY_SECTIONS, capped per day (a rerun counts today's).
    allowed = max(0, cfg.new_per_day - store.created_on(db, today))
    enabled = story_sections(config)
    candidates = [
        a for a in articles if a["id"] not in filed and a["_section"] in enabled and a["topic_keys"]
    ]
    for story, members in _new_stories(db, candidates, today, allowed):
        matcher.add(story)
        run.new += 1
        for a in members:
            if store.add_item(db, story, a, today):
                filed[a["id"]] = story.id

    active = {s.id: s for s in store.list_stories(db, ("active",))}
    run.active = len(active)
    plan = StoryPlan(today=today)
    for a in articles:
        story_id = filed.get(a["id"])
        if story_id in active:
            plan.by_article[a["id"]] = story_id
            plan.stories.setdefault(story_id, active[story_id]).items_today.append(a["id"])
    if plan.stories:
        logger.info(
            "Stories: %d active, %d new, %d with items today (%d confirm calls)",
            run.active,
            run.new,
            len(plan.stories),
            matcher.confirms,
        )
    return plan


async def stale_story_matches(
    matcher: StoryMatcher | None, articles: list[dict[str, Any]]
) -> set[int]:
    """Ids of stale *articles* that match an active story (the freshness hook's answer).

    Each article carries ``id``, ``title``, ``summary``, ``topic_keys`` and ``_section``.
    With no active story this returns at once and makes no model call. Never raises.
    """
    if matcher is None or not matcher.has_active or not articles:
        return set()
    found: set[int] = set()
    try:
        for a in articles:
            if await matcher.match(a, a.get("_section"), statuses=("active",)) is not None:
                found.add(a["id"])
    except Exception:
        logger.exception("Stories: freshness matching failed; stale facts are dropped as usual")
        return set()
    return found
