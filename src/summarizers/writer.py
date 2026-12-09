"""Chooses the briefing writer: the local model (default) or Claude per section.

``SUMMARY_WRITER=local`` is exactly the pre-existing path (``generate_daily_briefing``).
With ``claude`` each reader section gets one API call; a section that fails, times out or
loses too many chunks falls back to the local model for that section only, and a monthly
spend cap switches every remaining section to local.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import httpx

from ..config import Config
from ..http import make_client
from ..processors.interest import Interests, order_sections
from ..processors.lanes import load_sections
from ..stories.store import StoryPlan, StoryRun
from ..stories.writer import write_stories
from ..validators.grounding import ValidatorRun
from .claude_writer import (
    SectionDraft,
    WriterError,
    WriterRun,
    check_section,
    cost_usd,
    fit_section,
    load_api_key,
    prices_configured,
    request_section,
    split_cited_chunks,
)
from .local import (
    _briefing_articles,
    generate_daily_briefing,
    generate_section_local,
    with_details,
)

logger = logging.getLogger(__name__)


def _group_by_section(articles: list[dict]) -> dict[str, list[dict]]:
    """Group briefing articles by section; an article appears in one section only.

    A repeated id, or an article linked by ``duplicate_of`` to another in the same
    group, is dropped: the group keeps its first article in today's order, in that
    article's section.
    """
    candidates = _briefing_articles(articles)
    parent_of = {
        a["id"]: a["duplicate_of"]
        for a in candidates
        if a.get("id") is not None and a.get("duplicate_of") is not None
    }
    present = {a.get("id") for a in candidates}

    def group_key(art_id: object) -> object:
        """The id at the end of the ``duplicate_of`` chain, among today's articles."""
        seen = {art_id}
        while (parent := parent_of.get(art_id)) in present and parent not in seen:
            seen.add(parent)
            art_id = parent
        return art_id

    sections: dict[str, list[dict]] = {}
    kept: dict[object, object] = {}  # group key -> id of the article kept
    for article in candidates:
        art_id = article.get("id")
        if art_id is not None:
            key = group_key(art_id)
            if key in kept:
                logger.info(
                    "Dropping article %s from the briefing: duplicate of article %s",
                    art_id,
                    kept[key],
                )
                continue
            kept[key] = art_id
        sections.setdefault(article.get("category", "General"), []).append(article)
    return sections


def _marked(ids: list[int]) -> str:
    return f"[[{','.join(map(str, ids))}]]"


async def _local_section(
    config: Config,
    section: str,
    articles: list[dict],
    validator: ValidatorRun | None,
    interests: Interests | None = None,
) -> dict:
    """A section written locally; if Ollama gives nothing, a plain list of the articles."""
    known = {a["id"] for a in articles}
    segments = await generate_section_local(
        config.ollama, section, articles, validator, interests=interests
    )
    if segments:
        text = "\n\n".join(s["text"] for s in segments)
        cited = "\n\n".join(
            f"{s['text']} {_marked(ids)}" if (ids := _known_ids(s, known)) else s["text"]
            for s in segments
        )
        ids = sorted({i for s in segments for i in _known_ids(s, known)})
    else:
        logger.warning("Section %r: local writer gave nothing; using a plain article list", section)
        text = "\n\n".join(a["summary"] for a in articles)
        cited = "\n\n".join(f"{a['summary']} [[{a['id']}]]" for a in articles)
        ids = sorted(known)
    return _segment(section, text, cited, ids, "local fallback")


def _known_ids(segment: dict, known: set[int]) -> list[int]:
    return sorted({i for i in segment.get("source_article_ids", []) if i in known})


def _segment(section: str, text: str, cited: str, ids: list[int], writer: str) -> dict:
    return {
        "topic": section,
        "text": text,
        "cited_text": cited,
        "source_article_ids": ids,
        "writer": writer,
    }


def _claude_segment(section: str, draft: SectionDraft) -> dict:
    return _segment(section, draft.text, draft.cited_text, draft.source_article_ids, "claude")


