"""Token budget for writer requests: one helper for every request that sends article text.

The whole request (system text, instructions and articles) is estimated at
``CHARS_PER_TOKEN`` characters a token. Over the budget, the lowest-interest articles
leave that request (ties: the last in today's order first) until it fits, keeping at
least one. If that one alone is still too big, its ``details`` are cut from the end,
then its ``summary``, at a sentence end. One WARNING per request names it and the count.

Articles left out are gone from that request only: callers send and validate the
returned list, and keep the full list everywhere else (headlines, the section a story's
articles return to).
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable

from ..processors.interest import Interests, interest_score

logger = logging.getLogger(__name__)

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def estimate_tokens(text: str, chars_per_token: int) -> int:
    return math.ceil(len(text) / max(1, chars_per_token))


def interest_of(articles: list[dict], interests: Interests | None) -> list[float]:
    """Each article's interest score; all 0 without interests (keywords)."""
    if not interests or not interests.keywords:
        return [0.0] * len(articles)
    return [interest_score(a, interests) for a in articles]


def fit_articles(
    articles: list[dict],
    render: Callable[[list[dict]], str],
    *,
    budget: int,
    chars_per_token: int,
    interests: Interests | None,
    label: str,
) -> list[dict]:
    """The articles to send so ``render(articles)`` fits *budget* tokens.

    *render* returns the whole request text for a list of articles. Within budget the
    same list is returned (same objects), so a normal day changes nothing. *label* names
    the request in the warning (``section 'World News'``, ``story 'slug' in ...``).
    """

    def fits(arts: list[dict]) -> bool:
        return estimate_tokens(render(arts), chars_per_token) <= budget

    if not articles or fits(articles):
        return articles

    scores = interest_of(articles, interests)
    # Lowest interest first; on a tie the later article in today's order goes first.
    drop_order = sorted(range(len(articles)), key=lambda i: (scores[i], -i))
    keep = set(range(len(articles)))
    kept = list(articles)
    for i in drop_order[:-1]:
        keep.discard(i)
        kept = [a for j, a in enumerate(articles) if j in keep]
        if fits(kept):
            break

    shortened = False
    if not fits(kept):
        kept = [_shorten(kept[0], lambda a: fits([a]))]
        shortened = True

    over = not fits(kept)
    logger.warning(
        "%s: request over the %d-token budget; dropped %d of %d articles%s%s",
        label,
        budget,
        len(articles) - len(kept),
        len(articles),
        "; shortened the one left" if shortened else "",
        "; still over budget" if over else "",
    )
    return kept


def _shorten(article: dict, fits: Callable[[dict], bool]) -> dict:
    """A copy of *article* with details, then summary sentences, cut from the end to fit.

    The summary keeps at least its first sentence; nothing is cut mid-sentence.
    """
    details = list(article.get("details") or [])
    current = {**article, "details": details}
    while details and not fits(current):
        details = details[:-1]
        current = {**article, "details": details}
    sentences = _SENTENCE_END.split(str(article.get("summary") or "").strip())
    while len(sentences) > 1 and not fits(current):
        sentences = sentences[:-1]
        current = {**current, "summary": " ".join(sentences)}
    return current
