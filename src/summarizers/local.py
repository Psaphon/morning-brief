"""Local LLM summarizer — Ollama (default model in config.py).

Sends unsummarized articles to an Ollama instance, gets back schema-validated
JSON facts per article, and stores them in the database.

Ollama API docs: POST /api/generate with model, prompt, stream=false.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import httpx

from ..config import OllamaConfig
from ..http import make_client
from ..processors.freshness import exclude_teasers, relative_when, when_grounding
from ..processors.interest import (
    Interests,
    filter_by_feed_minimum,
    interest_score,
    order_by_interest,
)
from ..validators.attribution import validate_attribution
from ..validators.grounding import ValidatorRun
from ..validators.qualifiers import condition_lines, validate_qualifiers
from ..validators.rules import validate_filler
from ..validators.tone import validate_tone
from .budget import fit_articles
from .schema import (
    BASE_EXTRACTION_SCHEMA,
    EXTRACTION_SCHEMA,
    ExtractionError,
    parse_extraction,
    trim_words,
)

if TYPE_CHECKING:
    from ..db import Database

logger = logging.getLogger(__name__)

# Default cap on input text for callers of truncate_text. Extraction sizes its own
# cap from the configured context window (see extraction_max_chars).
MAX_INPUT_CHARS = 12_000  # ~3000 tokens at ~4 chars/token

# Tokens reserved for the extraction prompt template, title and metadata.
PROMPT_RESERVE_TOKENS = 600
MIN_INPUT_CHARS = 1_000

# How many articles to summarize per batch before pausing
BATCH_SIZE = 5
BATCH_PAUSE_SECONDS = 1.0

# Ollama API timeout — summarizing a long article can take a while
REQUEST_TIMEOUT = 120.0

# Longer timeout for briefing — one call with larger context
BRIEFING_TIMEOUT = 300.0

# Output allowance of a briefing or local section call; its input budget is the rest of
# BRIEFING_NUM_CTX.
BRIEFING_NUM_PREDICT = 1500

# JSON schema passed as Ollama's ``format``: the model's output is constrained to
# it, so a quote inside a segment's text is always escaped. Without it, gemma4
# wrote "atmospheric river," unescaped mid-string and the 2026-11-19 briefing
# fell back to plain text with no segments.
BRIEFING_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "segments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "text": {"type": "string"},
                    "source_article_ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["topic", "text", "source_article_ids"],
            },
        },
    },
    "required": ["segments"],
}

# Retry config
MAX_RETRIES = 2
RETRY_DELAY = 3.0

# Marks a per-article extraction request (the test stub keys on it).
EXTRACTION_MARKER = "extract the facts from the following news article"

EXTRACTION_PROMPT = """You are a careful news analyst. Read the article below and \
extract the facts from the following news article as JSON.

