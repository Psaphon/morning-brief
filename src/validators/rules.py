"""Filler rules: sentence checks that drop the newer forms of padding.

* ``meta``       — the sentence's subject is the coverage itself ("Other coverage looked at
  ...", "In other news, ..."). Patterns live in ``config/filler-patterns.toml``.
* ``truncated``  — the last sentence of a paragraph stops at a month or title abbreviation
  or a dangling preposition ("... until Nov."). "U.S." and "Inc." are real endings and
  are kept, as is anything mid-paragraph.
* ``cutoff``     — a sentence (anywhere in the paragraph) that, minus its ``[[…]]`` markers,
  does not end in terminal punctuation: it was cut off before its citation.
* ``dangling``   — a paragraph-initial "This/These/That/Those/Such + noun" sentence with
  nothing before it, or after a dropped sentence: it refers back to nothing.
* ``repeat``     — content words overlap ≥ 70% with an earlier kept sentence of the section.
* ``arithmetic`` — a number or date interval of the sentence appears in none of its cited
  extractions, so it was computed, not reported ("four days before", "compared with 37").
* ``stale_tense`` — a sentence citing only articles whose event is before the brief date
  uses "today", "tomorrow", "will meet" etc. (word list: ``[stale_tense]`` in the config).
* ``chrome``     — page-chrome facts (image, video and word counts) in written output.

A failing sentence is dropped, never rewritten. Nothing here calls a model.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import date
from pathlib import Path

from ..processors.freshness import parse_date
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

REASONS = (
    "meta",
    "truncated",
    "arithmetic",
    "chrome",
    "cutoff",
    "dangling",
    "repeat",
    "stale_tense",
)

_MARKERS_RE = re.compile(r"(?:\s*\[\[[^\[\]]*\]\])+\s*$")
_TERMINAL_RE = re.compile(r"[.!?][\"'”’)\]]*$")
_DEMONSTRATIVE_RE = re.compile(r"^(?:this|these|that|those|such)\s+[a-z]", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z0-9']+")
_REPEAT_OVERLAP = 0.7
_REPEAT_MIN_WORDS = 4
_STOP_WORDS = frozenset(
    "this that these those such with from have has had been were was will would could should "
    "their there them they than then also into onto over under after before about against "
    "between during through while which what when where whose who whom more most some other "
    "said says its his her our your not but and the for are can may just only very".split()
)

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


def load_stale_tense_words(path: Path = DEFAULT_PATTERNS_PATH) -> list[str]:
    """The ``[stale_tense]`` word list from *path* (empty if the table is absent)."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    words = data.get("stale_tense", {}).get("words", [])
    return [w for w in words if isinstance(w, str) and w.strip()]


def check_stale_tense(
    sentence: str,
    event_dates: Sequence[date | str | None],
    brief_date: date | str | None,
    words: Iterable[str],
) -> bool:
    """True unless *sentence* uses a present/future-tense word for an event already past.

    The sentence fails only when it cites at least one article and every cited article's
    ``event_date`` is parseable and before *brief_date*. A missing date, a cited article
    on or after the brief date, no citation or no brief date passes.
    """
    brief = parse_date(brief_date)
    dates = [parse_date(d) for d in event_dates]
    if brief is None or not dates or any(d is None or d >= brief for d in dates):
        return True
    text = sentence.replace("’", "'")
    return not any(re.search(rf"\b{re.escape(w.strip())}\b", text, re.IGNORECASE) for w in words)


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


def check_cutoff(sentence: str) -> bool:
    """True if *sentence*, minus trailing ``[[…]]`` markers, ends in terminal punctuation."""
    text = _MARKERS_RE.sub("", sentence.strip()).rstrip()
    return bool(_TERMINAL_RE.search(text))


def check_dangling(sentence: str) -> bool:
    """True unless *sentence* opens with a back-referring demonstrative and a noun."""
    return not _DEMONSTRATIVE_RE.match(sentence.strip().lstrip("\"'“‘("))


