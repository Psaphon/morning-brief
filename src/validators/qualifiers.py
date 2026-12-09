"""Qualifier check: a number keeps the condition its article gives it.

Extraction lists ``qualified_numbers``: a figure as written ("$14,400") and the article's
own short phrase that changes what it means ("already paid", "proposed", "per year"). A
written sentence fails when it uses such a number from an article it cites and keeps no
trace of the condition. Matched in code; no model call. A failing sentence is dropped,
never repaired.

* The number must match with its unit: "$14,400" is not "14,400 people", while
  "$1.2 million" equals "$1.2M". Plain years and unit-less numbers below 100 are skipped.
* The condition is kept when the sentence shares a content word with the qualifier (light
  stemming), or uses a word of the qualifier's family (``config/qualifier-families.toml``).
* A sentence passes when the same number is also given without that condition in another
  cited article, or in the same article's ``what_happened``.

``QUALIFIER_CHECK`` (``enforce``, ``warn`` or ``off``) sets what a failure does; see
``src/config.py``.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from ..summarizers.schema import MAX_QUALIFIED, QUALIFIER_MAX_WORDS
from .attribution import _split
from .grounding import _PARAGRAPH_SPLIT_RE

logger = logging.getLogger(__name__)

DEFAULT_FAMILIES_PATH = Path(__file__).resolve().parents[2] / "config" / "qualifier-families.toml"
REASON = "qualifier"
NEAR_CHARS = 120  # a condition sits next to its number
MODES = ("enforce", "warn", "off")

_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "″": '"', "′": "'"})


def normalize(text: str) -> str:
    """*text* lower-cased, quote style unified and whitespace collapsed."""
    return " ".join(text.translate(_QUOTES).lower().split())


def occurs(needle: str, haystack: str) -> bool:
    """True if *needle* is in *haystack* as whole words (case, whitespace, quotes ignored).

    "$14,400" does not occur in "$14,4000" or "$14,400.50".
    """
    needle, haystack = normalize(needle), normalize(haystack)
    if not needle:
        return False
    pattern = rf"(?<![\w]){re.escape(needle)}(?!\w|[.,]\d)"
    if not needle[0].isalnum():
        pattern = re.escape(needle) + r"(?!\w|[.,]\d)"
    return re.search(pattern, haystack) is not None


# --- qualified numbers as stored -------------------------------------------------------


@dataclass(frozen=True)
class Qualified:
    number: str
    qualifier: str


def _clean_item(item: Any) -> Qualified | None:
    if not isinstance(item, Mapping):
        return None
    number, qualifier = item.get("number"), item.get("qualifier")
    if not isinstance(number, str) or not isinstance(qualifier, str):
        return None
    number, qualifier = " ".join(number.split()), " ".join(qualifier.split())
    if not number or not qualifier or len(qualifier.split()) > QUALIFIER_MAX_WORDS:
        return None
    if not any(c.isdigit() for c in number):
        return None
    return Qualified(number, qualifier)


def qualified_from(value: Any) -> list[Qualified]:
    """Well-formed ``{number, qualifier}`` items of *value*; anything else is skipped.

    Never raises: a missing or malformed field (an extraction stored before the field
    existed, a post) gives ``[]``.
    """
    if not isinstance(value, list):
        return []
    out: list[Qualified] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        clean = _clean_item(item)
        if clean is None:
            continue
        key = (normalize(clean.number), normalize(clean.qualifier))
        if key in seen:
            continue
        seen.add(key)
        out.append(clean)
    return out[:MAX_QUALIFIED]


def clean_qualified_numbers(value: Any, article_text: str | None) -> list[dict[str, str]]:
    """The model's ``qualified_numbers``, cleaned against the article it read.

    Never raises: a malformed item is dropped and a malformed field becomes ``[]``. An
    item is kept only if its qualifier is a condition (``family_of``) and occurs in
    *article_text* near its number (case, whitespace and quote style ignored), so neither
    an invented qualifier nor a plain description reaches a writer.
    Without *article_text* nothing can be checked and the result is ``[]``.
    """
    if not article_text:
        return []
    kept: list[dict[str, str]] = []
    for item in qualified_from(value if isinstance(value, list) else []):
        if family_of(item.qualifier) and occur_together(item, article_text):
            kept.append({"number": item.number, "qualifier": item.qualifier})
        else:
            logger.debug("Dropping qualified number (no condition, or not found): %s", item)
    return kept


def occur_together(item: Qualified, article_text: str) -> bool:
    """True if the qualifier occurs within ``NEAR_CHARS`` of the number in the article."""
    text, number = normalize(article_text), normalize(item.number)
    start = text.find(number)
    while start >= 0:
        window = text[max(0, start - NEAR_CHARS) : start + len(number) + NEAR_CHARS]
        # occurs() on the window's tail end: a cut word there can only hide a match.
        if occurs(number, text[start : start + len(number) + 4]) and occurs(item.qualifier, window):
            return True
        start = text.find(number, start + 1)
    return False


def condition_lines(value: Any) -> list[str]:
    """``"$14,400: already paid"`` for each well-formed item of *value*."""
    return [f"{q.number}: {q.qualifier}" for q in qualified_from(value)]


# --- numbers with their units ----------------------------------------------------------

_SCALES = {
    "thousand": 1e3,
    "k": 1e3,
    "million": 1e6,
    "mn": 1e6,
    "m": 1e6,
    "billion": 1e9,
    "bn": 1e9,
    "b": 1e9,
    "trillion": 1e12,
    "tn": 1e12,
}
_CURRENCY_WORDS = {
    "dollar": "$",
    "dollars": "$",
    "euro": "€",
    "euros": "€",
    "pound": "£",
    "pounds": "£",
}
_NUMBER_RE = re.compile(
    r"(?<![\w.,])(?P<cur>US\$|[$€£¥])?"
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?:(?P<abbr>bn|tn|mn|[kmb])\b|\s?(?P<scale>thousand|million|billion|trillion)\b)?"
    r"(?P<pct>\s?%|\s(?:percent|per cent)\b)?",
    re.IGNORECASE,
)
_AFTER_RE = re.compile(r"[\s-]+([a-z][a-z'-]*)")
# Words after a number that are not what it counts.
_FUNCTION_WORDS = frozenset(
    """a an the of to in on at for by with and or but is are was were be been has have had
    it its this that these those as from than then not no so into over under about after
    before since until while who which what when where she he they we you i her his their
    our your will would could should may might can must do does did more less each per
    already up""".split()
)


@dataclass(frozen=True)
class Mention:
    """One number in a text: its key (currency or percent sign, value) and counted noun."""

    raw: str
    key: tuple[str, float]
    noun: str
    skip: bool  # a plain year or a unit-less number below 100


def _mention(m: re.Match[str], text: str) -> Mention:
    num = m.group("num")
    value = float(num.replace(",", ""))
    scale_word = (m.group("abbr") or m.group("scale") or "").lower()
    value *= _SCALES.get(scale_word, 1.0)
    unit = "%" if m.group("pct") else (m.group("cur") or "").replace("US$", "$")
    noun = ""
    after = _AFTER_RE.match(text, m.end())
    if after and not m.group("pct"):
        word = after.group(1).strip("'-")
        if word in _CURRENCY_WORDS and not unit:
            unit = _CURRENCY_WORDS[word]
        elif word not in _FUNCTION_WORDS:
            noun = stem(word)
    plain = not unit and not scale_word
    year = plain and "," not in num and "." not in num and len(num) == 4 and 1800 <= value <= 2199
    return Mention(
        m.group().strip(), (unit, round(value, 2)), noun, plain and (year or value < 100)
    )


def numbers_in(text: str) -> list[Mention]:
    """Every number in *text*, with its unit."""
    text = text.translate(_QUOTES)
    return [_mention(m, text) for m in _NUMBER_RE.finditer(text)]


def parse_number(text: str) -> Mention | None:
    """The first number in *text* ("$1.2 million"), or None."""
    found = numbers_in(text)
    return found[0] if found else None


def same_number(a: Mention, b: Mention) -> bool:
    """Same value and unit; the counted nouns must agree when both have one."""
    return a.key == b.key and (not a.noun or not b.noun or a.noun == b.noun)


# --- conditions ------------------------------------------------------------------------

_SUFFIXES = (
    "ations",
    "ation",
    "ments",
    "ment",
    "ings",
    "ally",
    "edly",
    "ing",
    "ed",
    "es",
    "ly",
    "al",
    "s",
)
_WORD_RE = re.compile(r"[a-z]+(?:'[a-z]+)?")
_STOPWORDS = _FUNCTION_WORDS | frozenset(
    """if up any all some there here also just only very said says say""".split()
)


def stem(word: str) -> str:
    """Light stemming: "proposed", "proposal" and "propose" all give "propos"."""
    w = word.lower().translate(_QUOTES)
    if w.endswith("'s"):
        w = w[:-2]
    for suffix in _SUFFIXES:
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            w = w[: -len(suffix)]
            break
    if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "lsz":
        w = w[:-1]
    if len(w) > 3 and w.endswith("e"):
        w = w[:-1]
    return w


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(normalize(text))


def content_stems(text: str) -> set[str]:
    """Stems of the words of *text* that carry meaning (no function words)."""
    return {stem(w) for w in _words(text) if w not in _STOPWORDS and len(w) > 1}


@dataclass(frozen=True)
class Family:
    name: str
    triggers: tuple[str, ...]  # a qualifier using one is a condition of this family
    words: tuple[str, ...] = ()  # more wording that keeps the condition in a sentence

    def keeps(self, text: str) -> bool:
        """True if *text* uses any wording of the family."""
        return self._hits(text, self.triggers + self.words) > 0

    def triggered(self, text: str) -> int:
        """How many of the family's triggers *text* uses."""
        return self._hits(text, self.triggers)

    @staticmethod
    def _hits(text: str, entries: Sequence[str]) -> int:
        norm = normalize(text)
        stems = {stem(w) for w in _words(norm)}
        count = 0
        for entry in entries:
            if entry.startswith("-"):
                found = re.search(rf"\w{re.escape(entry)}s?(?!\w)", norm)
            elif " " in entry or entry.endswith("ly"):  # "yearly" would stem to "year"
                pattern = re.escape(entry).replace(r"\*", r"(?:[\w-]+ ){0,2}[\w-]+")
                found = re.search(rf"(?<!\w){pattern}(?!\w)", norm)
            else:
                found = stem(entry) in stems
            count += bool(found)
        return count