Rules:
- Facts only: who did what, the figures, and when. No evaluation, opinion, or impact language.
- Copy names, tokens and companies exactly as written in the article.
- Copy figures exactly as written, with their units.
- entities and numbers: at most 10 each, the ones what_happened depends on first. No repeats.
- what_happened: at most 2 sentences.
- details: up to 4 more facts from the article (figures, who, when, what's next), each one \
sentence, no repeats of what_happened, facts only.
- Never state facts about the article itself (its source, site, category, publish date, \
author byline, score or points) or its page chrome (image, photo, video or word counts, \
"66 images, 0 videos"). Only facts about the events it reports. If there are no more \
facts, return fewer details or none.
- event_date: the date the event happened (or will happen) as YYYY-MM-DD, not the date the \
article was published, or null if the article gives none. Resolve relative dates \
("yesterday", "next Friday") against the published date.
- people: every person named in what_happened, details or claims, as {{name, role}}. Take the \
role (job, title or relationship, e.g. "Senate minority leader") from the article; use "" if \
the article gives none. Never guess a role.
- claims: up to 6 statements that someone made, as {{text, kind, speaker, subject}}. kind is \
"quoted" (their words), "reported" (said, claimed, announced, according to) or "stated" (the \
article asserts it itself). speaker is who said it, exactly as named in the article, and is \
required for quoted and reported. subject is who or what the statement is about ("" if none). \
A statement about someone else's actions has that person as subject, not as speaker.
- tone and neutral (on each claim): tone is "evaluative" when the source sentence uses loaded \
or judgmental wording (for example "X doubled down on <loaded description>"), else "neutral". \
For an evaluative claim, neutral is the same claim stated as a concrete action with no \
judgment ("X announced <concrete action>"); use "" when tone is neutral. This applies the \
same way whoever the subject is. Keep the loaded words only in text, as the source's wording.
- qualified_numbers: up to 5 figures that come with a condition, as {{number, qualifier}}, \
both copied from the article (qualifier at most 8 words). A condition is wording such as \
proposed, requested, pending, if approved, estimated, forecast, up to, already paid, per year, \
over ten years or alleged. Example: "Port Vela would spend up to $3 million on the pier" gives \
{{"number": "$3 million", "qualifier": "up to"}}. A description of what the figure counts is \
not a condition. Use [] if no figure has one.
- section: where a reader would look for this story, by what it is about and not by the \
source: us-politics, florida-politics, world-news, crypto, software-dev, art, science-space, \
sports, reading (essays, long reads, book and culture pieces) or drop (no national or \
interest relevance, such as a local crime report).
  AI labs, AI models and AI policy go to software-dev, even when the feed is a crypto feed. \
crypto means blockchain, tokens and exchanges only.
- kind: "news" (reports an event), "promo" (ads, discounts, sponsored or membership offers), \
"opinion" (a columnist's or author's view) or "essay" (history or explainer with no news \
event). When unsure, use "news".
- status: "happened", "scheduled" (still to come) or "ongoing".
- topic_keys: 3 to 6 short keys that identify this specific story, not its subject: proper \
names and specific terms copied from the article (for example "Example Bay bridge", \
"harbor strike"). Never broad subjects such as "politics", "AI", "economy" or "crypto".
- is_roundup: true ONLY if the article is a list of separate, unrelated news items under one \
headline, such as "Morning briefing", "5 things to know today" or "Theme park news: A, B and C". \
One story told with background, several people, places, figures or reactions is NOT a roundup: \
use false. When unsure, use false.

Article title: {title}
Source: {source}
Category: {category}
Published: {published}

Article text:
{text}
"""


# Added to the prompt only when the article matched tickers (signals enabled).
TICKER_SENTIMENT_INSTRUCTION = (
    "- ticker_sentiment: an object with one entry for each of these tickers: {tickers}. "
    "Use -1 if the article is bad news for that company, 0 if neutral or the company is only "
    "mentioned, 1 if it is good news. Use only those tickers and only the integers -1, 0 or 1.\n"
)


def _with_ticker_instruction(prompt: str, tickers: list[str]) -> str:
    """Insert the ticker_sentiment rule at the end of the rules, before the article block."""
    marker = "\nArticle title:"
    head, sep, tail = prompt.partition(marker)
    rule = TICKER_SENTIMENT_INSTRUCTION.format(tickers=", ".join(tickers))
    return head.rstrip("\n") + "\n" + rule + sep + tail


@dataclass
class SummaryResult:
    """Result of extracting facts from a single article.

    ``summary`` is the trimmed ``what_happened``. ``extraction`` is the validated
    extraction dict on success. ``extraction_failed`` is set only when the model
    replied twice with an invalid extraction (not for timeouts or HTTP errors,
    which are worth retrying on the next run).
    """

    article_id: int
    summary: str
    model: str
    elapsed_seconds: float
    success: bool
    error: str | None = None
    extraction: dict | None = None
    extraction_failed: bool = False


@dataclass
class BatchMetrics:
    """Aggregate timing and throughput stats for a summarization batch."""

    total_articles: int
    succeeded: int
    failed: int
    total_seconds: float
    articles_per_minute: float


def select_balanced_articles(
    articles: list[dict],
    per_category: int = 8,
    total: int = 50,
    interests: Interests | None = None,
) -> list[dict]:
    """Select articles for summarization using category-balanced round-robin.

    Picks up to `per_category` articles per category (highest-scored first),
    then caps the overall result at `total`. Input should already be sorted by
    score descending (as returned by ``Database.get_unsummarized_articles``).

    Args:
        articles: Candidate articles, pre-sorted by score descending.
        per_category: Maximum articles to take from any single category.
        total: Hard cap on the total number of articles returned.
        interests: Operator interests. When non-empty, articles from feeds with
            ``min_interest`` that score below it are dropped, and each category is
            ordered by interest score, then by the existing order. When None or
            empty, selection is unchanged.

    Returns:
        Balanced list of articles, sorted by score descending, length <= total.
    """
    if interests:
        articles = filter_by_feed_minimum(articles, interests)
        interest_of = {id(a): interest_score(a, interests) for a in articles}
        articles = sorted(articles, key=lambda a: interest_of[id(a)], reverse=True)

    by_category: dict[str, list[dict]] = {}
    for article in articles:
        cat = article.get("category", "")
        by_category.setdefault(cat, []).append(article)

    selected: list[dict] = []
    for cat_articles in by_category.values():
        selected.extend(cat_articles[:per_category])

    if interests:
        # Interest first, so the total cap never cuts an interest match for a
        # higher-scored article the operator didn't ask for.
        selected.sort(key=lambda a: (interest_of[id(a)], a.get("score") or 0), reverse=True)
    else:
        selected.sort(key=lambda a: a.get("score") or 0, reverse=True)
    return selected[:total]


def truncate_text(text: str, max_chars: int = MAX_INPUT_CHARS) -> str:
    """Truncate article text to fit within model context.

    Tries to break at a sentence boundary near the limit.
    """
    if len(text) <= max_chars:
        return text

    # Find the last sentence boundary before the limit
    truncated = text[:max_chars]
    for sep in (". ", ".\n", "! ", "? "):
        last = truncated.rfind(sep)
        if last > max_chars * 0.8:  # Don't cut too aggressively
            return truncated[: last + 1]

    # No good boundary found, just cut at the limit
    return truncated + "..."


async def check_ollama_available(client: httpx.AsyncClient, config: OllamaConfig) -> bool:
    """Check if Ollama is running and the model is available."""
    try:
        resp = await client.get(f"{config.host}/api/tags", timeout=10.0)
        resp.raise_for_status()
        models = resp.json().get("models", [])
        model_names = [m.get("name", "") for m in models]

        # Ollama model names can include ":latest" suffix
        base_model = config.model.split(":")[0]
        available = any(base_model in name for name in model_names)

        if not available:
            logger.warning(
                "Model '%s' not found in Ollama. Available: %s",
                config.model,
                ", ".join(model_names) or "(none)",
            )
            logger.warning("Pull it with: ollama pull %s", config.model)
        return available
    except httpx.HTTPError as e:
        logger.warning("Ollama not reachable at %s: %s", config.host, e)
        return False


def extraction_max_chars(config: OllamaConfig) -> int:
    """Article-text cap so prompt + output fit the context window."""
    room = config.num_ctx - config.extract_num_predict - PROMPT_RESERVE_TOKENS
    return max(MIN_INPUT_CHARS, room * config.chars_per_token)


def _published_date(article: dict) -> str:
    """The article's published date (else fetched date) as YYYY-MM-DD, or 'unknown'."""
    stamp = article.get("published_at") or article.get("fetched_at") or ""
    return stamp[:10] or "unknown"


POST_MAX_WORDS = 120


def extract_post(article: dict) -> SummaryResult:
    """Extraction for a ``post`` article without a model call.

    The post text, trimmed, is ``what_happened``; every other field is empty.
    """
    what = trim_words(article.get("full_text") or "", POST_MAX_WORDS)
    if not what:
        return SummaryResult(
            article_id=article["id"],
            summary="",
            model="post",
            elapsed_seconds=0.0,
            success=False,
            error="Post has no text",
            extraction_failed=True,
        )
    extraction = {
        "what_happened": what,
        "details": [],
        "entities": [],
        "numbers": [],
        "event_date": None,
        "status": "happened",
        "is_roundup": False,
        "qualified_numbers": [],
    }
    return SummaryResult(
        article_id=article["id"],
        summary=what,
        model="post",
        elapsed_seconds=0.0,
        success=True,
        extraction=extraction,
    )


async def summarize_single(
    client: httpx.AsyncClient,
    config: OllamaConfig,
    article: dict,
    tickers: list[str] | None = None,
) -> SummaryResult:
    """Extract validated JSON facts from a single article via Ollama.

    *tickers* (optional, non-empty) are the tickers the article matched; the prompt then
    also asks for ``ticker_sentiment`` for them. Without them the request is unchanged.

    A reply that is not a valid extraction is retried once; a second invalid reply
    returns a result with ``extraction_failed`` set. The raw article text is never
    used as a fallback summary.
    """
    article_id = article["id"]
    title = article.get("title", "Untitled")
    source = article.get("source", "Unknown")
    category = article.get("category", "General")
    full_text = article.get("full_text", "")

    if not full_text or len(full_text.strip()) < 100:
        return SummaryResult(
            article_id=article_id,
            summary="Insufficient content for summary.",
            model=config.model,
            elapsed_seconds=0.0,
            success=False,
            error="Article text too short",
        )

    text = truncate_text(full_text, extraction_max_chars(config))
    prompt = EXTRACTION_PROMPT.format(
        title=title,
        source=source,
        category=category,
        published=_published_date(article),
        text=text,
    )
    tickers = list(tickers) if tickers else []
    if tickers:
        prompt = _with_ticker_instruction(prompt, tickers)

    start = time.monotonic()
    transport_attempts = 0
    invalid_replies = 0

    while True:
        try:
            resp = await client.post(
                f"{config.host}/api/generate",
                json={
                    "model": config.model,
                    "prompt": prompt,
                    "stream": False,
                    # Thinking models (gemma4) reason before answering unless told not to:
                    # slower, and it eats num_predict. Older models ignore the flag.
                    "think": False,
                    "format": EXTRACTION_SCHEMA if tickers else BASE_EXTRACTION_SCHEMA,
                    "options": {
                        "num_ctx": config.num_ctx,
                        "temperature": config.extract_temperature,
                        "seed": config.extract_seed,
                        "num_predict": config.extract_num_predict,
                    },
                },
                timeout=REQUEST_TIMEOUT,
            )
            resp.raise_for_status()
            raw = resp.json().get("response", "").strip()
            try:
                if not raw:
                    raise ExtractionError("Empty response from Ollama")
                extraction = parse_extraction(
                    raw, config.extract_max_words, tickers, article_text=f"{title}\n{text}"
                )
            except ExtractionError as e:
                invalid_replies += 1
                if invalid_replies < 2:
                    logger.info(
                        "Invalid extraction for article %d (%s), retrying once", article_id, e
                    )
                    continue
                logger.warning("Extraction failed for article %d: %s", article_id, e)
                return SummaryResult(
                    article_id=article_id,
                    summary="",
                    model=config.model,
                    elapsed_seconds=time.monotonic() - start,
                    success=False,
                    error=str(e),
                    extraction_failed=True,
                )

            return SummaryResult(
                article_id=article_id,
                summary=extraction["what_happened"],
                model=config.model,
                elapsed_seconds=time.monotonic() - start,
                success=True,
                extraction=extraction,
            )

        except httpx.TimeoutException:
            error = "Timeout after retries"
            detail = "timeout"
        except httpx.HTTPError as e:
            error = detail = str(e)

        if transport_attempts < MAX_RETRIES:
            logger.warning(
                "Error summarizing article %d: %s (attempt %d/%d), retrying...",
                article_id,
                detail,
                transport_attempts + 1,
                MAX_RETRIES + 1,
            )
            transport_attempts += 1
            await _async_sleep(RETRY_DELAY)
            continue
        return SummaryResult(
            article_id=article_id,
            summary="",
            model=config.model,
            elapsed_seconds=time.monotonic() - start,
            success=False,
            error=error,
        )


async def ollama_json(
    config: OllamaConfig,
    prompt: str,
    schema: dict,
    *,
    num_predict: int = 64,
    timeout: float = REQUEST_TIMEOUT,
) -> dict:
    """One structured-output ``/api/generate`` call; the reply parsed as a JSON object.

    Thinking is off and the temperature 0 with the extraction seed, so the same prompt
    gives the same answer. Raises ``httpx.HTTPError`` or ``ValueError`` (bad reply); the
    caller decides what a failure means.
    """
    async with make_client() as client:
        resp = await client.post(
            f"{config.host}/api/generate",
            json={
                "model": config.model,
                "prompt": prompt,
                "stream": False,
                "think": False,
                "format": schema,
                "options": {
                    "num_ctx": config.num_ctx,
                    "temperature": 0,
                    "seed": config.extract_seed,
                    "num_predict": num_predict,
                },
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        raw = resp.json().get("response", "")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return data


async def _async_sleep(seconds: float) -> None:
    """Async sleep wrapper for testability."""
    import asyncio

    await asyncio.sleep(seconds)


async def summarize_articles(
    config: OllamaConfig,
    articles: list[dict],
    tickers_by_article: dict[int, list[str]] | None = None,
) -> tuple[list[SummaryResult], BatchMetrics]:
    """Summarize a batch of articles via Ollama.

    *tickers_by_article* maps article id to its matched tickers; articles without an
    entry get no ticker list.

    Processes articles in small batches with pauses to avoid
    overwhelming the local model.

    Returns a tuple of (results, metrics) where metrics contains
    aggregate timing and throughput stats for the batch.
    """
    if not articles:
        logger.info("No articles to summarize")
        empty_metrics = BatchMetrics(
            total_articles=0,
            succeeded=0,
            failed=0,
            total_seconds=0.0,
            articles_per_minute=0.0,
        )
        return [], empty_metrics

    batch_start = time.monotonic()

    async with make_client() as client:
        # Pre-flight check
        available = await check_ollama_available(client, config)
        if not available:
            logger.warning("Skipping summarization — Ollama not available")
            empty_metrics = BatchMetrics(
                total_articles=len(articles),
                succeeded=0,
                failed=0,
                total_seconds=0.0,
                articles_per_minute=0.0,
            )
            return [], empty_metrics

        results: list[SummaryResult] = []
        total = len(articles)
        succeeded = 0
        failed = 0

        for i in range(0, total, BATCH_SIZE):
            batch = articles[i : i + BATCH_SIZE]
            batch_num = (i // BATCH_SIZE) + 1
            total_batches = (total + BATCH_SIZE - 1) // BATCH_SIZE

            logger.info(
                "Summarizing batch %d/%d (%d articles)...",
                batch_num,
                total_batches,
                len(batch),
            )

            for article in batch:
                tickers = (tickers_by_article or {}).get(article["id"])
                if tickers:
                    result = await summarize_single(client, config, article, tickers)
                else:
                    result = await summarize_single(client, config, article)
                results.append(result)

                if result.success:
                    succeeded += 1
                    logger.debug(
                        "Summarized [%s] %s (%.1fs)",
                        article["source"],
                        article["title"][:60],
                        result.elapsed_seconds,
                    )
                else:
                    failed += 1
                    logger.warning(
                        "Failed to summarize [%s] %s: %s",
                        article["source"],
                        article["title"][:60],
                        result.error,
                    )

            # Pause between batches to let the model breathe
            if i + BATCH_SIZE < total:
                await _async_sleep(BATCH_PAUSE_SECONDS)

        total_seconds = time.monotonic() - batch_start
        articles_per_minute = (succeeded / total_seconds * 60) if total_seconds > 0 else 0.0

        metrics = BatchMetrics(
            total_articles=total,
            succeeded=succeeded,
            failed=failed,
            total_seconds=total_seconds,
            articles_per_minute=articles_per_minute,
        )

        logger.info(
            "Summarization complete: %d succeeded, %d failed out of %d "
            "(%.1fs total, %.1f articles/min)",
            succeeded,
            failed,
            total,
            total_seconds,
            articles_per_minute,
        )
        return results, metrics


def _build_briefing_prompt(summaries_by_category: dict[str, list[tuple[int, str]]]) -> str:
    """Build the Ollama prompt for generating a structured daily briefing.

    Takes article summaries (with IDs) grouped by category and returns a prompt
    that instructs the model to output a JSON segment map.

    Args:
        summaries_by_category: Dict mapping category name to a list of
            (article_id, summary) tuples. Article IDs are embedded in the prompt
            so the model can reference them in source_article_ids.

    Returns:
        Prompt string, or empty string if no summaries provided.
    """
    if not summaries_by_category:
        return ""

    parts: list[str] = []

    parts.append("Here are today's article summaries, organized by topic:\n")
    for category, id_summary_pairs in summaries_by_category.items():
        if not id_summary_pairs:
            continue
        parts.append(f"## {category}")
        for article_id, summary in id_summary_pairs:
            parts.append(f"  [{article_id}] {summary}")
        parts.append("")

    parts.append(
        "Using the summaries above, write a structured daily intelligence briefing.\n\n"
        "Output ONLY a JSON object in this exact format (no other text before or after):\n"
        '{"segments": [\n'
        '  {"topic": "Thematic section title", "text": "2-3 paragraph narrative for this theme.", '
        '"source_article_ids": [1, 2, 3]},\n'
        "  ...\n"
        "]}\n\n"
        "Requirements:\n"
        "- 4-6 thematic segments total, grouping related stories across categories.\n"
        "- The first segment should cover the most significant developments (the lead).\n"
        "- The last segment should look ahead: what to watch for tomorrow.\n"
        "- Each segment text should be 2-3 paragraphs, professional analyst tone.\n"
        "- source_article_ids lists the bracketed article IDs that informed that segment.\n"
        "- Total text across all segments: 500-1000 words.\n"
        "- Do not editorialize or speculate. Stick to what the summaries say.\n"
        "- Write tense from the brief date: past events in past tense; never 'today' or "
        "'tomorrow' for an event on another date.\n"
        "- On the first mention of a person, give their role as the summaries state it. "
        "If no role is given, leave the person out.\n"
        "- Keep quotes and said-statements attached to their speaker; never give a "
        "statement to the person it is about.\n"
        "- Keep a number's condition (its 'Conditions' entry, such as 'already paid' or "
        "'proposed') with it in the same sentence, or leave the number out.\n"
        "- Output ONLY the JSON object. Do not include markdown fences or any other text."
    )

    return "\n".join(parts)


def _briefing_articles(articles: list[dict]) -> list[dict]:
    """Articles that feed the briefing: skips those without a summary, roundups (several
    unrelated stories in one summary) and failed or invalidated extractions.
    Teaser-only articles are excluded too. Signals read the raw articles and are unaffected.
    """
    return exclude_teasers(
        [
            a
            for a in articles
            if a.get("summary") and not a.get("is_roundup") and not a.get("extraction_failed")
        ]
    )


def _briefing_text(article: dict) -> str:
    """An article's briefing text: ``what_happened``, its surviving ``details``, and its
    qualified numbers as ``Conditions: $14,400: already paid; ...`` when it has any."""
    parts = [article["summary"], *(article.get("details") or [])]
    conditions = condition_lines(article.get("qualified_numbers"))
    if conditions:
        parts.append(f"Conditions: {'; '.join(conditions)}.")
    return " ".join(parts)


def with_details(db: Database, articles: list[dict], brief_date: str | None = None) -> list[dict]:
    """Copies of *articles* carrying their stored ``details`` (read from ``extractions``).

    Each copy also carries its extraction's ``event_date`` and ``qualified_numbers``, and
    the *brief_date* (the day the brief is read, ``YYYY-MM-DD``; set once by the caller) so
    the writers can state event dates relative to it. Only articles that feed the briefing
    are looked up.
    """
    ids = [a["id"] for a in _briefing_articles(articles)]
    details = db.get_extraction_details(ids)
    attribution = db.get_extraction_attribution(ids)
    event_dates = db.get_extraction_event_dates(ids)
    qualified = db.get_extraction_qualified_numbers(ids)
    return [
        {
            **a,
            "details": details.get(a["id"], []),
            **attribution.get(a["id"], {}),
            "qualified_numbers": qualified.get(a["id"], []),
            "event_date": event_dates.get(a["id"]),
            "brief_date": brief_date,
        }
        for a in articles
    ]


def _briefing_summaries(articles: list[dict]) -> dict[str, list[tuple[int, str]]]:
    """Group article text (summary plus any ``details``) by category for the briefing prompt."""
    by_category: dict[str, list[tuple[int, str]]] = {}
    for article in _briefing_articles(articles):
        cat = article.get("category", "General")
        text = _briefing_text(article)
        when = relative_when(article.get("event_date"), article.get("brief_date"))
        if when:
            text = f"(When: {when}) {text}"
        by_category.setdefault(cat, []).append((article["id"], text))
    return by_category


def _apply_attribution(text: str, cited: list[dict], validator: ValidatorRun) -> str:
    """*text* without sentences that misattribute a statement or name someone with no role.

    Warn mode logs and keeps them. Articles saved before ``people`` existed carry nothing
    to check against.
    """
    result = validate_attribution(
        text,
        [p for a in cited for p in a.get("people") or ()],
        [c for a in cited for c in a.get("claims") or ()],
    )
    for item in result.dropped:
        logger.info("Attribution check (%s) on briefing sentence: %s", item.reason, item.sentence)
    return text if validator.mode == "warn" else result.text


def _apply_tone(text: str, section: str | None, cited: list[dict], validator: ValidatorRun) -> str:
    """*text* without sentences that use a loaded term outside an attributed quote.

    Only the sections in ``config/loaded-terms.toml`` are checked. Warn mode logs and
    keeps them.
    """
    result = validate_tone(text, section, [c for a in cited for c in a.get("claims") or ()])
    for item in result.dropped:
        logger.info("Tone check (%s) on briefing sentence: %s", item.reason, item.sentence)
    return text if validator.mode == "warn" else result.text


def _apply_filler(
    text: str, cited_sources: list[str], validator: ValidatorRun, cited: list[dict] | None = None
) -> str:
    """*text* without meta, truncated, stale-tense, cross-source and chrome sentences.

    *cited* are the articles the text cites; their ``event_date`` and ``brief_date`` turn on
    the stale-tense check. Warn mode logs and keeps the dropped sentences.
    """
    cited = cited or []
    result = validate_filler(
        text,
        cited_sources,
        event_dates=[a.get("event_date") for a in cited],
        brief_date=next((a["brief_date"] for a in cited if a.get("brief_date")), None),
    )
    for item in result.dropped:
        logger.info("Filler check (%s) on briefing sentence: %s", item.reason, item.sentence)
    return text if validator.mode == "warn" else result.text


def _apply_qualifiers(text: str, cited: list[dict], validator: ValidatorRun) -> str:
    """*text* without sentences that use a qualified number without its condition.

    ``QUALIFIER_CHECK=warn`` (or ``VALIDATOR_MODE=warn``) logs and keeps them; ``off``
    skips the check.
    """
    if validator.qualifier_mode == "off":
        return text
    result = validate_qualifiers(text, cited)
    warn = validator.mode == "warn" or validator.qualifier_mode == "warn"
    for sentence, miss in result.dropped:
        if warn:
            logger.warning("Qualifier check (%s) kept in briefing: %s", miss, sentence)
        else:
            logger.info("Qualifier check (%s) dropped briefing sentence: %s", miss, sentence)
    return text if warn else result.text


def validate_briefing(
    rendered: str,
    segment_map_json: str | None,
    articles: list[dict],
    validator: ValidatorRun | None,
    section: str | None = None,
) -> tuple[str, str | None]:
    """Ground-check a parsed briefing; return ``(rendered, segment_map_json)`` to save.

    Each segment's text is checked against the titles and summaries of the articles it
    cites; a segment citing no known article is checked against the whole briefing
    input. A segment with every sentence dropped is removed, and the rendered text and
    segment map are rebuilt together so they stay consistent. ``rendered == ""`` means
    nothing survived. With no validator, or mode ``off``, nothing changes. *section* (a
    reader section id) turns on the loaded-term check for the sections that list it.
    """
    if validator is None or validator.mode == "off":
        return rendered, segment_map_json

    sources = {
        a["id"]: f"{a.get('title', '')}\n{_briefing_text(a)}\n{when_grounding(a)}"
        for a in _briefing_articles(articles)
    }
    everything = "\n".join(sources.values())

    if segment_map_json is None:  # plain-text fallback: no segments to cite
        return validator.apply(rendered, everything, "briefing"), None

    by_id = {a["id"]: a for a in _briefing_articles(articles)}
    kept: list[dict] = []
    for seg in json.loads(segment_map_json):
        cited = [i for i in seg["source_article_ids"] if isinstance(i, int) and i in sources]
        source = "\n".join(sources[i] for i in cited) if cited else everything
        text = validator.apply(seg["text"], source, f"briefing segment {seg['topic']!r}")
        if text:
            text = _apply_attribution(text, [by_id[i] for i in cited if i in by_id], validator)
        if text:
            text = _apply_tone(text, section, [by_id[i] for i in cited if i in by_id], validator)
        if text:
            text = _apply_filler(
                text,
                [sources[i] for i in cited],
                validator,
                [by_id[i] for i in cited if i in by_id],
            )
        if text:
            text = _apply_qualifiers(text, [by_id[i] for i in cited if i in by_id], validator)
        if text:
            kept.append({**seg, "text": text})
    if not kept:
        return "", None
    return "\n\n".join(seg["text"] for seg in kept), json.dumps(kept)


def _parse_briefing_response(raw: str) -> tuple[str, str | None]:
    """Parse Ollama's response as a structured JSON briefing.

    Attempts to extract a JSON object with a ``segments`` list. Each segment
    must have ``topic``, ``text``, and ``source_article_ids`` keys.

    Returns:
        A tuple of (rendered_text, segment_map_json) where:
        - rendered_text is the concatenated segment texts (or raw if parsing fails).
        - segment_map_json is the JSON-encoded segments list, or None on failure.
    """
    # Strip markdown code fences if the model wrapped the JSON
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        # Drop opening fence (```json or ```) and closing fence
        inner = [line for line in lines[1:] if line.strip() != "```"]
        cleaned = "\n".join(inner).strip()

    try:
        data = json.loads(cleaned)
        segments = data.get("segments")
        if not isinstance(segments, list) or not segments:
            raise ValueError("Missing or empty segments list")

        for seg in segments:
            if not isinstance(seg.get("topic"), str):
                raise ValueError("Segment missing 'topic'")
            if not isinstance(seg.get("text"), str):
                raise ValueError("Segment missing 'text'")
            if not isinstance(seg.get("source_article_ids"), list):
                raise ValueError("Segment missing 'source_article_ids'")

        rendered = "\n\n".join(seg["text"] for seg in segments)
        segment_map_json = json.dumps(segments)
        logger.info(
            "Parsed structured briefing: %d segments, %d chars",
            len(segments),
            len(rendered),
        )
        return rendered, segment_map_json

    except (json.JSONDecodeError, ValueError, KeyError) as e:
        logger.warning("Briefing JSON parse failed (%s) — storing plain text, no segments", e)
        return raw, None


def _warn_if_prompt_truncated(data: dict, num_ctx: int, num_predict: int) -> None:
    """Warn when the prompt filled the context window, i.e. Ollama dropped part of it."""
    used = data.get("prompt_eval_count")
    if isinstance(used, int) and used >= num_ctx - num_predict:
        logger.warning(
            "Briefing prompt used %d of %d context tokens; input was likely cut. "
            "Raise BRIEFING_NUM_CTX or lower READER_MAX_TOTAL.",
            used,
            num_ctx,
        )


def _briefing_budget(config: OllamaConfig) -> int:
    """Input tokens a briefing or local section prompt may use."""
    return config.briefing_num_ctx - BRIEFING_NUM_PREDICT


def _fit_briefing(
    config: OllamaConfig, articles: list[dict], interests: Interests | None, label: str
) -> list[dict]:
    """*articles* (briefing articles) that fit one briefing prompt; see ``budget.py``."""
    return fit_articles(
        articles,
        lambda arts: _build_briefing_prompt(_briefing_summaries(arts)),
        budget=_briefing_budget(config),
        chars_per_token=config.chars_per_token,
        interests=interests,
        label=label,
    )


async def generate_daily_briefing(
    db: Database,
    config: OllamaConfig,
    validator: ValidatorRun | None = None,
    interests: Interests | None = None,
) -> str | None:
    """Generate a combined daily briefing from today's article summaries.

    Checks for an existing briefing first (skip if already generated today).
    Returns the rendered briefing text, or None if Ollama is unavailable or no
    summaries exist.

    The briefing prompt instructs Ollama to output structured JSON
    (``{"segments": [{"topic": ..., "text": ..., "source_article_ids": [...]}]}``).
    If parsing succeeds the segment map is stored alongside the briefing text.
    If parsing fails the raw response is stored as plain text with no segments
    (graceful fallback).

    With a *validator*, each segment is ground-checked before saving (see
    ``validate_briefing``); if nothing survives no briefing is saved.

    *interests* order the prompt's categories (``order_by_interest``; no keywords keeps
    today's order) and decide which articles leave the prompt when it is over
    ``BRIEFING_NUM_CTX`` minus the output allowance. Validation uses only the articles sent.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    existing = db.get_briefing(today)
    if existing:
        logger.info("Daily briefing already exists for %s, reusing", today)
        return existing["content"]

    articles = with_details(db, db.get_todays_articles(), today)
    by_category: dict[str, list[dict]] = {}
    for article in _briefing_articles(articles):
        by_category.setdefault(article.get("category", "General"), []).append(article)
    articles = [a for arts in order_by_interest(by_category, interests).values() for a in arts]
    articles = _fit_briefing(config, articles, interests, "Whole brief")
    summaries_by_category = _briefing_summaries(articles)

    if not summaries_by_category:
        logger.info("No summaries available for daily briefing")
        return None

    prompt = _build_briefing_prompt(summaries_by_category)
    if not prompt:
        logger.warning("Briefing prompt is empty")
        return None

    async with make_client() as client:
        available = await check_ollama_available(client, config)
        if not available:
            logger.warning("Skipping daily briefing — Ollama not available")
            return None

        try:
            resp = await client.post(
                f"{config.host}/api/generate",
                json={
                    "model": config.model,
                    "prompt": prompt,
                    "stream": False,
                    # Thinking models (gemma4) reason before answering unless told not to:
                    # slower, and it eats num_predict. Older models ignore the flag.
                    "think": False,
                    "format": BRIEFING_SCHEMA,
                    "options": {
                        "temperature": 0.5,
                        "top_p": 0.9,
                        "num_predict": BRIEFING_NUM_PREDICT,
                        # Without an explicit window Ollama uses its small default and
                        # silently drops the start of a long prompt (most articles).
                        "num_ctx": config.briefing_num_ctx,
                    },
                },
                timeout=BRIEFING_TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
            raw = data.get("response", "").strip()
            _warn_if_prompt_truncated(data, config.briefing_num_ctx, BRIEFING_NUM_PREDICT)

            if not raw:
                logger.warning("Empty briefing response from Ollama")
                return None

            rendered, segment_map_json = _parse_briefing_response(raw)
            rendered, segment_map_json = validate_briefing(
                rendered, segment_map_json, articles, validator
            )
            if not rendered:
                logger.warning("Every briefing sentence failed validation — no briefing saved")
                return None
            db.save_briefing(today, rendered, config.model, segment_map_json)
            logger.info("Daily briefing generated (%d chars)", len(rendered))
            return rendered

        except httpx.HTTPError as e:
            logger.warning("Failed to generate daily briefing: %s", e)
            return None


async def generate_section_local(
    config: OllamaConfig,
    section: str,
    articles: list[dict],
    validator: ValidatorRun | None = None,
    interests: Interests | None = None,
) -> list[dict] | None:
    """Write one reader section with the local model (the claude writer's fallback).

    *articles* are the section's briefing articles (carrying ``details``). One Ollama call
    in the same structured style as ``generate_daily_briefing``, validated with
    ``validate_briefing``. Returns the surviving segments (``topic``, ``text``,
    ``source_article_ids``), or None if Ollama is unavailable, the call fails or nothing
    survives validation. Saves nothing.

    Over ``BRIEFING_NUM_CTX`` minus the output allowance, the lowest-*interests* articles
    are left out of the prompt and out of validation (``budget.py``).
    """
    articles = [a for a in _briefing_articles(articles) if a.get("category", "General") == section]
    if not articles:
        return None
    articles = _fit_briefing(config, articles, interests, f"Section {section!r} (local)")
    prompt = _build_briefing_prompt({section: _briefing_summaries(articles)[section]})
    async with make_client() as client:
        if not await check_ollama_available(client, config):
            logger.warning("Section %r: local fallback skipped, Ollama not available", section)
            return None
        try:
            resp = await client.post(
                f"{config.host}/api/generate",
                json={
                    "model": config.model,
                    "prompt": prompt,
                    "stream": False,
                    "think": False,
                    "format": BRIEFING_SCHEMA,
                    "options": {
                        "temperature": 0.5,
                        "top_p": 0.9,
                        "num_predict": BRIEFING_NUM_PREDICT,
                        "num_ctx": config.briefing_num_ctx,
                    },
                },
                timeout=BRIEFING_TIMEOUT,
            )
            resp.raise_for_status()
            raw = resp.json().get("response", "").strip()
        except (httpx.HTTPError, ValueError) as e:
            logger.warning("Section %r: local fallback failed: %s", section, e)
            return None
    if not raw:
        return None
    rendered, segment_map_json = _parse_briefing_response(raw)
    if segment_map_json is None:  # plain text: no segments to cite
        rendered = validate_briefing(rendered, None, articles, validator, section)[0]
        if not rendered:
            return None
        return [{"topic": section, "text": rendered, "source_article_ids": []}]
    _, segment_map_json = validate_briefing(
        rendered, segment_map_json, articles, validator, section
    )
    return json.loads(segment_map_json) if segment_map_json else None
