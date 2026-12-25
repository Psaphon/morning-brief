"""CLI entry point for Morning Brief.

Provides commands to run the pipeline and view the dashboard.
"""

from __future__ import annotations

import logging
import sys

import click

from .config import load_config
from .db import Database

logger = logging.getLogger(__name__)


@click.group()
def cli() -> None:
    """Morning Brief — automated morning intelligence dashboard."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _economy_from_db(config, db):
    """The economy block from stored observations (no fetch); None when off or thin."""
    if not config.economy_enabled:
        return None
    from datetime import datetime, timezone

    from .economy.run import build_from_db

    return build_from_db(db, datetime.now(timezone.utc).date())


def _reader_articles(config, db) -> list[dict]:
    """Today's articles as the pipeline shows them: reader lane, routed to sections.

    Routing keeps the Reading list and sections with ``into`` (art) out of the
    headline groups. Without a usable section list, the reader lane unrouted.
    """
    from .processors.lanes import ReaderLaneDB, load_lanes_for_run, load_sections

    try:
        sections = load_sections()
    except (OSError, ValueError):
        sections = None
    lanes = load_lanes_for_run(config.feeds_overlay)
    return ReaderLaneDB(db, lanes, sections).get_todays_articles()


@cli.command()
def run() -> None:
    """Run the full pipeline (fetch, process, summarize)."""
    import asyncio

    from .main import run_pipeline

    try:
        asyncio.run(run_pipeline())
    except KeyboardInterrupt:
        logger.info("Pipeline interrupted")
        sys.exit(130)


@cli.command()
@click.option("--output", "-o", type=click.Path(), help="Write HTML to file")
def dashboard(output: str | None) -> None:
    """Render the HTML dashboard from today's data."""
    from datetime import datetime, timezone
    from pathlib import Path

    from .publishers.html import render_dashboard

    config = load_config()
    db = Database(config.database_path)

    try:
        db.connect()
        articles = _reader_articles(config, db)
        market_data = db.get_latest_market_data()
        health_checks = db.get_latest_health_checks()
        art = db.get_todays_art()
        economy = _economy_from_db(config, db)

        if not articles and not market_data and not economy:
            click.echo("No data found. Run the pipeline first: python -m src.main")
            sys.exit(1)

        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        bref_record = db.get_briefing(today_str)
        briefing = bref_record["content"] if bref_record else None
        briefing_segments = bref_record["segment_map"] if bref_record else None

        output_path = Path(output) if output else config.output_dir / "dashboard.html"
        render_dashboard(
            articles=articles,
            market_data=market_data,
            economy=economy,
            health_checks=health_checks,
            art=art,
            briefing=briefing,
            briefing_segments=briefing_segments,
            output_path=output_path,
            hmac_key=config.dashboard_hmac_key,
            brief_id=today_str,
            contact_email=config.contact_email,
            page_max_kb=config.page_max_kb,
            research_url=config.research_url,
        )
        click.echo(f"Dashboard written to {output_path} ({len(articles)} articles)")

    finally:
        db.close()


@cli.command()
@click.option("--limit", "-n", default=5, help="Max articles per category")
def view(limit: int) -> None:
    """View today's briefing in the terminal."""
    from .publishers.terminal import render_terminal

    config = load_config()
    db = Database(config.database_path)

    try:
        db.connect()
        articles = _reader_articles(config, db)
        market_data = db.get_latest_market_data()
        health_checks = db.get_latest_health_checks()
        art = db.get_todays_art()
        economy = _economy_from_db(config, db)

        if not articles and not market_data and not economy:
            click.echo("No data found. Run the pipeline first: python -m src.main")
            sys.exit(1)

        render_terminal(
            articles=articles,
            market_data=market_data,
            economy=economy,
            health_checks=health_checks,
            art=art,
            max_articles_per_category=limit,
        )

    finally:
        db.close()


@cli.command()
@click.option("--days", "-d", default=7, show_default=True, help="Days of history to show")
def history(days: int) -> None:
    """View past daily briefings from the archive."""
    config = load_config()
    db = Database(config.database_path)

    try:
        db.connect()
        briefings = db.get_briefing_history(days=days)

        if not briefings:
            click.echo(f"No briefings found in the last {days} day(s).")
            return

        for entry in briefings:
            meta = entry["briefing_metadata"] or {}
            article_count = meta.get("article_count", "?")
            categories = ", ".join(meta.get("categories_covered", [])) or "—"
            top_sources = ", ".join(meta.get("top_sources", [])) or "—"
            click.echo(f"\n{'=' * 60}")
            click.echo(f"Date:        {entry['date']}")
            click.echo(f"Model:       {entry['model']}")
            click.echo(f"Generated:   {entry['generated_at']}")
            click.echo(f"Articles:    {article_count}")
            click.echo(f"Categories:  {categories}")
            click.echo(f"Top sources: {top_sources}")
            click.echo(f"{'=' * 60}")
            click.echo(entry["content"])

    finally:
        db.close()


