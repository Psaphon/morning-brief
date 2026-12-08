"""RSS feed fetcher for Morning Brief.

Parses the FEEDS.md registry, fetches all feeds concurrently via httpx,
and returns raw article dicts ready for processing.
"""

from __future__ import annotations

import asyncio
import calendar
import html
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import feedparser
import httpx

from ..http import make_client

logger = logging.getLogger(__name__)

# Timeout for individual feed fetches
FETCH_TIMEOUT = 30.0
MAX_CONCURRENT = 10


@dataclass
class RawArticle:
    """An article as fetched from an RSS feed, before processing."""

    url: str
    title: str
    source: str
    category: str
    author: str | None = None
    published: str | None = None
    summary: str | None = None  # RSS-provided summary, not LLM
    content: str | None = None  # entry's content:encoded, HTML stripped to text
    kind: str = "article"  # article | post | newsletter (from the lanes config)


_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|br|li|ul|ol|h[1-6]|blockquote|tr)\b[^>]*>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")


def _title_from_text(value: str | None, limit: int = 100) -> str:
    """A title for an untitled entry: its text's first line, cut to *limit* characters.

    Bluesky and Mastodon profile feeds carry no <title> on posts, only the post text.
    """
    text = html_to_text(value).strip()
    first = text.splitlines()[0].strip() if text else ""
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def html_to_text(value: str | None) -> str:
    """Strip tags from feed HTML; block tags become line breaks, entities are decoded."""
    if not value:
        return ""
    text = _BLOCK_TAG_RE.sub("\n", value)
    text = html.unescape(_TAG_RE.sub("", text))
    lines = (" ".join(line.split()) for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def parse_feeds_md(feeds_path: Path) -> list[dict[str, str]]:
    """Parse FEEDS.md to extract feed URLs and metadata.

    Reads only the ``## RSS Feeds`` section (up to the next ``## `` heading), so
    the API and MCP tables are never treated as feeds.
    Returns list of {source, url, category} dicts.
    """
    if not feeds_path.exists():
        logger.warning("Feeds file not found: %s", feeds_path)
        return []

    text = feeds_path.read_text()
    feeds: list[dict[str, str]] = []

    current_category = "uncategorized"
    # Rows count until a `## ` heading other than `## RSS Feeds` (a file with no
    # `## ` headings is read whole).
    in_rss_section = True

    # Match ### headings for category
    # Match table rows with backtick-wrapped URLs
    for line in text.splitlines():
        section_match = re.match(r"^##\s+(.+)", line)
        if section_match:
            in_rss_section = section_match.group(1).strip().lower() == "rss feeds"
            continue
        if not in_rss_section:
            continue

        heading_match = re.match(r"^###\s+(.+)", line)
        if heading_match:
            current_category = heading_match.group(1).strip()
            continue

        # Match: | Source Name | `https://...` | status | notes |
        row_match = re.match(
            r"\|\s*([^|]+?)\s*\|\s*`(https?://[^`]+)`\s*\|\s*(\w+)\s*\|",
            line,
        )
        if row_match:
            source = row_match.group(1).strip()
            url = row_match.group(2).strip()
            status = row_match.group(3).strip()

            # Skip broken/deprecated feeds
            if status in ("broken", "deprecated"):
                continue

            feeds.append(
                {
                    "source": source,
                    "url": url,
                    "category": current_category,
                }
            )

    logger.info("Parsed %d feeds from %s", len(feeds), feeds_path)
    return feeds


def _within_days(entry: Any, days: int) -> bool:
    """True if *entry* is dated within the last *days* days; an undated entry is not."""
    stamp = entry.get("published_parsed") or entry.get("updated_parsed")
    return bool(stamp) and time.time() - calendar.timegm(stamp) <= days * 86400


async def fetch_feed(
    client: httpx.AsyncClient,
    feed_info: dict[str, str],
) -> list[RawArticle]:
    """Fetch and parse a single RSS feed. Returns articles or empty list on error."""
    url = feed_info["url"]
    source = feed_info["source"]
    category = feed_info["category"]
    kind = feed_info.get("kind", "article")

    try:
        response = await client.get(url, timeout=FETCH_TIMEOUT)
        response.raise_for_status()
    except httpx.HTTPError as e:
        logger.warning("Failed to fetch %s (%s): %s", source, url, e)
        return []

    parsed = feedparser.parse(response.text)

    if parsed.bozo and not parsed.entries:
        logger.warning("Malformed feed from %s: %s", source, parsed.bozo_exception)
        return []

    max_age = feed_info.get("max_age_days")
    articles: list[RawArticle] = []
    for entry in parsed.entries:
        if max_age and not _within_days(entry, int(max_age)):
            continue
        link = entry.get("link", "")
        title = entry.get("title", "") or _title_from_text(entry.get("summary"))
        if not link or not title:
            continue

        entry_content = entry.get("content")
        content = html_to_text(entry_content[0].get("value")) if entry_content else None

        articles.append(
            RawArticle(
                url=link,
                title=title.strip(),
                source=source,
                category=category,
                author=entry.get("author"),
                published=entry.get("published"),
                summary=entry.get("summary"),
                content=content or None,
                kind=kind,
            )
        )

    logger.info("Fetched %d articles from %s", len(articles), source)
    return articles


async def fetch_all_feeds(
    feeds_path: Path,
    extra_feeds: list[dict[str, str]] | None = None,
    kinds: Mapping[str, str] | None = None,
    max_age_days: Mapping[str, int] | None = None,
) -> list[RawArticle]:
    """Fetch all RSS feeds concurrently and return combined articles.

    *extra_feeds* (``{source, url, category}``, e.g. from the lanes overlay) are
    fetched along with the FEEDS.md feeds; a source already listed there is skipped.
    *kinds* maps a source to its feed kind (``post``, ``newsletter``); the default is ``article``.
    *max_age_days* maps a source to its age limit: its older or undated entries are left out.
    """
    feed_list = parse_feeds_md(feeds_path)
    known = {f["source"] for f in feed_list}
    feed_list += [f for f in extra_feeds or [] if f["source"] not in known]
    if not feed_list:
        return []
    if kinds:
        feed_list = [
            {**f, "kind": kinds.get(f["source"], f.get("kind", "article"))} for f in feed_list
        ]

    if max_age_days:
        feed_list = [{**f, "max_age_days": max_age_days.get(f["source"])} for f in feed_list]

    all_articles: list[RawArticle] = []

    async with make_client() as client:
        # Fetch in batches to respect rate limits
        for i in range(0, len(feed_list), MAX_CONCURRENT):
            batch = feed_list[i : i + MAX_CONCURRENT]
            tasks = [fetch_feed(client, feed) for feed in batch]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for result in results:
                if isinstance(result, list):
                    all_articles.extend(result)
                elif isinstance(result, Exception):
                    logger.warning("Feed batch error: %s", result)

    logger.info("Total: %d articles from %d feeds", len(all_articles), len(feed_list))
    return all_articles
