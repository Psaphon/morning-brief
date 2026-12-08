"""Story writer: one Claude call per story with items today, capped per run.

The call sees one story: its title, its background so far and today's articles (the
same extraction lines a section call gets). It replies with JSON ``{today, background}``.

* ``today`` is validated like a section (``check_section``: citations, grounding,
  attribution, tone, filler) against that story's articles of today.
* ``background`` must not drift: at most ``BACKGROUND_MAX_WORDS`` words, and every
  sentence grounded in the previous background plus today's articles. Otherwise the
  previous background is kept (``""`` for a new story) and the rejection is logged.

A story whose call fails, is past ``STORY_MAX_CALLS``, meets the spend cap, or whose
``today`` fails validation is not written: its articles go back to the section summary.
An article left out of a story request by the token budget (``WRITER_MAX_INPUT_TOKENS``)
goes back to its section the same way.
New backgrounds are saved only after every story is done, so an exception part-way
leaves the stored stories unchanged.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

import httpx

from ..config import Config
from ..processors.interest import Interests
from ..summarizers.budget import fit_articles
from ..summarizers.claude_writer import (
    THINKING_HEADROOM_TOKENS,
    WriterError,
    WriterRun,
    article_lines,
    check_section,
    grounding_text,
    post_messages,
    request_text,
)
from ..validators.grounding import ValidatorRun, check_chunk
from . import store
from .store import Story, StoryPlan, StoryRun

logger = logging.getLogger(__name__)

BACKGROUND_MAX_WORDS = 120
TITLE_MAX_WORDS = 8
TODAY_MIN_WORDS = 50
TODAY_MAX_WORDS = 200

STORY_SYSTEM_PROMPT = f"""\
You write today's update for one ongoing news story in a daily briefing. You are given \
the story's title, its background so far, and today's numbered articles about it.

Reply with one JSON object and nothing else: {{"today": "...", "background": "...", "title": "..."}}

today: what happened in this story according to today's articles.
- Use only facts stated in today's articles. No outside knowledge, no evaluation, \
no speculation, no filler.
- Every sentence or group of sentences must end with a citation marker: [[id]] for one \
article, or [[id1,id2]] when it combines several. Use only the ids given. Put the marker \
after the final punctuation.
- Copy names, numbers and dates exactly as the articles state them.
- Keep a number's condition (its "Conditions" entry, such as "already paid" or "proposed") \
with it in the same sentence, or leave the number out.
- Write tense from the brief date: past events in past tense; never "today" or "tomorrow" \
for an event on another date.
- Report what happened in neutral terms, the same way whoever the subject is. Use the \
neutral wording of a statement when one is given. Loaded or evaluative words appear only \
inside a direct quote that names its speaker.
- On the first mention of a person, give their role from the article. Never name a person \
whose role the article does not give. Keep every quote and "said" statement attached to \
its speaker.
- Do not repeat the background. {TODAY_MIN_WORDS} to {TODAY_MAX_WORDS} words of prose. \
No headings, no lists.

background: the story so far, for a reader who has not followed it.
- At most {BACKGROUND_MAX_WORDS} words, plain prose, no citation markers.
- Start from the background you are given and change it only to add what today's \
articles establish. Keep its facts unless today's articles contradict them.
- Every fact must be stated in the given background or today's articles. Nothing else.

title: a plain, neutral name for the whole story that will still fit next week, at most \
{TITLE_MAX_WORDS} words, sentence case, no verdict and no news of the day (for example \
"Harbor strike at Port Vela")."""


def build_story_request(config: Config, story: Story, articles: list[dict], today: str) -> dict:
    """The Messages API body for one story. The first line names the story's slug."""
    lines = [
        f"Story: {story.slug}",
        f"Brief date: {today}",
        f"Title: {story.title}",
        f"Day: {story.day(today)}",
        "",
        "Background so far:",
        story.background or "(none: this is a new story)",
        "",
        "Today's articles:",
        "",
        *article_lines(articles),
    ]
    words = TODAY_MAX_WORDS + BACKGROUND_MAX_WORDS
    return {
        "model": config.writer.model,
        "max_tokens": words * 3 + 300 + THINKING_HEADROOM_TOKENS,
        "output_config": {"effort": "low"},
        "system": STORY_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": "\n".join(lines).rstrip()}],
    }


def parse_story_reply(text: str) -> tuple[str, str] | None:
    """``(today, background)`` from a reply, or None if it is not the JSON asked for.

    Tolerates a code fence or text around the object. ``today`` must be non-empty;
    a missing or non-string ``background`` becomes "" (and is then rejected).
    """
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    today, background = data.get("today"), data.get("background")
    if not isinstance(today, str) or not today.strip():
        return None
    return today.strip(), background.strip() if isinstance(background, str) else ""


_MARKER_RE = re.compile(r"\[\[[^\[\]]*\]\]")


def check_background(
    new: str, previous: str, articles: list[dict], validator: ValidatorRun | None
) -> str | None:
    """*new* if it may replace *previous*, else None (the caller keeps *previous*).

    Rejected when empty, over ``BACKGROUND_MAX_WORDS`` words, or when any sentence is
    not grounded in *previous* plus the grounding text of today's *articles*.
    """
    new = " ".join(_MARKER_RE.sub("", new).split())
    if not new:
        return None
    words = len(new.split())
    if words > BACKGROUND_MAX_WORDS:
        logger.info("Stories: background rejected (%d words > %d)", words, BACKGROUND_MAX_WORDS)
        return None
    validator = validator or ValidatorRun()
    sources = [previous, *(grounding_text(a) for a in articles)]
    reason = check_chunk(
        new, [s for s in sources if s], allowlist=validator.allowlist, phrases=validator.phrases
    )
    if reason is not None:
        logger.info("Stories: background rejected (%s): %s", reason, new[:200])
        return None
    return new


