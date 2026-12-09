"""Morning Brief pipeline entry point.

Runs all stages in order:
1. Fetch — RSS feeds, APIs, health checks
2. Process — extract full text, deduplicate
3. Summarize — LLM per-article summaries
4. Publish — render HTML dashboard, terminal output
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

from .config import load_config
from .db import Database
from .economy.run import EconomyRun, run_economy
from .fetchers.art import fetch_daily_artwork
from .fetchers.crypto import fetch_all_crypto
from .fetchers.releases import ReleasesRun, RepoResult
from .fetchers.rss import fetch_all_feeds
from .http import make_client
from .processors.dates_ahead import DatesAheadRun, update_and_load
from .processors.dedup import deduplicate
from .processors.dedupe import find_duplicates
from .processors.extractor import extract_articles
from .processors.flags import FlagRun, load_flag_files, run_flags, with_flag_labels
from .processors.freshness import exclude_teasers, is_fresh, is_stale, lacks_event_date
from .processors.interest import filter_by_feed_minimum, load_interests
from .processors.lanes import (
    ReaderLaneDB,
    Sections,
    filter_lane,
    load_lanes_for_run,
    load_sections,
)
from .processors.posts import group_posts
from .processors.reading import build_pool, build_reading
from .publishers.html import render_dashboard
from .publishers.terminal import render_terminal
from .stories.store import StoryPlan, StoryRun
from .summarizers.claude_writer import WriterRun
from .summarizers.local import (
    extract_post,
    extraction_max_chars,
    select_balanced_articles,
    summarize_articles,
    truncate_text,
)
from .summarizers.writer import write_sections
from .validators.grounding import ValidatorRun

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("morning-brief")


# The stage timer's clock; tests monkeypatch it to simulate a slow run.
_clock = time.monotonic


class StageTimer:
    """Times consecutive pipeline stages: each ``lap`` closes the stage since the last one."""

    def __init__(self, clock=None) -> None:
        self._clock = clock or _clock  # resolved now, so a patched module clock is honoured
        self._start = self._last = self._clock()
        self.stages: dict[str, float] = {}

    def lap(self, stage: str) -> None:
        now = self._clock()
        self.stages[stage] = now - self._last
        self._last = now

    @property
    def total(self) -> float:
        return self._last - self._start

    def report(self, deadline_minutes: int) -> dict:
        """Log the one-line timing summary (plus a deadline warning); return the status payload."""
        stages = ", ".join(f"{name} {secs:.1f}s" for name, secs in self.stages.items())
        logger.info("Run timing: total %.1fs (%s)", self.total, stages)
        if self.total > deadline_minutes * 60:
            slowest = max(self.stages, key=self.stages.__getitem__)
            logger.warning(
                "Run took %.1fs, past the %d-minute deadline (RUN_DEADLINE_MINUTES); "
                "slowest stage: %s (%.1fs)",
                self.total,
                deadline_minutes,
                slowest,
                self.stages[slowest],
            )
        return {
            "total_s": round(self.total, 1),
            "stages": {name: round(secs, 1) for name, secs in self.stages.items()},
        }


def _write_status(data_dir: Path, status: str, message: str, **extra) -> None:
    """Write a JSON status file so health checks and alerting scripts can read it.

    Written to data/last_run.json — checked by scripts/healthcheck.sh.
    """
    status_path = data_dir / "last_run.json"
    payload = {
        "status": status,
        "message": message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **extra,
    }
    try:
        status_path.parent.mkdir(parents=True, exist_ok=True)
        status_path.write_text(json.dumps(payload, indent=2))
    except OSError as e:
        logger.warning("Could not write status file: %s", e)


TICKER_MAP_PATH = Path("config/ticker_map.toml")


def _load_ticker_map_or_none():
    """The ticker map, or None (logged) when it cannot be loaded; never raises."""
    from .publishers.signals import load_ticker_map

    try:
        return load_ticker_map(TICKER_MAP_PATH)
    except Exception:
        logger.exception("Ticker map unavailable; extraction asks for no ticker sentiment")
        return None


def _tickers_by_article(articles: list[dict], ticker_map) -> dict[int, list[str]]:
    """``{article_id: [symbols]}`` using the same alias matching as signal emission."""
    from .publishers.signals import match_articles_to_tickers

    out: dict[int, list[str]] = {}
    for symbol, matched in match_articles_to_tickers(articles, ticker_map).items():
        for article in matched:
            out.setdefault(article["id"], []).append(symbol)
    return out


def _emit_signals(config, db, todays: list[dict], lanes, ticker_map, timer: StageTimer) -> None:
    """Stage 2.6: emit per-ticker signals for atrade (optional, non-fatal — §2).

    Runs after extraction so ``direction`` can use the sentiment it stored. Never raises.
    """
    if config.signals_enabled:
        try:
            from .publishers.signals import emit_signals, load_ticker_map

            ticker_map = ticker_map or load_ticker_map(TICKER_MAP_PATH)
            articles = filter_lane(todays, "signals", lanes)
            emit_signals(
                articles=articles,
                ticker_map=ticker_map,
                signals_dir=config.signals_dir,
                universe_ref=ticker_map.universe_ref,
                sentiment=db.get_ticker_sentiment([a["id"] for a in articles]),
            )
        except Exception:
            logger.exception("Signal emission failed; pipeline continues")
    else:
        logger.debug("Signal emission disabled (set SIGNALS_ENABLED=true to enable)")
    timer.lap("signals")


async def _build_reading(config, reader_db, todays: list[dict], lanes, interests) -> list[dict]:
    """The Reading list (optional, non-fatal): [] on any failure or when disabled."""
    if config.reading_count <= 0:
        return []
    try:
        todays = exclude_teasers(todays)
        reader = reader_db.route(filter_lane(todays, "reader", lanes), include_reading=True)
        reading_lane = filter_lane(todays, "reading", lanes)
        extra = reader_db.get_extraction_details([a["id"] for a in reading_lane + reader])
        pool = build_pool(
            [{**a, "details": extra.get(a["id"], [])} for a in reader],
            [{**a, "details": extra.get(a["id"], [])} for a in reading_lane],
            interests,
        )
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        items = await build_reading(pool, interests, today, config.ollama, config.reading_count)
        logger.info("Reading: %d items from a pool of %d", len(items), len(pool))
        return items
    except Exception:
        logger.exception("Reading section failed; page renders without it")
        return []


def _load_story_matcher(config, db, today: str):
    """Story lifecycle for *today*, then a matcher over the open stories; None if off.

    Never raises: on any error the run continues as if the feature were off.
    """
    if not config.stories.enabled:
        return None
    try:
        from .stories import store
        from .stories.match import StoryMatcher

        cfg = config.stories
        store.update_lifecycle(db, today, cfg.dormant_days, cfg.close_days)
        return StoryMatcher.load(db, config)
    except Exception:
        logger.exception("Story threads unavailable this run; brief continues without them")
        return None


async def _stale_story_ids(config, matcher, results, by_id, sections) -> set[int]:
    """Ids of today's stale facts that match an active story (the freshness hook).

    Only stale extractions are looked at; with no active story no model call is made.
    Never raises.
    """
    if matcher is None or not matcher.has_active:
        return set()
    try:
        from .stories.match import section_id, stale_story_matches

        stale = []
        for result in results:
            extraction = result.extraction if result.success else None
            if not extraction or not is_stale(extraction, freshness_days=config.freshness_days):
                continue
            article = by_id[result.article_id]
            sid = extraction.get("section")
            if sections is None or sid not in sections.names:
                sid = section_id(article.get("category"), sections)
            elif sid is not None:
                sid = sections.resolve(sid)  # art's articles belong to Reading
            stale.append(
                {
                    "id": result.article_id,
                    "title": article.get("title", ""),
                    "summary": extraction.get("what_happened", ""),
                    "topic_keys": extraction.get("topic_keys") or [],
                    "_section": sid,
                }
            )
        return await stale_story_matches(matcher, stale)
    except Exception:
        logger.exception("Story freshness hook failed; stale facts are dropped as usual")
        return set()


async def _prepare_stories(
    config, reader_db, matcher, sections, today: str, run: StoryRun
) -> StoryPlan | None:
    """Match today's articles to stories and create new ones; None if off or on error."""
    if matcher is None:
        return None
    try:
        from .stories.match import prepare_stories

        return await prepare_stories(reader_db, config, matcher, sections, today, run)
    except Exception:
        logger.exception("Story matching failed; brief continues without stories")
        return None


