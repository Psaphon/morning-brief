"""Per-article extraction schema, validation and word-limit trimming.

Ollama's structured output (``format``) constrains the model's reply to
``EXTRACTION_SCHEMA``; ``parse_extraction`` still validates it, because the
constraint does not guarantee a complete reply (a cut-off generation is valid
prefix text, not valid JSON) and the date format is not expressible in the schema.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

# Long articles otherwise list every name and figure, and the reply runs past
# num_predict mid-string (seen on hub: 7 of 100 replies cut off). Ten each keeps
# the useful ones; the prompt asks for the most important first.
MAX_LIST_ITEMS = 10

# Extra short facts beyond what_happened: at most this many, each one sentence of at
# most DETAIL_MAX_WORDS words.
MAX_DETAILS = 4
DETAIL_MAX_WORDS = 30

# Qualified numbers: few items and short phrases, so the reply stays well inside
# EXTRACT_NUM_PREDICT (a cut-off reply fails the article).
MAX_QUALIFIED = 5
QUALIFIER_MAX_WORDS = 8

STATUSES = ("happened", "scheduled", "ongoing")

# Story threads: at most this many topic keys, each at most TOPIC_KEY_MAX_WORDS words.
MAX_TOPIC_KEYS = 6
TOPIC_KEY_MAX_WORDS = 6

# Attribution: who is named (with the role the article gives them) and who said what.
# A claim of kind "quoted" or "reported" must name its speaker; a plain "stated" fact
# need not. Both lists are optional so an older reply (or stub) without them still parses.
MAX_PEOPLE = 10
MAX_CLAIMS = 6
CLAIM_KINDS = ("stated", "quoted", "reported")
ATTRIBUTED_KINDS = ("quoted", "reported")

# Tone: a claim whose source sentence is loaded or evaluative is marked "evaluative" and
# carries a ``neutral`` rewrite that states the concrete action. Writers use ``neutral``
# in place of the source wording; the original stays in ``text`` as the quotable words.
TONES = ("neutral", "evaluative")

# The closed list of reader sections an extraction may name (config/sections.toml).
# Kept here so the request schema needs no file read; tests/test_topic_routing.py checks
# it matches the file.
# What an article is: ``news`` (default), ``promo`` (ads, discounts, sponsored or
# membership offers), ``opinion``, or ``essay`` (history or explainer, no news event).
KINDS = ("news", "promo", "opinion", "essay")
DEFAULT_KIND = "news"

SECTION_IDS = (
    "us-politics",
    "florida-politics",
    "world-news",
    "crypto",
    "software-dev",
    "art",
    "science-space",
    "sports",
    "reading",
    "drop",
)

# What a reply must hold to be used. The request asks for more (EXTRACTION_SCHEMA).
PARSE_REQUIRED = (
    "what_happened",
    "details",
    "entities",
    "numbers",
    "event_date",
    "status",
    "is_roundup",
)

EXTRACTION_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "what_happened": {"type": "string"},
        "details": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_DETAILS},
        "entities": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_LIST_ITEMS},
        "numbers": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_LIST_ITEMS},
        "event_date": {"type": ["string", "null"]},
        "status": {"type": "string", "enum": list(STATUSES)},
        "is_roundup": {"type": "boolean"},
        "people": {
            "type": "array",
            "maxItems": MAX_PEOPLE,
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "role": {"type": "string"}},
                "required": ["name", "role"],
            },
        },
        "claims": {
            "type": "array",
            "maxItems": MAX_CLAIMS,
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "kind": {"type": "string", "enum": list(CLAIM_KINDS)},
                    "speaker": {"type": "string"},
                    "subject": {"type": "string"},
                    "tone": {"type": "string", "enum": list(TONES)},
                    "neutral": {"type": "string"},
                },
                "required": ["text", "kind", "speaker", "subject", "tone", "neutral"],
            },
        },
        # A figure and the article's own short phrase that changes what it means. Kept
        # only when both occur in the article (validators/qualifiers.py).
        "qualified_numbers": {
            "type": "array",
            "maxItems": MAX_QUALIFIED,
            "items": {
                "type": "object",
                "properties": {"number": {"type": "string"}, "qualifier": {"type": "string"}},
                "required": ["number", "qualifier"],
            },
        },
        "section": {"type": "string", "enum": list(SECTION_IDS)},
        "kind": {"type": "string", "enum": list(KINDS)},
        # Story threads: keys that name the story itself. Malformed values become [].
        "topic_keys": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": MAX_TOPIC_KEYS,
        },
        # Optional: only asked for when the article matched tickers (see the prompt).
        "ticker_sentiment": {"type": "object", "additionalProperties": {"type": "integer"}},
    },
    "required": [
        *PARSE_REQUIRED,
        # Required of the model, not of the parser. The model may skip an optional field:
        # adding topic_keys made it jump past people, claims, section and kind on every
        # article (2026-12-08).
        "people",
        "claims",
        "qualified_numbers",
        "section",
        "kind",
        "topic_keys",
    ],
}

# Without matched tickers the request carries the schema minus ticker_sentiment, so it
# is byte-identical to what it was before the field existed.
BASE_EXTRACTION_SCHEMA: dict = {
    **EXTRACTION_SCHEMA,
    "properties": {
        k: v for k, v in EXTRACTION_SCHEMA["properties"].items() if k != "ticker_sentiment"
    },
}

SENTIMENT_VALUES = (-1, 0, 1)

MAX_SENTENCES = 2

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# A sentence ends at . ! ? (optionally closed by a quote or bracket) followed by
# whitespace and a capital, digit or opening quote/bracket. Requiring that start keeps
# "U.S. officials" in one sentence. Without the closing-quote case, 'said: "Done." Reed
# said ...' was one sentence, and the attribution check credited Reed's claim to the
# first speaker (2026-12-10: 4 of 12 politics chunks dropped).
_SENTENCE_SPLIT_RE = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"'”’)\]]))\s+(?=[\"'“‘(\[]?[A-Z0-9])")

# A piece ending in one of these is not a sentence end; it joins the next piece.
# Months join only before a digit ("Dec. 9"); titles always ("Rep. Lois Frankel");
# initialisms ("U.S.") before a title or a name word ("U.S. Rep. ...",
# "U.S. District Judge ..."), but not before a new sentence ("U.S. Sales rose").
_MONTH_ABBR = ("Jan", "Feb", "Mar", "Apr", "Jun", "Jul", "Aug", "Sep", "Sept", "Oct", "Nov", "Dec")
_TITLE_ABBR = (  # only words that come before a name, never at a sentence's end
    "Sen",
    "Rep",
    "Gov",
    "Lt",
    "Gen",
    "Col",
    "Sgt",
    "Capt",
    "Adm",
    "Cmdr",
    "Dr",
    "Mr",
    "Mrs",
    "Ms",
    "Prof",
    "Rev",
    "Hon",
    "Sec",
    "Pres",
    "Supt",
    "Det",
    "St",
    "Ft",
    "Mt",
)
_MONTH_END_RE = re.compile(rf"\b(?:{'|'.join(_MONTH_ABBR)})\.$")
_TITLE_END_RE = re.compile(rf"(?:^|[\s(])(?:{'|'.join(_TITLE_ABBR)})\.$")
_INITIALISM_END_RE = re.compile(r"\b(?:[A-Z]\.){2,}$")
_TITLE_START_RE = re.compile(rf"^(?:{'|'.join(_TITLE_ABBR)})\.(?:\s|-|$)")
# Words that follow an initialism inside a name ("U.S. District Judge", "U.S. Senate").
# A plain capitalised name is not enough: "... in the U.S. Harbor Freight said" is two
# sentences.
_INITIALISM_NAME_WORDS = (
    "District",
    "Attorney",
    "Attorneys",
    "Supreme",
    "Senate",
    "House",
    "Army",
    "Navy",
    "Air",
    "Marine",
    "Marines",
    "Coast",
    "Department",
    "Embassy",
    "Treasury",
    "Postal",
    "Open",
    "Court",
    "Circuit",
    "Customs",
    "Border",
    "Space",
    "Forest",
    "Census",
)
_NAME_START_RE = re.compile(rf"^(?:{'|'.join(_INITIALISM_NAME_WORDS)})\b")


def split_text_sentences(text: str) -> list[str]:
    """Sentences of *text*, whitespace collapsed; abbreviations do not end a sentence.

    "Wednesday, Dec. 9", "sponsored by U.S. Rep. Lois Frankel" and "Sen. Ana Vale" stay
    in one sentence. Before this, a two-sentence summary was cut at "Dec." or "U.S."
    """
    out: list[str] = []
    for piece in _SENTENCE_SPLIT_RE.split(" ".join(text.split())):
        if not piece:
            continue
        if out and _joins(out[-1], piece):
            out[-1] = f"{out[-1]} {piece}"
        else:
            out.append(piece)
    return out


def _joins(before: str, piece: str) -> bool:
    if _TITLE_END_RE.search(before):
        return True
    if _MONTH_END_RE.search(before):
        return piece[:1].isdigit()
    if _INITIALISM_END_RE.search(before):
        return bool(_TITLE_START_RE.match(piece) or _NAME_START_RE.match(piece))
    return False


# Page-chrome counts a site prints around an article ("66 images, 0 videos", "1,200 words",
# "word count"). They describe the page, never the events it reports.
_PAGE_CHROME_RE = re.compile(
    r"\b\d[\d,]*\s+(?:images?|photos?|pictures?|videos?|words?|slides?)\b|\bword count\b",
    re.IGNORECASE,
)


def is_page_chrome(text: str) -> bool:
    """True if *text* states an image, video or word count of the page itself."""
    return bool(_PAGE_CHROME_RE.search(text))


def _drop_page_chrome(text: str) -> str:
    """*text* without page-chrome sentences."""
    return " ".join(s for s in split_text_sentences(text) if not is_page_chrome(s))


class ExtractionError(ValueError):
    """The model's reply is not a valid extraction."""