def load_families(path: Path = DEFAULT_FAMILIES_PATH) -> tuple[Family, ...]:
    """Families from the config file; a missing or malformed file gives none (logged)."""
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as e:
        logger.warning("Qualifier families unusable (%s); only shared words keep a condition", e)
        return ()
    families = data.get("families")
    if not isinstance(families, dict):
        return ()
    out: list[Family] = []
    for name, body in families.items():
        if not isinstance(body, dict) or not isinstance(body.get("triggers"), list):
            continue
        triggers, words = (
            tuple(normalize(w) for w in body.get(key) or () if isinstance(w, str) and w.strip())
            for key in ("triggers", "words")
        )
        out.append(Family(str(name), triggers, words))
    return tuple(out)


@lru_cache(maxsize=1)
def _default_families() -> tuple[Family, ...]:
    return load_families()


def family_of(qualifier: str, families: Sequence[Family] | None = None) -> Family | None:
    """The one family whose triggers *qualifier* uses most (ties: the first), or None.

    None means the phrase is a description, not a condition.
    """
    best, best_hits = None, 0
    for family in _default_families() if families is None else families:
        hits = family.triggered(qualifier)
        if hits > best_hits:
            best, best_hits = family, hits
    return best


def keeps_condition(
    sentence: str, qualifier: str, families: Sequence[Family] | None = None
) -> bool:
    """True if *sentence* shares a content word with *qualifier* or uses its family."""
    if content_stems(sentence) & content_stems(qualifier):
        return True
    family = family_of(qualifier, families)
    return family is not None and family.keeps(sentence)