def _with_stats(segment: dict, stats: dict) -> dict:
    """*segment* plus the section's chunk stats. Older segments have no ``stats`` key."""
    return {**segment, "stats": stats}


def _fixed_order() -> list[str]:
    """Section names in ``config/sections.toml`` order; [] if the file is unusable."""
    try:
        return load_sections().display_order()
    except (OSError, ValueError):
        logger.exception("Sections file unusable; sections keep today's order")
        return []


async def write_sections(
    db,
    config: Config,
    validator: ValidatorRun | None = None,
    run: WriterRun | None = None,
    stories: StoryPlan | None = None,
    story_run: StoryRun | None = None,
    interests: Interests | None = None,
) -> str | None:
    """Write today's briefing and save it; returns the rendered text, or None.

    *run* collects the writer's counts and alerts for ``last_run.json``.

    *interests* order the sections: by the highest interest score among each section's
    articles (counting those that go to stories), ties and no keywords keeping today's
    order, Reading staying in place. The segments are saved in that order, so every
    renderer and a same-day reuse show the same order. Interests also decide which
    articles leave a request that is over its token budget (``budget.py``).

    *stories* (claude writer only) are today's matched stories: each written story is a
    ``kind: "story"`` segment placed before its section's segment, and its articles leave
    that section's input. A section left with no articles makes no call and shows only
    its stories. Any exception in story writing is logged and the brief is written as if
    there were no stories. *story_run* collects the story counts.
    """
    writer = config.writer
    if writer.mode != "claude":
        return await generate_daily_briefing(db, config.ollama, validator, interests)

    run = run if run is not None else WriterRun()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    existing = db.get_briefing(today)
    if existing:
        logger.info("Daily briefing already exists for %s, reusing", today)
        return existing["content"]

    # Refuse to run without prices or a key: the whole brief goes to the local writer.
    if not prices_configured(writer):
        logger.warning(
            "SUMMARY_WRITER=claude needs WRITER_PRICE_IN_PER_MTOK and "
            "WRITER_PRICE_OUT_PER_MTOK; using the local writer"
        )
        return await generate_daily_briefing(db, config.ollama, validator, interests)
    api_key = load_api_key()
    if api_key is None:
        return await generate_daily_briefing(db, config.ollama, validator, interests)

    articles = with_details(db, db.get_todays_articles(), today)
    # Page order is decided here, once: the saved segments keep it.
    sections = order_sections(
        _group_by_section(articles), interests, config.section_order, _fixed_order()
    )
    if not sections:
        logger.info("No summaries available for daily briefing")
        return None

    segments: list[dict] = []
    cap_reached = False
    story_run = story_run if story_run is not None else StoryRun()
    async with make_client() as client:
        story_segments, used = await _write_stories(
            client, db, config, api_key, stories, sections, validator, run, story_run, interests
        )
        for section, section_articles in sections.items():
            segments.extend(story_segments.get(section, []))
            section_articles = [a for a in section_articles if a["id"] not in used]
            if not section_articles:
                continue  # every article went to a story: no empty writer call
            run.sections += 1
            draft: SectionDraft | None = None
            stats: dict = {}
            if not cap_reached:
                cap_reached = _cap_reached(db, config, run)
            if not cap_reached:
                draft = await _claude_section(
                    client,
                    db,
                    config,
                    api_key,
                    section,
                    section_articles,
                    validator,
                    run,
                    stats,
                    interests,
                )
            if draft is not None:
                run.claude += 1
                segments.append(_with_stats(_claude_segment(section, draft), stats))
            else:
                run.fallback += 1
                segments.append(
                    await _local_section(config, section, section_articles, validator, interests)
                )

    _fallback_alert(run)
    rendered = "\n\n".join(s["text"] for s in segments)
    model = writer.model if run.claude or story_run.written else config.ollama.model
    db.save_briefing(today, rendered, model, json.dumps(segments))
    logger.info(
        "Daily briefing generated (%d chars): %d sections by Claude, %d local fallback, %d stories",
        len(rendered),
        run.claude,
        run.fallback,
        story_run.written,
    )
    return rendered