def trim_words(text: str, max_words: int, max_sentences: int = MAX_SENTENCES) -> str:
    """Trim *text* to at most *max_sentences* sentences (default two) and *max_words* words.

    Cuts at the last sentence boundary that fits. If even the first sentence is
    over the limit, hard-cuts it at *max_words* words.
    """
    text = " ".join(text.split())
    sentences = split_text_sentences(text)[:max_sentences]

    kept: list[str] = []
    words = 0
    for sentence in sentences:
        count = len(sentence.split())
        if words + count > max_words:
            break
        kept.append(sentence)
        words += count

    if kept:
        return " ".join(kept)
    return " ".join(sentences[0].split()[:max_words]) if sentences else ""


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _clean_people(value: Any) -> list[dict[str, str]]:
    """Validate ``people``: a list of ``{name, role}`` with a non-empty name.

    An empty role is allowed: it records that the article gives none, and the output
    validator then refuses to introduce that person.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise ExtractionError("people must be a list")
    people: list[dict[str, str]] = []
    for item in value:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("role", ""), str)
        ):
            raise ExtractionError("each person must be an object with a string name and role")
        name = " ".join(item["name"].split())
        if not name:
            raise ExtractionError("each person needs a name")
        people.append({"name": name, "role": " ".join(item.get("role", "").split())})
    return people[:MAX_PEOPLE]


def _clean_claims(value: Any) -> list[dict[str, str]]:
    """Validate ``claims``: a quoted or reported claim must have a ``speaker``."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ExtractionError("claims must be a list")
    claims: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ExtractionError("each claim must be an object")
        fields = {k: item.get(k, "") for k in ("text", "kind", "speaker", "subject")}
        if not all(isinstance(v, str) for v in fields.values()):
            raise ExtractionError("claim text, kind, speaker and subject must be strings")
        fields = {k: " ".join(v.split()) for k, v in fields.items()}
        tone, neutral = item.get("tone") or "neutral", item.get("neutral") or ""
        if tone not in TONES or not isinstance(neutral, str):
            raise ExtractionError(f"claim tone must be one of {', '.join(TONES)}")
        neutral = " ".join(neutral.split())
        if tone == "evaluative" and not neutral:
            raise ExtractionError("an evaluative claim needs a neutral rewrite")
        if not fields["text"]:
            raise ExtractionError("each claim needs text")
        if fields["kind"] not in CLAIM_KINDS:
            raise ExtractionError(f"claim kind must be one of {', '.join(CLAIM_KINDS)}")
        if fields["kind"] in ATTRIBUTED_KINDS and not fields["speaker"]:
            raise ExtractionError(f"a {fields['kind']} claim needs a speaker")
        if tone == "evaluative":
            fields.update(tone=tone, neutral=neutral)
        claims.append(fields)
    return claims[:MAX_CLAIMS]