# --- the check -------------------------------------------------------------------------


@dataclass(frozen=True)
class Miss:
    """A number used without its condition."""

    number: str
    qualifier: str
    article_id: Any = None

    def __str__(self) -> str:
        return f'{self.number} without "{self.qualifier}"'


def _plain_sentences(article: Mapping) -> list[str]:
    """The article's own fact sentences: what_happened, details and statements."""
    parts = [article.get("summary") or article.get("what_happened") or ""]
    parts.extend(d for d in article.get("details") or () if isinstance(d, str))
    for claim in article.get("claims") or ():
        if isinstance(claim, Mapping):
            parts.extend(str(claim.get(k) or "") for k in ("text", "neutral"))
    return [s for p in parts if p for s in _split(p)]


def _given_bare(
    target: Mention,
    qualifier: str,
    sentences: Iterable[str],
    families: Sequence[Family] | None,
) -> bool:
    """True if one of *sentences* gives *target* without the condition."""
    for sentence in sentences:
        if any(same_number(target, m) for m in numbers_in(sentence)) and not keeps_condition(
            sentence, qualifier, families
        ):
            return True
    return False


def check_sentence(
    sentence: str, cited: Sequence[Mapping], families: Sequence[Family] | None = None
) -> Miss | None:
    """The first qualified number *sentence* uses without its condition, or None.

    *cited* are the extraction-bearing articles the sentence cites (``id``,
    ``qualified_numbers``, ``summary`` or ``what_happened``, ``details``, ``claims``).
    """
    used = [m for m in numbers_in(sentence) if not m.skip]
    if not used:
        return None
    for article in cited:
        for item in qualified_from(article.get("qualified_numbers")):
            target = parse_number(item.number)
            if target is None or target.skip:
                continue
            if not any(same_number(target, m) for m in used):
                continue
            if keeps_condition(sentence, item.qualifier, families):
                continue
            own = article.get("summary") or article.get("what_happened") or ""
            others = [s for a in cited if a is not article for s in _plain_sentences(a)]
            if _given_bare(target, item.qualifier, [*_split(own), *others], families):
                continue
            return Miss(item.number, item.qualifier, article.get("id"))
    return None