@cli.command("audit-sources")
@click.option("--days", "-d", default=7, show_default=True, help="Days of feed items to audit")
def audit_sources(days: int) -> None:
    """Report per-feed extracted-text quality (read-only; reads the DB for Teaser%)."""
    import asyncio
    import os
    from pathlib import Path

    from .fetchers.rss import parse_feeds_md
    from .processors.lanes import load_lanes_for_run
    from .processors.source_audit import (
        apply_newest_dates,
        apply_teaser_shares,
        audit_feeds,
        load_paywall_markers,
        stored_newest_dates,
        stored_teaser_shares,
        write_report,
    )

    config = load_config()
    min_words = int(os.environ.get("AUDIT_MIN_WORDS", "150"))
    # Same feed set and kinds the pipeline uses: FEEDS.md plus overlay-added feeds,
    # each stamped with its kind so post feeds are judged as posts (ok-post).
    lanes = load_lanes_for_run(config.feeds_overlay)
    feeds = parse_feeds_md(config.feeds_path)
    known = {f["source"] for f in feeds}
    feeds += [dict(f) for f in lanes.extra_feeds if f["source"] not in known]
    for feed in feeds:
        feed["kind"] = lanes.kind_for(feed["source"])
    markers = load_paywall_markers()
    audits = asyncio.run(audit_feeds(feeds, days, min_words, markers))

    apply_teaser_shares(audits, stored_teaser_shares(config.database_path, days))
    apply_newest_dates(audits, stored_newest_dates(config.database_path))

    click.echo(
        f"{'Feed':<28} {'Items':>5} {'MedWords':>8} {'Short%':>7} "
        f"{'Paywall%':>8} {'Teaser%':>7} {'Errors':>6}  Verdict"
    )
    for a in audits:
        verdict = f"{a.verdict} (newest: {a.newest_item})" if a.verdict == "quiet" else a.verdict
        click.echo(
            f"{a.source[:28]:<28} {a.items:>5} {a.median_words:>8.0f} "
            f"{a.short_share * 100:>6.0f}% {a.paywall_share * 100:>7.0f}% "
            f"{a.teaser_share * 100:>6.0f}% {a.fetch_errors:>6}  {verdict}"
        )
    path = write_report(audits, Path("data"), days, min_words)
    click.echo(f"Wrote {path}")


def _check_date(ctx: click.Context, param: click.Parameter, value: str | None) -> str:
    from datetime import datetime, timezone

    if value is None:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        return datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise click.BadParameter("use YYYY-MM-DD") from None


@cli.command()
@click.option("--model", help="Local Ollama model to score, e.g. gemma4:e4b")
@click.option("--date", "date", callback=_check_date, help="UTC date to score (default: today)")
@click.option(
    "--qualifiers",
    is_flag=True,
    help="Score qualifier capture of the extraction on the fixture articles instead.",
)
@click.option(
    "--fixtures",
    type=click.Path(exists=True, file_okay=False),
    help="Qualifier fixture directory (default: tests/fixtures/v2/qualifiers).",
)
def bakeoff(model: str | None, date: str, qualifiers: bool, fixtures: str | None) -> None:
    """Score a local model's section writing against the day's stored Claude sections.

    Reruns each section on MODEL with the same input, citation format and chunk validator
    as the Claude writer. Publishes nothing, saves no briefing and makes no Claude API call.

    With --qualifiers, runs the real extraction (MODEL, default OLLAMA_MODEL) on the
    synthetic fixture articles and prints its qualifier capture and precision next to a
    control arm that returns each article's own sentences. --date is not used.
    """
    import asyncio
    from pathlib import Path

    from .processors.interest import load_interests
    from .summarizers.bakeoff import BakeoffError, format_table, run_bakeoff, write_report

    config = load_config()
    if qualifiers:
        from .summarizers.bakeoff import (
            QUALIFIER_FIXTURES,
            format_qualifier_table,
            run_qualifier_bakeoff,
        )

        directory = Path(fixtures) if fixtures else QUALIFIER_FIXTURES
        try:
            report = asyncio.run(
                run_qualifier_bakeoff(config, model or config.ollama.model, directory)
            )
        except BakeoffError as e:
            click.echo(str(e), err=True)
            sys.exit(1)
        click.echo(format_qualifier_table(report))
        return
    if not model:
        raise click.UsageError("Missing option '--model'.")
    db = Database(config.database_path)
    try:
        db.connect()
        report = asyncio.run(run_bakeoff(db, config, model, date, load_interests()))
    except BakeoffError as e:
        click.echo(str(e), err=True)
        sys.exit(1)
    finally:
        db.close()

    click.echo(format_table(report))
    click.echo(f"Wrote {write_report(report, Path('data'))}")