async def _daily_art(config, db, today: str, writer_run: WriterRun, validator):
    """Today's art block (or None) and its report; never raises (see ``src/art/daily.py``).

    The plain fetcher is passed from this module so tests can stub the museum fetch.
    """
    from .art.daily import ArtRun, build_daily_art

    try:
        return await build_daily_art(
            config,
            db,
            today,
            plain_fetcher=fetch_daily_artwork,
            writer_run=writer_run,
            validator=validator,
        )
    except Exception:
        logger.exception("Art of the day failed; the page is built without art")
        return None, ArtRun(reason="error")


def _dates_ahead(config, db, candidates, sections, lanes, today: str, run: DatesAheadRun):
    """The Dates ahead entries to show (stored, pruned and loaded); [] if off or on error.

    No model calls. Never raises: on any error the page is built without the list.
    """
    try:
        return update_and_load(
            db,
            candidates,
            date.fromisoformat(today),
            days=config.dates_ahead_days,
            limit=config.dates_ahead_max,
            sections=sections,
            lanes=lanes,
            run=run,
        )
    except Exception:
        logger.exception("Dates ahead failed; the page is built without the list")
        return []


async def _fetch_stack_releases(config, run: ReleasesRun) -> list[RepoResult]:
    """Stage 1: the stack repos' release feeds; [] when off or on error. Never raises."""
    if config.stack_releases_max <= 0:
        return []
    try:
        from .fetchers.releases import fetch_releases, load_repos

        specs = load_repos(config.stack_releases_file)
        run.repos = len(specs)
        results = await fetch_releases(specs)
        run.failed = sum(1 for r in results if not r.ok)
        return results
    except Exception:
        logger.exception("Stack releases fetch failed; the page is built without them")
        return []