def _content_words(sentence: str) -> set[str]:
    text = sentence.replace("’", "'").lower()
    return {w for w in _WORD_RE.findall(text) if len(w) >= 4 and w not in _STOP_WORDS}


def check_repeat(sentence: str, earlier: Iterable[set[str]]) -> bool:
    """True unless *sentence*'s content words overlap ≥ 70% with an earlier kept sentence."""
    words = _content_words(sentence)
    # Short sentences ("The vote was 38 to 12.") share their few words with the sentence
    # they follow; only sentences with enough content words can be judged as repeats.
    if len(words) < _REPEAT_MIN_WORDS:
        return True
    return not any(
        len(prev) >= _REPEAT_MIN_WORDS
        and len(words & prev) / min(len(words), len(prev)) >= _REPEAT_OVERLAP
        for prev in earlier
    )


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
    # A citation marker ends a sentence even without punctuation: that is how a cut-off
    # sentence runs into the next one.
    pieces = re.split(r"(?<=\]\])\s+", paragraph)
    for sentence in (s for piece in pieces for s in split_sentences(piece)):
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
    earlier: Sequence[str] = (),
    opens_section: bool = True,
    event_dates: Sequence[date | str | None] = (),
    brief_date: date | str | None = None,
) -> ValidationResult:
    """Drop meta, truncated, cut-off, dangling, repeated, cross-source and chrome sentences.

    *extractions* are the cited extractions the text was written from. *patterns*
    defaults to ``config/filler-patterns.toml``, read on each call. For text that is one
    piece of a longer section, *earlier* holds the section's sentences kept so far (for
    the repeat check) and *opens_section* is False unless the piece starts the section or
    follows a dropped piece (for the dangling check). *event_dates* are the cited articles'
    event dates (None for an article without one) and *brief_date* the day the brief is
    read: together they turn on the stale-tense check.
    """
    if patterns is None:
        patterns = load_filler_patterns()
    stale_words = load_stale_tense_words() if event_dates and brief_date else []
    sources = [extraction_text(e) for e in extractions]
    result = ValidationResult()
    paragraphs: list[str] = []
    seen = [_content_words(s) for s in earlier]
    prev_dropped = opens_section  # nothing before the first sentence counts as a drop
    for paragraph in _PARAGRAPH_SPLIT_RE.split(text):
        sentences = _split_paragraph(paragraph)
        kept_here: list[str] = []
        for index, sentence in enumerate(sentences):
            reason = None
            if not check_meta(sentence, patterns):
                reason = "meta"
            elif index == len(sentences) - 1 and not check_truncation(sentence):
                reason = "truncated"
            elif not check_cutoff(sentence):
                reason = "cutoff"
            elif index == 0 and prev_dropped and not check_dangling(sentence):
                reason = "dangling"
            elif not check_repeat(sentence, seen):
                reason = "repeat"
            elif not check_stale_tense(sentence, event_dates, brief_date, stale_words):
                reason = "stale_tense"
            elif not check_chrome(sentence):
                reason = "chrome"
            elif not check_arithmetic(sentence, sources):
                reason = "arithmetic"
            if reason is None:
                kept_here.append(sentence)
                result.kept.append(sentence)
                seen.append(_content_words(sentence))
            else:
                result.dropped.append(DroppedSentence(sentence, reason))
            prev_dropped = reason is not None
        if kept_here:
            paragraphs.append(" ".join(kept_here))
    result.text = "\n\n".join(paragraphs)
    return result


def check_chunk_filler(
    text: str,
    extractions: Sequence[str | Mapping] = (),
    *,
    earlier: Sequence[str] = (),
    opens_section: bool = True,
    event_dates: Sequence[date | str | None] = (),
    brief_date: date | str | None = None,
) -> str | None:
    """The first failure reason of *text* (one of ``REASONS``), or None."""
    result = validate_filler(
        text,
        extractions,
        earlier=earlier,
        opens_section=opens_section,
        event_dates=event_dates,
        brief_date=brief_date,
    )
    return result.dropped[0].reason if result.dropped else None