@cli.command()
@click.argument("fixture", type=click.Path(exists=True, dir_okay=False))
def validate(fixture: str) -> None:
    """Run the filler rules over a fixture file and check which sentences are dropped.

    The fixture lists cited extractions and paragraphs of sentences, each marked with the
    rule expected to drop it (``flag``) or null for a control. Exits 1 on any mismatch.
    """
    import json
    from pathlib import Path

    from .validators.rules import validate_filler

    data = json.loads(Path(fixture).read_text(encoding="utf-8"))
    extractions = data.get("extractions", {})
    mismatches = 0
    for paragraph in data["paragraphs"]:
        sentences = paragraph["sentences"]
        cited = [extractions[i] for i in paragraph.get("cited", [])]
        result = validate_filler(" ".join(s["text"] for s in sentences), cited)
        dropped = {d.sentence: d.reason for d in result.dropped}
        for item in sentences:
            actual = dropped.get(item["text"])
            expected = item.get("flag")
            status = "ok" if actual == expected else "MISMATCH"
            mismatches += status != "ok"
            click.echo(f"{status}: {'drop(' + actual + ')' if actual else 'keep'} {item['text']}")
    if mismatches:
        click.echo(f"{mismatches} sentence(s) did not match their flag", err=True)
        sys.exit(1)


@cli.group()
def filings() -> None:
    """Filings lane: SEC EDGAR 8-K filings."""


@filings.command("fetch")
def filings_fetch() -> None:
    """Fetch new 8-Ks for the universe's stocks from EDGAR and store them.

    Needs CONTACT_EMAIL; without it nothing is requested and the exit code is still 0.
    Works whether or not FILINGS_ENABLED is set (that only gates the daily run).
    """
    import asyncio

    from .fetchers.edgar import fetch_filings

    config = load_config()
    db = Database(config.database_path)
    try:
        db.connect()
        summary = asyncio.run(fetch_filings(config, db))
    finally:
        db.close()
    click.echo(summary.line())


@filings.command("extract")
@click.option(
    "--redo",
    is_flag=True,
    help="Re-extract every stored 2.02 and 7.01/8.01 filing, not just new ones.",
)
def filings_extract(redo: bool) -> None:
    """Extract and verify figures from 2.02 and 7.01/8.01 filings (local model).

    Oldest first, so rev_accel and guidance changes can find earlier rows. Prints one
    summary line. Works whether or not FILINGS_ENABLED is set.
    """
    import asyncio

    from .processors.filing_facts import extract_filings

    config = load_config()
    db = Database(config.database_path)
    try:
        db.connect()
        summary = asyncio.run(extract_filings(config, db, redo=redo))
    finally:
        db.close()
    click.echo(summary.line())


@filings.command("emit")
def filings_emit() -> None:
    """Write signals-filings.json from stored filings and facts (manual run).

    Works whether or not FILINGS_ENABLED is set. Prints the path, or a notice if nothing
    was written.
    """
    from pathlib import Path

    from .publishers.signals import load_ticker_map
    from .publishers.signals_filings import emit_filings_signals

    config = load_config()
    db = Database(config.database_path)
    try:
        db.connect()
        path = emit_filings_signals(
            db, config.signals_dir, load_ticker_map(Path("config/ticker_map.toml")), config
        )
    finally:
        db.close()
    click.echo(f"Wrote {path}" if path else "No filings signals written (see log)")


def _check_since(ctx: click.Context, param: click.Parameter, value: str | None) -> str | None:
    """--since as YYYY-MM-DD; unset stays None so FILINGS_BACKFILL_SINCE applies."""
    return None if value is None else _check_date(ctx, param, value)


