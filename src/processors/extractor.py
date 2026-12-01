"""Article full-text extraction using trafilatura."""

from __future__ import annotations

import asyncio
import logging

import httpx
import trafilatura

from ..config import audit_min_words, min_body_words
from ..fetchers.rss import RawArticle, html_to_text
from ..http import make_client
from ..summarizers.schema import is_page_chrome

logger = logging.getLogger(__name__)

EXTRACT_TIMEOUT = 15.0
MAX_CONCURRENT = 5


async def extract_single(
    client: httpx.AsyncClient,
    article: RawArticle,
) -> dict | None:
    """Fetch and extract full text for a single article.

    Returns a dict ready for db.insert_article, or None on failure.

    A ``post`` uses its own text and never fetches the page. A ``newsletter`` whose
    feed content already has at least ``AUDIT_MIN_WORDS`` words uses that content;
    otherwise it is treated like an ``article``.
    """
    if article.kind == "post":
        text = html_to_text(article.content or article.summary)
        return _article_to_dict(article, text, is_post=True) if text else None
    if (
        article.kind == "newsletter"
        and article.content
        and len(article.content.split()) >= audit_min_words()
    ):
        return _article_to_dict(article, article.content)

    try:
        response = await client.get(article.url, timeout=EXTRACT_TIMEOUT)
        response.raise_for_status()
    except httpx.HTTPError as e:
        logger.debug("Failed to fetch article %s: %s", article.url, e)
        # Fall back to RSS summary if available
        full_text = article.summary
        if not full_text:
            return None
        return _article_to_dict(article, full_text, fetch_failed=True)

    extracted = _strip_page_chrome(trafilatura.extract(response.text))
    if not extracted:
        # Fall back to RSS summary
        extracted = article.summary

    if not extracted:
        logger.debug("No text extracted from %s", article.url)
        return None

    return _article_to_dict(article, extracted)


def _strip_page_chrome(text: str | None) -> str | None:
    """*text* without lines that only report the page's image, video or word counts."""
    if not text:
        return text
    return "\n".join(line for line in text.splitlines() if not is_page_chrome(line)) or None


def _article_to_dict(
    article: RawArticle, full_text: str, fetch_failed: bool = False, is_post: bool = False
) -> dict:
    """Convert a RawArticle + extracted text to a dict for db insertion.

    ``teaser_only`` is set when the page did not fetch or the body is under
    ``MIN_BODY_WORDS`` words; ``fetch_failed`` is stored in ``extraction_failed``.
    A ``post`` is short by design and never fetched, so it is never teaser-only.
    """
    import hashlib

    url_hash = hashlib.sha256(article.url.encode()).hexdigest()[:16]
    content_hash = hashlib.sha256(full_text.encode()).hexdigest()[:16] if full_text else None

    return {
        "url": article.url,
        "url_hash": url_hash,
        "title": article.title,
        "source": article.source,
        "category": article.category,
        "author": article.author,
        "published_at": article.published,
        "full_text": full_text,
        "content_hash": content_hash,
        "teaser_only": not is_post and (fetch_failed or len(full_text.split()) < min_body_words()),
        "fetch_failed": fetch_failed,
    }


async def extract_articles(raw_articles: list[RawArticle]) -> list[dict]:
    """Extract full text for all articles concurrently."""
    if not raw_articles:
        return []

    results: list[dict] = []

    async with make_client() as client:
        for i in range(0, len(raw_articles), MAX_CONCURRENT):
            batch = raw_articles[i : i + MAX_CONCURRENT]
            tasks = [extract_single(client, a) for a in batch]
            batch_results = await asyncio.gather(*tasks, return_exceptions=True)

            for result in batch_results:
                if isinstance(result, dict):
                    results.append(result)
                elif isinstance(result, Exception):
                    logger.debug("Extraction error: %s", result)

    logger.info("Extracted %d/%d articles", len(results), len(raw_articles))
    return results