async def _write_stories(
    client: httpx.AsyncClient,
    db,
    config: Config,
    api_key: str,
    plan: StoryPlan | None,
    sections: dict[str, list[dict]],
    validator: ValidatorRun | None,
    run: WriterRun,
    story_run: StoryRun,
    interests: Interests | None = None,
) -> tuple[dict[str, list[dict]], set[int]]:
    """Story segments by section and the article ids they used; never raises."""
    if plan is None or not plan.stories:
        return {}, set()
    available = {a["id"]: (section, a) for section, arts in sections.items() for a in arts}
    try:
        return await write_stories(
            client,
            db,
            config,
            api_key,
            plan,
            available,
            validator,
            run,
            story_run,
            cap_reached=lambda: _cap_reached(db, config, run),
            record_usage=lambda tin, tout: _record_usage(db, config.writer, run, tin, tout),
            interests=interests,
        )
    except Exception:
        logger.exception("Story writing failed; the brief is written without stories")
        story_run.fallback += story_run.written
        story_run.written = 0
        return {}, set()


FALLBACK_ALERT_THRESHOLD = 3


def _fallback_alert(run: WriterRun) -> None:
    """Alert once when at least ``FALLBACK_ALERT_THRESHOLD`` sections fell back."""
    if run.fallback < FALLBACK_ALERT_THRESHOLD:
        return
    top = sorted(((n, r) for r, n in run.dropped.items() if n), reverse=True)[:3]
    reasons = ", ".join(f"{r} {n}" for n, r in top) or "none recorded"
    run.alerts.append(
        f"{run.fallback} of {run.sections} sections fell back to the local writer "
        f"(top drop reasons: {reasons})"
    )


def _cap_reached(db, config: Config, run: WriterRun) -> bool:
    """True once the month-to-date spend is at the cap; warns and alerts the first time."""
    cap = config.writer.monthly_cap_usd
    spent = db.month_to_date_cost()
    if spent < cap:
        return False
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    logger.warning(
        "Writer spend cap reached for %s ($%.2f of $%.2f); using the local writer",
        month,
        spent,
        cap,
    )
    if db.claim_marker(f"writer_cap_alert_{month}"):
        run.alerts.append(f"writer spend cap reached {month}")
    return True


def _record_usage(db, writer, run: WriterRun, tokens_in: int, tokens_out: int) -> None:
    """Count a billed call toward the monthly cap, including replies that weren't usable."""
    if not tokens_in and not tokens_out:
        return
    cost = cost_usd(writer, tokens_in, tokens_out)
    db.record_api_usage(writer.model, tokens_in, tokens_out, cost)
    run.tokens_in += tokens_in
    run.tokens_out += tokens_out
    run.cost_usd += cost


async def _claude_section(
    client: httpx.AsyncClient,
    db,
    config: Config,
    api_key: str,
    section: str,
    articles: list[dict],
    validator: ValidatorRun | None,
    run: WriterRun,
    stats: dict,
    interests: Interests | None = None,
) -> SectionDraft | None:
    """One Claude section. *stats* is filled with ``chunks`` and ``dropped`` (by reason).

    Over the token budget, the articles left out are not sent and not validated against;
    they stay in the caller's list (and the local fallback gets the full list).
    """
    writer = config.writer
    articles = fit_section(
        writer,
        section,
        articles,
        chars_per_token=config.ollama.chars_per_token,
        interests=interests,
    )
    try:
        reply = await request_section(client, writer, api_key, section, articles)
    except WriterError as e:
        logger.warning("Section %r: Claude call failed (%s); falling back to local", section, e)
        _record_usage(db, writer, run, e.tokens_in, e.tokens_out)
        return None
    _record_usage(db, writer, run, reply.tokens_in, reply.tokens_out)
    before = dict(run.dropped)
    draft = check_section(reply.text, articles, writer, validator, run, section)
    # Counted before dropped chunks are removed, so Claude's pass rate is measurable.
    stats["chunks"] = len(split_cited_chunks(reply.text))
    # Reasons first counted in this section (qualifier, misattribution) are included too.
    stats["dropped"] = {r: n - before.get(r, 0) for r, n in run.dropped.items()}
    return draft
