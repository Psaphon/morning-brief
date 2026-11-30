"""Tone check: loaded terms may appear only inside an attributed quote.

Applies ``config/loaded-terms.toml`` to the sections it lists (default us-politics and
world). A sentence that uses a listed term outside a quote is dropped, never rewritten.
The same term inside a quotation is kept when the sentence also names who said it: a
known claim speaker, or a name next to a speech verb or "according to". Matched in code;
no model call. The check does not look at who the subject is.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path

from .attribution import _SPEECH_RE, _split, claims_from
from .grounding import _PARAGRAPH_SPLIT_RE, DroppedSentence, ValidationResult

logger = logging.getLogger(__name__)

DEFAULT_TERMS_PATH = Path(__file__).resolve().parents[2] / "config" / "loaded-terms.toml"
SECTIONS_PATH = Path(__file__).resolve().parents[2] / "config" / "sections.toml"
DEFAULT_SECTIONS = ("us-politics", "world-news")
SECTION_ALIASES = {"world": "world-news"}
REASON = "loaded_term"

_QUOTE_RE = re.compile(r"“[^”]*”|\"[^\"]*\"")
_ACCORDING_RE = re.compile(r"\baccording to\b", re.IGNORECASE)
_NAME_RE = re.compile(r"\b[A-Z][\w'’-]+")


class LoadedTerms:
    """The configured term patterns and the section ids they apply to."""

    def __init__(self, terms: Iterable[str], sections: Iterable[str] = DEFAULT_SECTIONS) -> None:
        cleaned = [" ".join(t.split()) for t in terms if isinstance(t, str) and t.strip()]
        self.terms = tuple(cleaned)
        self.sections = frozenset(normalize_section(s) for s in sections)
        self._pattern = (
            re.compile(
                r"(?<!\w)(?:" + "|".join(re.escape(t) for t in cleaned) + r")(?!\w)",
                re.IGNORECASE,
            )
            if cleaned
            else None
        )

    def applies_to(self, section: str | None) -> bool:
        return bool(section) and normalize_section(section) in self.sections

    def find(self, text: str) -> list[re.Match[str]]:
        return list(self._pattern.finditer(text.replace("’", "'"))) if self._pattern else []


@lru_cache(maxsize=1)
def _section_names() -> dict[str, str]:
    """Lower-cased display name -> section id, from config/sections.toml."""
    try:
        with SECTIONS_PATH.open("rb") as f:
            rows = tomllib.load(f).get("sections", [])
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return {
        str(r["name"]).strip().lower(): str(r["id"])
        for r in rows
        if isinstance(r, dict) and "name" in r and "id" in r
    }


def normalize_section(section: str) -> str:
    """The section id for *section*, given an id, an alias ("world") or a display name."""
    section = " ".join(str(section).split()).lower()
    section = _section_names().get(section, section)
    return SECTION_ALIASES.get(section, section)


def load_loaded_terms(path: Path = DEFAULT_TERMS_PATH) -> LoadedTerms:
    """Read the term list; a missing or malformed file yields an empty list (no drops)."""
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        logger.warning("Loaded-terms config unusable (%s); tone check disabled", e)
        return LoadedTerms([])
    terms = data.get("terms")
    sections = data.get("sections")
    return LoadedTerms(
        terms if isinstance(terms, list) else [],
        sections if isinstance(sections, list) else DEFAULT_SECTIONS,
    )


@lru_cache(maxsize=1)
def _default_terms() -> LoadedTerms:
    return load_loaded_terms()


def _has_speaker(outside: str, speakers: Iterable[str]) -> bool:
    """True if *outside* (the sentence without its quotes) names who is speaking."""
    for name in speakers:
        if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", outside, re.IGNORECASE):
            return True
    if _ACCORDING_RE.search(outside):
        return bool(_NAME_RE.search(outside[_ACCORDING_RE.search(outside).end() :]))
    verb = _SPEECH_RE.search(outside)
    if not verb:
        return False
    # A capitalized name next to the verb, not just the sentence's first word.
    window = outside[max(0, verb.start() - 40) : verb.end() + 40]
    names = [m for m in _NAME_RE.finditer(window) if not _SPEECH_RE.fullmatch(m.group())]
    return bool(names)


def check_sentence(sentence: str, terms: LoadedTerms, speakers: Iterable[str] = ()) -> list[str]:
    """Loaded terms *sentence* uses outside an attributed quote (empty list means it passes)."""
    text = sentence.replace("’", "'")
    quotes = list(_QUOTE_RE.finditer(text))
    outside = _QUOTE_RE.sub(" ", text)
    attributed = bool(quotes) and _has_speaker(outside, list(speakers))
    found: list[str] = []
    for m in terms.find(text):
        inside = any(q.start() <= m.start() and m.end() <= q.end() for q in quotes)
        if inside and attributed:
            continue
        found.append(m.group().lower())
    return found


def validate_tone(
    text: str,
    section: str | None,
    claims: Iterable[Mapping] | None = None,
    terms: LoadedTerms | None = None,
) -> ValidationResult:
    """Drop sentences of *text* that use a loaded term outside an attributed quote.

    Only sections listed in the term config are checked; others come back unchanged.
    *claims* are extraction claim dicts, used to recognise a quote's speaker.
    """
    terms = terms or _default_terms()
    result = ValidationResult()
    if not terms.applies_to(section):
        result.text = text
        result.kept = [s for p in _PARAGRAPH_SPLIT_RE.split(text) for s in _split(p)]
        return result
    speakers = [c.speaker for c in claims_from(claims) if c.speaker]
    paragraphs: list[str] = []
    for paragraph in _PARAGRAPH_SPLIT_RE.split(text):
        kept_here: list[str] = []
        for sentence in _split(paragraph):
            if check_sentence(sentence, terms, speakers):
                result.dropped.append(DroppedSentence(sentence, REASON))
            else:
                kept_here.append(sentence)
                result.kept.append(sentence)
        if kept_here:
            paragraphs.append(" ".join(kept_here))
    result.text = "\n\n".join(paragraphs)
    return result


def check_chunk_tone(
    text: str, section: str | None, claims: Iterable[Mapping] | None = None
) -> str | None:
    """``"loaded_term"`` if any sentence of *text* fails the tone check, else None."""
    return REASON if validate_tone(text, section, claims).dropped else None