def parse_title(text: str) -> str:
    """The reply's ``title`` on one line, or "". The reply has parsed already."""
    title = json.loads(text[text.find("{") : text.rfind("}") + 1]).get("title")
    return " ".join(title.split()) if isinstance(title, str) else ""


def check_title(title: str, articles: list[dict], validator: ValidatorRun | None) -> bool:
    """True if *title* is short enough and grounded in today's *articles*."""
    if not title or len(title.split()) > TITLE_MAX_WORDS:
        return False
    validator = validator or ValidatorRun()
    return (
        check_chunk(
            title,
            [grounding_text(a) for a in articles],
            allowlist=validator.allowlist,
            phrases=validator.phrases,
        )
        is None
    )


def _order(stories: list[Story]) -> list[Story]:
    """Pinned first, then the most items today, then oldest story first."""
    return sorted(stories, key=lambda s: (not s.pinned, -len(s.items_today), s.id))


def _segment(
    story: Story, category: str, today: str, background: str, draft, items: list[dict]
) -> dict:
    return {
        "kind": "story",
        "topic": story.title,
        "slug": story.slug,
        "title": story.title,
        "section": story.section,
        "category": category,
        "day": story.day(today),
        "background": background,
        "text": draft.text,
        "cited_text": draft.cited_text,
        "source_article_ids": draft.source_article_ids,
        "writer": "claude",
        # Copies from story_items, so citations still resolve after retention.
        "sources": [
            {"id": i["article"], "title": i["title"], "source": i["source"], "url": i["url"]}
            for i in items
        ],
    }


async def write_stories(
    client: httpx.AsyncClient,
    db: Any,
    config: Config,
    api_key: str,
    plan: StoryPlan,
    available: dict[int, tuple[str, dict]],
    validator: ValidatorRun | None,
    run: WriterRun,
    story_run: StoryRun,
    cap_reached: Callable[[], bool],
    record_usage: Callable[[int, int], None],
    interests: Interests | None = None,
) -> tuple[dict[str, list[dict]], set[int]]:
    """Write today's stories; returns ``({category: [story segments]}, used article ids)``.

    *available* maps each of today's briefing article ids to ``(category, article)``.
    Only the articles a written story sent are in the used set; the rest (including any
    the token budget left out, lowest *interests* first) stay with their section.
    """
    segments: dict[str, list[dict]] = {}
    used: set[int] = set()
    backgrounds: list[tuple[int, str]] = []
    titles: list[tuple[int, str]] = []
    calls = 0
    stories = [s for s in plan.stories.values() if any(i in available for i in s.items_today)]
    for story in _order(stories):
        ids = [i for i in story.items_today if i in available]
        category = available[ids[0]][0]
        articles = [available[i][1] for i in ids]
        if calls >= config.stories.max_calls:
            logger.info("Stories: %s over STORY_MAX_CALLS; back to the section", story.slug)
            story_run.fallback += 1
            continue
        if cap_reached():
            story_run.fallback += 1
            continue
        calls += 1
        articles = fit_articles(
            articles,
            lambda arts, story=story: request_text(
                build_story_request(config, story, arts, plan.today)
            ),
            budget=config.writer.max_input_tokens,
            chars_per_token=config.ollama.chars_per_token,
            interests=interests,
            label=f"Story {story.slug!r} in section {category!r}",
        )
        ids = [a["id"] for a in articles]
        try:
            body = build_story_request(config, story, articles, plan.today)
            reply = await post_messages(client, config.writer, api_key, body)
        except WriterError as e:
            logger.warning("Stories: %s call failed (%s); back to the section", story.slug, e)
            record_usage(e.tokens_in, e.tokens_out)
            story_run.fallback += 1
            continue
        record_usage(reply.tokens_in, reply.tokens_out)
        parsed = parse_story_reply(reply.text)
        if parsed is None:
            logger.warning("Stories: %s reply is not {today, background} JSON", story.slug)
            story_run.fallback += 1
            continue
        today_text, new_background = parsed
        draft = check_section(today_text, articles, config.writer, validator, run, category)
        if draft is None:
            logger.warning("Stories: %s update failed validation; back to the section", story.slug)
            story_run.fallback += 1
            continue
        background = check_background(new_background, story.background, articles, validator)
        if background is None:
            logger.info("Stories: %s keeps its previous background", story.slug)
            background = story.background
        else:
            backgrounds.append((story.id, background))
        # A new story is named after its keys until its first update names it properly.
        # Later titles are ignored, so a story keeps its name (or the operator's).
        if story.started == plan.today:
            title = parse_title(reply.text)
            if check_title(title, articles, validator):
                story.title = title
                titles.append((story.id, title))
        items = [i for i in store.items(db, story.id, plan.today) if i["article"] in ids]
        segments.setdefault(category, []).append(
            _segment(story, category, plan.today, background, draft, items)
        )
        used.update(ids)
        story_run.written += 1
    for story_id, background in backgrounds:
        store.set_background(db, story_id, background)
    for story_id, title in titles:
        store.set_title(db, story_id, title)
    return segments, used
