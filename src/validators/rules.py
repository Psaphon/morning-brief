"""Filler rules: four sentence checks that drop the newer forms of padding.

* ``meta``       — the sentence's subject is the coverage itself ("Other coverage looked at
  ...", "In other news, ..."). Patterns live in ``config/filler-patterns.toml``.
* ``truncated``  — the last sentence of a paragraph stops at a month or title abbreviation
  or a dangling preposition ("... until Nov."). "U.S." and "Inc." are real endings and
  are kept, as is anything mid-paragraph.
* ``arithmetic`` — a number or date interval of the sentence appears in none of its cited
  extractions, so it was computed, not reported ("four days before", "compared with 37").
* ``chrome``     — page-chrome facts (image, video and word counts) in written output.

A failing sentence is dropped, never rewritten. Nothing here calls a model.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Collection, Iterable, Mapping, Sequence
from pathlib import Path

from ..summarizers.schema import is_page_chrome
from .grounding import (
    _PARAGRAPH_SPLIT_RE,
    DroppedSentence,
    ValidationResult,
    _digit_groups,
    split_sentences,
)

logger = logging.getLogger(__name__)

DEFAULT_PATTERNS_PATH = Path(__file__).resolve().parents[2] / "config" / "filler-patterns.toml"

REASONS = ("meta", "truncated", "arithmetic", "chrome")

_MONTH_ABBREVS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Sept",
    "Oct",
    "Nov",
    "Dec",
)
_TITLE_ABBREVS = ("Sen", "Rep", "Gov", "Dr", "Mr", "Mrs", "Ms", "Sec", "Gen", "Col", "Lt", "Sgt")
_ABBREV_END_RE = re.compile(rf"\b(?:{'|'.join(_MONTH_ABBREVS + _TITLE_ABBREVS)})\.$")
_DANGLING = frozenset(
    "until till of to in on at by for with from before after over under between than into onto "
    "during since through toward towards about against among within without per via and or but "
    "the a an".split()
)
_TRAILING_RE = re.compile(r"[\s.,;:!?\"'”’)\]]*$")

_NUMBER_WORDS = {
    w: i
    for i, w in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve".split()
    )
}
_NUM = rf"(?:\d+|{'|'.join(_NUMBER_WORDS)}|an?)"
_INTERVAL_RE = re.compile(
    rf"\b({_NUM})[ -](day|week|month|year|hour|minute)s?\b"
    r"(?=\s+(?:before|after|earlier|later|prior|ago)\b)",
    re.IGNORECASE,
)


def load_filler_patterns(path: Path = DEFAULT_PATTERNS_PATH) -> list[re.Pattern[str]]:
    """Compiled meta-sentence patterns from *path*; an invalid regex is skipped and logged."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    compiled: list[re.Pattern[str]] = []
    for pattern in data.get("meta", {}).get("patterns", []):
        try:
            compiled.append(re.compile(pattern, re.IGNORECASE))
        except re.error as e:
            logger.warning("Skipping bad filler pattern %r in %s: %s", pattern, path, e)
    return compiled


def check_meta(sentence: str, patterns: Iterable[re.Pattern[str]]) -> bool:
    """True if *sentence* matches none of the meta-sentence *patterns*."""
    text = sentence.replace("’", "'").strip()
    return not any(p.search(text) for p in patterns)


def check_truncation(sentence: str) -> bool:
    """True unless *sentence* stops at a month/title abbreviation or a dangling preposition.

    Call it for the last sentence of a paragraph only.
    """
    text = sentence.strip().rstrip("\"'”’)]")
    if _ABBREV_END_RE.search(text):
        return False
    words = _TRAILING_RE.sub("", text).split()
    return not words or words[-1].lower() not in _DANGLING


def _interval_key(match: re.Match[str]) -> tuple[int, str]:
    raw = match.group(1).lower()
    value = int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw, 1)
    return value, match.group(2).lower()


def _intervals(text: str) -> set[tuple[int, str]]:
    return {_interval_key(m) for m in _INTERVAL_RE.finditer(text)}


def extraction_text(extraction: str | Mapping | Sequence) -> str:
    """All string content of one extraction (a string, or a dict/list of them), joined."""
    if isinstance(extraction, str):
        return extraction
    if isinstance(extraction, Mapping):
        return "\n".join(extraction_text(v) for v in extraction.values())
    if isinstance(extraction, Sequence):
        return "\n".join(extraction_text(v) for v in extraction)
    return "" if extraction is None else str(extraction)


def check_arithmetic(sentence: str, extractions: Sequence[str]) -> bool:
    """True if every number and date interval in *sentence* appears in a cited extraction.

    A figure that no cited extraction holds was computed or recalled ("four days
    before", "compared with 37"), not reported. A sentence with no numbers or intervals
    passes, as does any sentence when nothing is cited.
    """
    numbers = _digit_groups(sentence)
    intervals = _intervals(sentence)
    if (not numbers and not intervals) or not extractions:
        return True
    have_numbers: set[str] = set().union(*(_digit_groups(t) for t in extractions))
    have_intervals: set[tuple[int, str]] = set().union(*(_intervals(t) for t in extractions))
    return numbers <= have_numbers and intervals <= have_intervals


def check_chrome(sentence: str) -> bool:
    """True if *sentence* is not a page-chrome fact (image, video or word count)."""
    return not is_page_chrome(sentence)


def _split_paragraph(paragraph: str) -> list[str]:
    """Sentences of *paragraph*; one ending in a month/title abbreviation joins the next."""
    out: list[str] = []
    carry = False
    for sentence in split_sentences(paragraph):
        if carry:
            out[-1] = f"{out[-1]} {sentence}"
        else:
            out.append(sentence)
        carry = bool(_ABBREV_END_RE.search(out[-1]))
    return out


def validate_filler(
    text: str,
    extractions: Sequence[str | Mapping] = (),
    *,
    patterns: Collection[re.Pattern[str]] | None = None,
) -> ValidationResult:
    """Drop meta, truncated, cross-source and page-chrome sentences from *text*.

    *extractions* are the cited extractions the text was written from. *patterns*
    defaults to ``config/filler-patterns.toml``, read on each call.
    """
    if patterns is None:
        patterns = load_filler_patterns()
    sources = [extraction_text(e) for e in extractions]
    result = ValidationResult()
    paragraphs: list[str] = []
    for paragraph in _PARAGRAPH_SPLIT_RE.split(text):
        sentences = _split_paragraph(paragraph)
        kept_here: list[str] = []
        for index, sentence in enumerate(sentences):
            reason = None
            if not check_meta(sentence, patterns):
                reason = "meta"
            elif index == len(sentences) - 1 and not check_truncation(sentence):
                reason = "truncated"
            elif not check_chrome(sentence):
                reason = "chrome"
            elif not check_arithmetic(sentence, sources):
                reason = "arithmetic"
            if reason is None:
                kept_here.append(sentence)
                result.kept.append(sentence)
            else:
                result.dropped.append(DroppedSentence(sentence, reason))
        if kept_here:
            paragraphs.append(" ".join(kept_here))
    result.text = "\n\n".join(paragraphs)
    return result


def check_chunk_filler(text: str, extractions: Sequence[str | Mapping] = ()) -> str | None:
    """The first failure reason of *text* (one of ``REASONS``), or None."""
    result = validate_filler(text, extractions)
    return result.dropped[0].reason if result.dropped else None