def _clean_ticker_sentiment(value: Any, allowed: frozenset[str]) -> dict[str, int]:
    """Keep only requested tickers whose value is exactly the int -1, 0 or 1.

    Never raises: anything else (wrong type, unrequested key, bool, 0.5, "bullish")
    is dropped, so a bad sentiment can never fail or retry an extraction.
    """
    if not isinstance(value, dict):
        if value is not None:
            logger.debug("Dropping ticker_sentiment of type %s", type(value).__name__)
        return {}
    clean: dict[str, int] = {}
    for key, val in value.items():
        if key not in allowed:
            logger.debug("Dropping unrequested ticker_sentiment key")
        elif type(val) is not int or val not in SENTIMENT_VALUES:
            logger.debug("Dropping invalid ticker_sentiment value for %s", key)
        else:
            clean[key] = val
    return clean


def clean_topic_keys(value: Any) -> list[str]:
    """Topic keys as written, whitespace collapsed, case-insensitive repeats removed.

    Never raises: a non-list becomes ``[]``; non-strings, empty keys and keys longer than
    ``TOPIC_KEY_MAX_WORDS`` words are dropped; at most ``MAX_TOPIC_KEYS`` are kept.
    Matching compares them lower-cased (``src/stories/match.py``).
    """
    if not isinstance(value, list):
        return []
    keys: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        key = " ".join(item.split())
        if not key or len(key.split()) > TOPIC_KEY_MAX_WORDS or key.lower() in seen:
            continue
        seen.add(key.lower())
        keys.append(key)
    return keys[:MAX_TOPIC_KEYS]