@filings.command("backfill")
@click.option(
    "--since", "since", callback=_check_since, help="Earliest acceptance date (YYYY-MM-DD)."
)
@click.option("--ignore-window", is_flag=True, help="Run outside BACKFILL_WINDOW_UTC (supervised).")
@click.option("--counts", is_flag=True, help="Print the review counts from the DB; no fetching.")
def filings_backfill(since: str | None, ignore_window: bool, counts: bool) -> None:
    """Backfill historical earnings 8-Ks, extract facts, write filings-history.jsonl.

    Resumable: stored accessions and facts rows are skipped. Only runs inside
    BACKFILL_WINDOW_UTC unless --ignore-window is given; --since defaults to
    FILINGS_BACKFILL_SINCE. Needs CONTACT_EMAIL (exit code 0 without it).
    """
    import asyncio
    from pathlib import Path

    from .processors.filings_backfill import backfill_counts, run_backfill

    config = load_config()
    db = Database(config.database_path)
    try:
        db.connect()
        if counts:
            from .publishers.signals import load_ticker_map

            ticker_map = load_ticker_map(Path("config/ticker_map.toml"))
            click.echo(backfill_counts(db, ticker_map, config))
            return
        try:
            summary = asyncio.run(
                run_backfill(config, db, since=since, ignore_window=ignore_window)
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
    finally:
        db.close()
    if not summary.outside_window:
        click.echo(summary.line())


@cli.group()
def stories() -> None:
    """Story threads: list, close, pin and rename persistent stories."""


def _utc_today() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _story_db() -> Database:
    db = Database(load_config().database_path)
    db.connect()
    return db


def _unknown_story(slug: str) -> click.ClickException:
    return click.ClickException(f"No story with slug {slug!r} (see `stories list`).")


@stories.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include closed stories.")
def stories_list(show_all: bool) -> None:
    """List stories: slug, status, day, items, title (pinned first)."""
    from .stories import store

    db = _story_db()
    try:
        statuses = store.STATUSES if show_all else ("active", "dormant")
        found = store.list_stories(db, statuses)
        if not found:
            click.echo("No stories.")
            return
        today = _utc_today()
        for s in found:
            pin = "*" if s.pinned else " "
            click.echo(
                f"{pin} {s.slug:<40} {s.status:<8} {s.section:<12} "
                f"Day {s.day(today):<4} {s.items:>3} items  {s.title}"
            )
    finally:
        db.close()


@stories.command("close")
@click.argument("slug")
def stories_close(slug: str) -> None:
    """Close a story: it is never matched or written again."""
    from .stories import store

    db = _story_db()
    try:
        if not store.close(db, slug, _utc_today()):
            raise _unknown_story(slug)
        click.echo(f"Closed {slug}.")
    finally:
        db.close()


@stories.command("pin")
@click.argument("slug")
@click.option("--unpin", is_flag=True, help="Remove the pin instead.")
def stories_pin(slug: str, unpin: bool) -> None:
    """Pin a story: written first, and never dormant or closed by age."""
    from .stories import store

    db = _story_db()
    try:
        if not store.pin(db, slug, _utc_today(), pinned=not unpin):
            raise _unknown_story(slug)
        click.echo(f"{'Unpinned' if unpin else 'Pinned'} {slug}.")
    finally:
        db.close()


@stories.command("rename")
@click.argument("slug")
@click.argument("title")
def stories_rename(slug: str, title: str) -> None:
    """Change a story's title (the slug stays the same)."""
    from .stories import store

    db = _story_db()
    try:
        try:
            found = store.rename(db, slug, title)
        except ValueError as e:
            raise click.ClickException(str(e)) from None
        if not found:
            raise _unknown_story(slug)
        click.echo(f"Renamed {slug}.")
    finally:
        db.close()


@cli.command()
def deploy() -> None:
    """Deploy the latest dashboard to gh-pages branch."""
    import subprocess
    from pathlib import Path

    config = load_config()
    dashboard = config.output_dir / "dashboard.html"
    script = Path("scripts/deploy-dashboard.sh")

    if not dashboard.exists():
        click.echo(f"Dashboard not found at {dashboard}. Run the pipeline first.")
        sys.exit(1)

    if not script.exists():
        click.echo(f"Deploy script not found at {script}.")
        sys.exit(1)

    result = subprocess.run([str(script), str(dashboard)], text=True)
    sys.exit(result.returncode)


if __name__ == "__main__":
    cli()