def check_chunk_qualifiers(text: str, cited: Sequence[Mapping]) -> Miss | None:
    """The first miss among the sentences of *text*, or None."""
    if not any(a.get("qualified_numbers") for a in cited):
        return None
    for paragraph in _PARAGRAPH_SPLIT_RE.split(text):
        for sentence in _split(paragraph):
            miss = check_sentence(sentence, cited)
            if miss is not None:
                return miss
    return None


@dataclass
class QualifierResult:
    text: str = ""
    kept: list[str] = field(default_factory=list)
    dropped: list[tuple[str, Miss]] = field(default_factory=list)


def validate_qualifiers(text: str, cited: Sequence[Mapping]) -> QualifierResult:
    """*text* without the sentences that drop a qualified number's condition."""
    result = QualifierResult()
    paragraphs: list[str] = []
    for paragraph in _PARAGRAPH_SPLIT_RE.split(text):
        kept_here: list[str] = []
        for sentence in _split(paragraph):
            miss = check_sentence(sentence, cited)
            if miss is None:
                kept_here.append(sentence)
                result.kept.append(sentence)
            else:
                result.dropped.append((sentence, miss))
        if kept_here:
            paragraphs.append(" ".join(kept_here))
    result.text = "\n\n".join(paragraphs)
    return result