def parse_extraction(
    raw: str,
    max_words: int,
    allowed_tickers: Iterable[str] = (),
    *,
    article_text: str | None = None,
) -> dict:
    """Parse and validate a model reply; ``what_happened`` is trimmed to *max_words*.

    Each ``details`` item is trimmed to one sentence of at most ``DETAIL_MAX_WORDS``
    words; items left empty are dropped and at most ``MAX_DETAILS`` are kept.

    ``people`` (``{name, role}``) and ``claims`` (``{text, kind, speaker, subject}``, plus
    ``tone`` and ``neutral`` when the source sentence is evaluative) are optional and
    default to ``[]``; a ``quoted`` or ``reported`` claim without a ``speaker`` is invalid.

    ``section`` is the id of a reader section (``SECTION_IDS``); a missing or unknown
    value becomes ``None`` (the feed's own section is used) and never raises.

    ``kind`` is one of ``KINDS``; a missing or invalid value becomes ``news`` and never raises.

    ``ticker_sentiment`` keeps only keys in *allowed_tickers* whose value is exactly the
    int -1, 0 or 1; it is ``{}`` when nothing valid remains and never raises.

    ``topic_keys`` is cleaned by ``clean_topic_keys`` and never raises.

    ``qualified_numbers`` (``{number, qualifier}``) keeps only items whose number and
    qualifier both occur in *article_text* (``clean_qualified_numbers``); it is ``[]``
    without *article_text* and never raises.

    Raises:
        ExtractionError: not valid JSON, not an object, a field is missing or of the
            wrong type, ``status`` is not an allowed value, or ``event_date`` is
            neither null nor a real ``YYYY-MM-DD`` date.
    """
    from ..validators.qualifiers import clean_qualified_numbers  # imports this module

    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as e:
        raise ExtractionError(f"reply is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ExtractionError("reply is not a JSON object")

    for name in PARSE_REQUIRED:
        if name not in data:
            raise ExtractionError(f"missing field {name!r}")

    what = data["what_happened"]
    if not isinstance(what, str) or not what.strip():
        raise ExtractionError("what_happened must be a non-empty string")
    for name in ("details", "entities", "numbers"):
        if not _is_str_list(data[name]):
            raise ExtractionError(f"{name} must be a list of strings")
    if data["status"] not in STATUSES:
        raise ExtractionError(f"status must be one of {', '.join(STATUSES)}")
    if not isinstance(data["is_roundup"], bool):
        raise ExtractionError("is_roundup must be a boolean")

    event_date = data["event_date"]
    if event_date is not None:
        if not isinstance(event_date, str) or not _DATE_RE.match(event_date):
            raise ExtractionError("event_date must be YYYY-MM-DD or null")
        try:
            datetime.strptime(event_date, "%Y-%m-%d")
        except ValueError as e:
            raise ExtractionError(f"event_date is not a real date: {event_date}") from e

    what = _drop_page_chrome(what)
    if not what:
        raise ExtractionError("what_happened only states page metadata")
    details = [
        trim_words(_drop_page_chrome(d), DETAIL_MAX_WORDS, max_sentences=1) for d in data["details"]
    ]
    details = [d for d in details if d][:MAX_DETAILS]
    entities = [e for e in data["entities"] if not is_page_chrome(e)]
    numbers = [n for n in data["numbers"] if not is_page_chrome(n)]

    return {
        "what_happened": trim_words(what, max_words),
        "details": details,
        "entities": entities,
        "numbers": numbers,
        "event_date": event_date,
        "status": data["status"],
        "is_roundup": data["is_roundup"],
        "section": data.get("section") if data.get("section") in SECTION_IDS else None,
        "kind": data.get("kind") if data.get("kind") in KINDS else DEFAULT_KIND,
        "people": _clean_people(data.get("people")),
        "claims": _clean_claims(data.get("claims")),
        "ticker_sentiment": _clean_ticker_sentiment(
            data.get("ticker_sentiment"), frozenset(allowed_tickers)
        ),
        "topic_keys": clean_topic_keys(data.get("topic_keys")),
        "qualified_numbers": clean_qualified_numbers(data.get("qualified_numbers"), article_text),
    }