def _stack_lines(config, db, results, now: datetime, run: ReleasesRun) -> list[dict]:
    """The For the stack lines (no model calls, state not written); [] on any error."""
    try:
        from .fetchers.releases import build

        return build(db, results, now, config.stack_releases_max, run)
    except Exception:
        logger.exception("Stack releases failed; the page is built without them")
        return []


def _save_stack_state(db, results, lines: list[dict], now: datetime) -> None:
    """Record the shown releases; called only after the page is built. Never raises."""
    if not results:
        return
    try:
        from .fetchers.releases import save_state

        save_state(db, results, lines, now)
    except Exception:
        logger.exception("Stack releases state not saved; the next run shows them again")


async def _economy(config, db, client, run: EconomyRun):
    """Economy at a glance from public U.S. government data; None hides it. Never raises."""
    if not config.economy_enabled:
        logger.info("Economy block disabled (ECONOMY_ENABLED=false)")
        return None
    try:
        return await run_economy(db, client, datetime.now(timezone.utc).date(), run)
    except Exception:
        logger.exception("Economy block failed; the page is built without it")
        run.failed.append("economy")
        return None


async def run_pipeline() -> None:
    """Execute the full Morning Brief pipeline."""
    config = load_config()
    db = Database(config.database_path)
    data_dir = config.database_path.parent
    validator = ValidatorRun.from_config(config)

    try:
        db.connect()
        cleaned = db.cleanup_old_articles()
        if cleaned:
            logger.info("Retention cleanup: removed %d old articles", cleaned)
        start = datetime.now(timezone.utc)
        logger.info("Pipeline started at %s", start.isoformat())
        timer = StageTimer()

        # Feed lanes decide where each feed's articles are used (loaded once per run).
        lanes = load_lanes_for_run(config.feeds_overlay)
        sections: Sections | None
        try:
            sections = load_sections()
        except (OSError, ValueError):
            logger.exception("Sections file unusable; articles keep their feed's category")
            sections = None

        # Stage 1: Fetch all data sources in parallel
        logger.info("Stage 1: Fetching data sources...")

        stack_run = ReleasesRun()
        async with make_client() as client:
            releases_task = _fetch_stack_releases(config, stack_run)
            rss_task = fetch_all_feeds(
                config.feeds_path, lanes.extra_feeds, lanes.kinds, lanes.max_age_days
            )
            economy_run = EconomyRun()
            economy_task = _economy(config, db, client, economy_run)
            crypto_task = fetch_all_crypto(
                client,
                coingecko_key=config.api_keys.coingecko,
                etherscan_key=config.api_keys.etherscan,
            )

            raw_articles, economy, crypto_data, stack_results = await asyncio.gather(
                rss_task, economy_task, crypto_task, releases_task
            )

        logger.info("Fetched %d raw articles", len(raw_articles))

        # Store crypto data
        for point in crypto_data:
            extra_json = json.dumps(point.extra) if point.extra else None
            db.insert_market_data(
                symbol=point.symbol,
                data_type=point.data_type,
                value=point.value,
                change_pct=point.change_pct,
                extra_json=extra_json,
            )
        if crypto_data:
            logger.info("Stored %d crypto data points", len(crypto_data))

        timer.lap("fetch")

        # Stage 2: Process — extract and deduplicate
        logger.info("Stage 2: Processing articles...")
        raw_articles = group_posts(raw_articles, config.post_group_hours)
        extracted = await extract_articles(raw_articles)
        logger.info("Extracted %d articles", len(extracted))

        new_count = 0
        for article in deduplicate(extracted):
            inserted = db.insert_article(**article)
            if inserted:
                new_count += 1
        logger.info(
            "Stored %d new articles (%d duplicates skipped)", new_count, len(extracted) - new_count
        )

        timer.lap("process")

        # Stage 2.5: Score articles by relevance
        logger.info("Scoring articles by relevance...")
        from .processors.scorer import score_articles, select_top_articles

        todays = db.get_todays_articles()
        scored = score_articles(todays)
        for sa in scored:
            db.update_score(sa.article["id"], sa.score)
            sa.article["score"] = sa.score  # keep in-memory dicts in sync
        top = select_top_articles(scored)
        logger.info(
            "Scored %d articles, selected top %d for summarization",
            len(scored),
            len(top),
        )

        timer.lap("score")

        # Stage 2.6 (signal emission) runs after Stage 3, so it can use the per-ticker
        # sentiment the extraction call returns. See _emit_signals below.

        # Stage 2.7: EDGAR 8-K filings (optional, non-fatal; counts toward the run deadline)
        if config.filings_enabled:
            try:
                from .fetchers.edgar import fetch_filings

                filings_summary = await fetch_filings(config, db)
                logger.info(filings_summary.line())
            except Exception:
                logger.exception("Filings fetch failed; pipeline continues")
            timer.lap("filings")

            # Stage 2.8: extract numbers from new earnings releases (local model, non-fatal)
            try:
                from .processors.filing_facts import extract_filings

                facts_summary = await extract_filings(config, db)
                logger.info(facts_summary.line())
            except Exception:
                logger.exception("Filing facts extraction failed; pipeline continues")
            timer.lap("filings_extract")

            # Stage 2.9: emit signals-filings.json for atrade (non-fatal)
            try:
                from .publishers.signals import load_ticker_map
                from .publishers.signals_filings import emit_filings_signals

                emit_filings_signals(
                    db,
                    config.signals_dir,
                    load_ticker_map(Path("config/ticker_map.toml")),
                    config,
                )
            except Exception:
                logger.exception("Filings signal emission failed; pipeline continues")
            timer.lap("filings_emit")
        else:
            logger.debug("Filings fetch disabled (set FILINGS_ENABLED=true to enable)")

        # Stage 3: Summarize (requires Ollama — skips gracefully if unavailable)
        logger.info("Stage 3: Summarizing articles...")
        # Signals are emitted in the finally below, so every path reaches them: extraction
        # skipped, nothing selected, a failure here, or a run past its deadline.
        ticker_map = None
        missing_event_dates: list[int] = []  # facts saved with no parseable event_date
        # Saved extractions with their article (text included), for the Dates ahead list.
        dates_candidates: list[dict] = []
        story_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        story_run = StoryRun()
        story_matcher = _load_story_matcher(config, db, story_day)
        # Flag files (processors/flags.py): labels on the page and flags for a downstream
        # tool. They never change interest scores, selection or what the models see.
        flag_files = load_flag_files(config.link_dir)
        flag_run = FlagRun()
        try:
            unsummarized_all = db.get_unsummarized_articles()
            candidates = filter_lane(unsummarized_all, "reader", lanes)
            # Reading-lane feeds are extracted too: the Reading list needs their notes.
            have = {a["id"] for a in candidates}
            candidates += [
                a for a in filter_lane(unsummarized_all, "reading", lanes) if a["id"] not in have
            ]
            # Dedupe before selecting so duplicates never use an LLM call and the
            # freed slot is refilled from the category's next article.
            interests = with_flag_labels(load_interests(), flag_files)
            candidates = filter_by_feed_minimum(candidates, interests)
            duplicates = find_duplicates(candidates, config.dedupe_window_hours)
            db.mark_duplicates(duplicates)
            candidates = [a for a in candidates if a["id"] not in duplicates]
            unsummarized = select_balanced_articles(
                candidates,
                per_category=config.reader_max_per_category,
                total=config.reader_max_total,
                interests=interests,
            )
            logger.info("Found %d unsummarized articles (balanced selection)", len(unsummarized))

            # Tickers each signals-lane article matched, so the extraction call can also
            # return a per-ticker direction (no extra model call). Only with signals on.
            tickers_by_article: dict[int, list[str]] | None = None
            if config.signals_enabled and unsummarized:
                ticker_map = _load_ticker_map_or_none()
                if ticker_map is not None:
                    tickers_by_article = _tickers_by_article(
                        filter_lane(unsummarized, "signals", lanes), ticker_map
                    )

            if unsummarized:
                # Posts are their own extraction (no model call); the rest go to Ollama.
                is_post = [lanes.kind_for(a.get("source", "")) == "post" for a in unsummarized]
                post_results = [extract_post(a) for a, p in zip(unsummarized, is_post) if p]
                results, metrics = await summarize_articles(
                    config.ollama,
                    [a for a, p in zip(unsummarized, is_post) if not p],
                    tickers_by_article,
                )
                results = post_results + results
                by_id = {a["id"]: a for a in unsummarized}
                story_ids = await _stale_story_ids(config, story_matcher, results, by_id, sections)
                saved = 0
                for result in results:
                    if result.success and result.extraction:
                        extraction = result.extraction
                        if validator.mode != "off":
                            article = by_id[result.article_id]
                            cap = extraction_max_chars(config.ollama)
                            text = truncate_text(article.get("full_text", ""), cap)
                            source = f"{article.get('title', '')}\n{text}"
                            kept = validator.apply(
                                extraction["what_happened"], source, f"article {result.article_id}"
                            )
                            if not kept:
                                # Every sentence was ungrounded: leave the article out of the
                                # briefing (same flag as a failed extraction), save no summary.
                                db.mark_extraction_failed(result.article_id)
                                continue
                            # Details are held to the same source; the article stands or falls
                            # on what_happened alone.
                            details = [
                                d
                                for d in (
                                    validator.apply(
                                        d, source, f"article {result.article_id} detail"
                                    )
                                    for d in extraction["details"]
                                )
                                if d
                            ]
                            extraction = {**extraction, "what_happened": kept, "details": details}
                        if not is_fresh(
                            extraction,
                            by_id[result.article_id],
                            freshness_days=config.freshness_days,
                            active_story=lambda a: a.get("id") in story_ids,
                        ):
                            # Same flag as a failed extraction: out of the briefing, not retried.
                            db.mark_extraction_failed(result.article_id)
                            continue
                        if lacks_event_date(extraction):
                            missing_event_dates.append(result.article_id)
                        db.save_extraction(result.article_id, extraction, result.model)
                        dates_candidates.append(
                            {"article": by_id[result.article_id], "extraction": extraction}
                        )
                        saved += 1
                    elif result.extraction_failed:
                        db.mark_extraction_failed(result.article_id)
                logger.info("Saved %d summaries to database", saved)
                if missing_event_dates:
                    logger.info(
                        "Saved %d facts with no parseable event_date (kept): article ids %s",
                        len(missing_event_dates),
                        ", ".join(map(str, missing_event_dates)),
                    )
                if metrics.total_articles > 0:
                    logger.info(
                        "Summarization timing: %.1fs total, %.1f articles/min (%d/%d succeeded)",
                        metrics.total_seconds,
                        metrics.articles_per_minute,
                        metrics.succeeded,
                        metrics.total_articles,
                    )
        finally:
            timer.lap("summarize")
            _emit_signals(config, db, todays, lanes, ticker_map, timer)
            run_flags(config, db, lanes, flag_files, flag_run)  # never raises

        # Generate daily briefing (after summarization, before publish).
        # SUMMARY_WRITER=local (default) is the single local briefing; claude writes
        # per section and falls back to local (see summarizers/writer.py).
        logger.info("Generating daily briefing...")
        reader_db = ReaderLaneDB(db, lanes, sections)  # briefing reads reader-lane articles only
        writer_run = WriterRun()
        story_plan = await _prepare_stories(
            config, reader_db, story_matcher, sections, story_day, story_run
        )
        briefing = await write_sections(
            reader_db,
            config,
            validator,
            writer_run,
            stories=story_plan,
            story_run=story_run,
            interests=interests,
        )
        if briefing:
            logger.info("Daily briefing ready (%d chars)", len(briefing))
        else:
            logger.info("No briefing generated (writer unavailable or no summaries)")

        # Retrieve structured segment map for interactive HTML
        briefing_segments = None
        if briefing:
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            bref_record = db.get_briefing(today_str)
            briefing_segments = bref_record["segment_map"] if bref_record else None

        timer.lap("briefing")

        # Art of the day: themed from the written sections when Claude is available.
        # Never raises; no art means the page is built without the block.
        # Its time counts toward the publish stage, so the timing stages are unchanged.
        daily_art, art_run = await _daily_art(config, db, story_day, writer_run, validator)
        dates_run = DatesAheadRun()
        dates_ahead = _dates_ahead(
            config, db, dates_candidates, sections, lanes, story_day, dates_run
        )
        # For the stack: release lines from the feeds fetched in Stage 1 (never articles).
        stack_now = datetime.now(timezone.utc)
        stack = _stack_lines(config, db, stack_results, stack_now, stack_run)

        # Stage 4: Publish HTML dashboard
        logger.info("Stage 4: Rendering dashboard...")
        todays_all = db.get_todays_articles()
        all_articles = reader_db.get_todays_articles()
        reading_items = await _build_reading(config, reader_db, todays_all, lanes, interests)
        market = db.get_latest_market_data()
        health = db.get_latest_health_checks()

        output_path = config.output_dir / "dashboard.html"
        titles = sections.display_titles() if sections is not None else {}
        today_brief_id = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        render_dashboard(
            articles=all_articles,
            market_data=market,
            economy=economy,
            health_checks=health,
            art=daily_art,
            briefing=briefing,
            briefing_segments=briefing_segments,
            interests=interests,
            reading=reading_items,
            output_path=output_path,
            hmac_key=config.dashboard_hmac_key,
            brief_id=today_brief_id,
            contact_email=config.contact_email,
            show_headlines=config.headlines_list,
            section_titles=titles,
            dates_ahead=dates_ahead,
            stack=stack,
            page_max_kb=config.page_max_kb,
            research_url=config.research_url,
        )
        logger.info("Dashboard published with %d articles", len(all_articles))

        render_terminal(
            articles=all_articles,
            market_data=market,
            economy=economy,
            health_checks=health,
            art=daily_art,
            briefing=briefing,
            section_titles=titles,
            dates_ahead=dates_ahead,
            stack=stack,
        )
        # Only now that the page is built: a failed run must not lose releases.
        _save_stack_state(db, stack_results, stack, stack_now)

        # Stage 5: Deploy to gh-pages (if enabled)
        if config.deploy_enabled:
            logger.info("Stage 5: Deploying dashboard...")
            deploy_script = Path("scripts/deploy-dashboard.sh")
            if deploy_script.exists():
                result = subprocess.run(
                    [str(deploy_script), str(output_path)],
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0:
                    logger.info("Dashboard deployed to %s branch", config.deploy_branch)
                else:
                    logger.warning("Deploy failed: %s", result.stderr.strip())
            else:
                logger.warning("Deploy script not found at %s", deploy_script)
        else:
            logger.info("Deploy disabled (set DEPLOY_ENABLED=true to enable)")
        timer.lap("publish")

        logger.info(
            "Validator (%s): checked %d sentences, dropped %d (number=%d, name=%d, banned=%d)",
            validator.mode,
            validator.checked,
            sum(validator.dropped.values()),
            validator.dropped["number"],
            validator.dropped["name"],
            validator.dropped["banned"],
        )

        timing = timer.report(config.run_deadline_minutes)

        elapsed = (datetime.now(timezone.utc) - start).total_seconds()
        logger.info("Pipeline completed in %.1fs", elapsed)

        # Only claude runs add writer metadata, so the default status file is unchanged.
        writer_status = {}
        if config.writer.mode == "claude":
            writer_status["writer"] = writer_run.metadata()
        if writer_run.alerts:
            writer_status["alerts"] = writer_run.alerts
        if config.stories.enabled:
            writer_status["stories"] = story_run.metadata()

        _write_status(
            data_dir,
            status="ok",
            message=f"Pipeline completed in {elapsed:.1f}s",
            articles=len(all_articles),
            elapsed_seconds=round(elapsed, 1),
            validator=validator.metadata(),
            missing_event_date=len(missing_event_dates),
            timing=timing,
            art=art_run.metadata(),
            dates_ahead=dates_run.metadata(),
            releases=stack_run.metadata(),
            flags=flag_run.metadata(),
            economy=economy_run.metadata(),
            **writer_status,
        )

    except Exception as exc:
        logger.exception("Pipeline failed: %s", exc)
        _write_status(data_dir, status="error", message=str(exc))
        raise

    finally:
        db.close()


def main() -> None:
    """CLI entry point."""
    try:
        asyncio.run(run_pipeline())
    except KeyboardInterrupt:
        logger.info("Pipeline interrupted")
        sys.exit(130)


if __name__ == "__main__":
    main()
