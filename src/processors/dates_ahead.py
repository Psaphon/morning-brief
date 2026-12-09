"""Dates ahead: a short list of confirmed upcoming dates, built in code (no model calls).

The extraction's ``status`` and ``event_date`` are hints, not facts: on live data an
upcoming treaty expiry came back ``ongoing``, and ``event_date`` is sometimes the
publication date. So an extraction qualifies only when:

* its ``event_date`` is after the run date (UTC) and at most ``DATES_AHEAD_DAYS`` later;
* its ``status`` is ``scheduled`` or ``ongoing``, its ``kind`` is ``news`` and it is not
  a roundup;
* its article belongs to a reader section (reader lane, not the Reading lane or section,
  not ``drop``);
* the article text itself names that day and month (:func:`confirms`). A year written
  with the date must match. A weekday alone does not count.

Entries live in the ``dates_ahead`` table (``src/db.py``), outside the 2-day article
retention, and keep their own copy of what they show. Every function that depends on
the day takes *today* as a parameter: there is no hidden clock.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from ..validators.grounding import split_sentences
from .lanes import DROP, FeedLanes, Sections

logger = logging.getLogger(__name__)

STATUSES = frozenset({"scheduled", "ongoing"})
MAX_WORDS = 30
MIN_SHARED_KEYS = 2  # topic keys two sources must share to be one event
READING_SECTION = "reading"

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTHS = (
    ("january", "jan"),
    ("february", "feb"),
    ("march", "mar"),
    ("april", "apr"),
    ("may",),
    ("june", "jun"),
    ("july", "jul"),
    ("august", "aug"),
    ("september", "sept", "sep"),
    ("october", "oct"),
    ("november", "nov"),
    ("december", "dec"),
)
_ORDINAL = r"(?:st|nd|rd|th)?"
_YEAR = r"((?:19|20)\d{2})"


def parse_event_date(value: Any) -> date | None:
    """*value* as a date when it is a strict ``YYYY-MM-DD`` string, else None."""
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value.strip()):
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        return None


def _date_patterns(day: date) -> list[tuple[re.Pattern[str], bool]]:
    """Patterns that name *day*: ``(pattern, year_required)``; group 1 is the year, if any."""
    month = "|".join(_MONTHS[day.month - 1])
    d = rf"0?{day.day}"
    m = rf"0?{day.month}"
    flags = re.IGNORECASE
    return [
        # December 12 / Dec. 12 / Dec 12th, 2026
        (
            re.compile(rf"\b(?:{month})\.?\s+{d}{_ORDINAL}(?![\d:])(?:,?\s+{_YEAR}(?!\d))?", flags),
            False,
        ),
        # 12 December / 12th of Dec. 2026
        (
            re.compile(
                rf"(?<![\d/.]){d}{_ORDINAL}\s+(?:of\s+)?(?:{month})(?![a-z])\.?(?:,?\s+{_YEAR}(?!\d))?",
                flags,
            ),
            False,
        ),
        # 12/12/2026 or 12/12/26 (US month/day order); never without a year
        (re.compile(rf"(?<![\d/]){m}/{d}/(\d{{4}}|\d{{2}})(?![\d/])"), True),
        # 2026-12-12
        (re.compile(rf"(?<!\d)({day.year})-{day.month:02d}-{day.day:02d}(?!\d)"), True),
    ]


def _year_matches(found: str | None, day: date) -> bool:
    if found is None:
        return True
    if len(found) == 2:
        return int(found) == day.year % 100
    return int(found) == day.year


def confirms(text: str, day: date) -> bool:
    """True if *text* names *day* by day and month, with no conflicting year."""
    if not text:
        return False
    for pattern, year_required in _date_patterns(day):
        for match in pattern.finditer(text):
            year = match.group(1)
            if year_required and year is None:
                continue
            if _year_matches(year, day):
                return True
    return False


def cut_words(text: str, max_words: int = MAX_WORDS) -> str:
    """*text* with at most *max_words* words, cut at a word with "…" when longer."""
    words = text.split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words]).rstrip(",;:—–-") + "…"


_MONTH_ABBR_END_RE = re.compile(
    r"\b(?:" + "|".join(a for names in _MONTHS for a in names[1:]) + r")\.$", re.IGNORECASE
)


def _sentences(text: str) -> list[str]:
    """``split_sentences``, but "Dec. 12" stays whole (it splits after "Dec.")."""
    out: list[str] = []
    for piece in split_sentences(text):
        if out and piece[:1].isdigit() and _MONTH_ABBR_END_RE.search(out[-1]):
            out[-1] = f"{out[-1]} {piece}"
        else:
            out.append(piece)
    return out


def entry_text(extraction: dict[str, Any], title: str, day: date) -> str | None:
    """The first ``what_happened`` or ``details`` sentence naming *day*, or the title if it
    names it. None otherwise: a headline alone does not say what happens on that day.

    *extraction* is the one saved after the validator, so dropped sentences are gone.
    """
    sentences = _sentences(extraction.get("what_happened") or "")
    for detail in extraction.get("details") or []:
        if isinstance(detail, str):
            sentences.extend(_sentences(detail))
    for sentence in sentences:
        if confirms(sentence, day):
            return cut_words(sentence)
    return cut_words(title) if confirms(title, day) else None


def _section(article: dict[str, Any], extraction: dict[str, Any], sections: Sections | None):
    """The reader section name the article belongs to, or None when it has none.

    Same routing as the page (``lanes.route_articles``): the extraction's section, else
    the feed category's; ``into`` followed. ``drop`` and Reading are not reader sections.
    """
    category = article.get("category") or ""
    if sections is None:
        return category or None
    sid = extraction.get("section")
    if sid not in sections.names:
        sid = sections.default_for(category)
    sid = sections.resolve(sid)
    if sid in (DROP, READING_SECTION):
        return None
    return sections.names[sid] if sid is not None else (category or None)


@dataclass
class Entry:
    date: str
    text: str
    title: str
    url: str
    source: str
    section: str
    topic_keys: list[str] = field(default_factory=list)


def select(
    candidates: list[dict[str, Any]],
    today: date,
    days: int,
    sections: Sections | None,
    lanes: FeedLanes | None,
) -> list[Entry]:
    """Entries for the extractions that qualify (see the module docstring).

    Each candidate is ``{"article": ..., "extraction": ...}``; the article carries its
    ``title``, ``url``, ``source``, ``category`` and ``full_text``. *days* of 0 turns
    the feature off.
    """
    if days <= 0:
        return []
    last = today + timedelta(days=days)
    out: list[Entry] = []
    for candidate in candidates:
        article, extraction = candidate["article"], candidate["extraction"]
        raw = extraction.get("event_date")
        if raw is None or raw == "":
            continue
        day = parse_event_date(raw)
        if day is None:
            logger.warning(
                "Dates ahead: skipping article %s, malformed event_date %r", article.get("id"), raw
            )
            continue
        if not today < day <= last:
            continue
        if extraction.get("status") not in STATUSES:
            continue
        if (extraction.get("kind") or "news") != "news" or extraction.get("is_roundup"):
            continue
        source = article.get("source") or ""
        if lanes is not None:
            feed_lanes = lanes.lanes_for(source)
            if "reader" not in feed_lanes or "reading" in feed_lanes:
                continue
        section = _section(article, extraction, sections)
        if section is None:
            continue
        title = " ".join(str(article.get("title") or "").split())
        if not confirms(f"{title}\n{article.get('full_text') or ''}", day):
            continue
        text = entry_text(extraction, title, day)
        if text is None:
            continue
        keys = [k for k in extraction.get("topic_keys") or [] if isinstance(k, str) and k]
        out.append(
            Entry(
                date=day.isoformat(),
                text=text,
                title=title,
                url=str(article.get("url") or ""),
                source=source,
                section=section,
                topic_keys=keys,
            )
        )
    return out


# --- storage ------------------------------------------------------------------------


def _keyset(keys: list[str]) -> set[str]:
    return {" ".join(k.lower().split()) for k in keys}


def prune(db, today: date) -> int:
    """Delete entries whose date has passed; returns the number deleted."""
    cur = db.conn.execute("DELETE FROM dates_ahead WHERE date < ?", (today.isoformat(),))
    db.conn.commit()
    return cur.rowcount


def record(db, entries: list[Entry], today: date) -> int:
    """Store *entries*; returns how many new entries were added.

    * The same URL updates its row (a later extraction may move the date).
    * The same event from another source (same date, at least two shared topic keys)
      joins the first entry as an extra link.
    * Storing what is already stored changes nothing.
    """
    conn = db.conn
    new = 0
    for e in entries:
        values = (e.date, e.text, e.title, e.source, e.section, json.dumps(e.topic_keys))
        row = conn.execute(
            "SELECT id, date, text, title, source, section, topic_keys FROM dates_ahead "
            "WHERE url = ?",
            (e.url,),
        ).fetchone()
        if row is not None:
            if tuple(row)[1:] != values:
                conn.execute(
                    "UPDATE dates_ahead SET date = ?, text = ?, title = ?, source = ?, "
                    "section = ?, topic_keys = ? WHERE id = ?",
                    (*values, row["id"]),
                )
            continue
        rows = conn.execute("SELECT id, date, topic_keys, also FROM dates_ahead").fetchall()
        holder = next(
            (r for r in rows if any(a["url"] == e.url for a in json.loads(r["also"]))), None
        )
        if holder is not None:
            if holder["date"] == e.date:
                continue  # already listed as another source of that entry
            also = [a for a in json.loads(holder["also"]) if a["url"] != e.url]
            conn.execute(
                "UPDATE dates_ahead SET also = ? WHERE id = ?", (json.dumps(also), holder["id"])
            )
        keys = _keyset(e.topic_keys)
        same = next(
            (
                r
                for r in rows
                if r["date"] == e.date
                and len(keys & _keyset(json.loads(r["topic_keys"]))) >= MIN_SHARED_KEYS
            ),
            None,
        )
        if same is not None:
            also = [a for a in json.loads(same["also"]) if a["url"] != e.url]
            also.append({"url": e.url, "source": e.source})
            conn.execute(
                "UPDATE dates_ahead SET also = ? WHERE id = ?", (json.dumps(also), same["id"])
            )
            continue
        conn.execute(
            "INSERT INTO dates_ahead (url, date, text, title, source, section, topic_keys, "
            "also, first_seen) VALUES (?, ?, ?, ?, ?, ?, ?, '[]', ?)",
            (e.url, *values, today.isoformat()),
        )
        new += 1
    conn.commit()
    return new


def load(db, today: date, days: int, limit: int) -> list[dict[str, Any]]:
    """Up to *limit* entries in the window after *today*, by date then first seen."""
    if limit <= 0 or days <= 0:
        return []
    rows = db.conn.execute(
        "SELECT date, text, title, url, source, section, also FROM dates_ahead "
        "WHERE date > ? AND date <= ? ORDER BY date, first_seen, id LIMIT ?",
        (today.isoformat(), (today + timedelta(days=days)).isoformat(), limit),
    ).fetchall()
    return [{**dict(r), "also": json.loads(r["also"])} for r in rows]


def label(day: str) -> str:
    """``2026-12-12`` as ``Dec 12``."""
    d = date.fromisoformat(day)
    return f"{d:%b} {d.day}"


@dataclass
class DatesAheadRun:
    new: int = 0
    shown: int = 0

    def metadata(self) -> dict[str, int]:
        return {"new": self.new, "shown": self.shown}


def update_and_load(
    db,
    candidates: list[dict[str, Any]],
    today: date,
    *,
    days: int,
    limit: int,
    sections: Sections | None,
    lanes: FeedLanes | None,
    run: DatesAheadRun,
) -> list[dict[str, Any]]:
    """Prune, record today's qualifying candidates, and return the entries to show."""
    if days <= 0:
        return []
    prune(db, today)
    run.new = record(db, select(candidates, today, days, sections, lanes), today)
    entries = load(db, today, days, limit)
    run.shown = len(entries)
    logger.info("Dates ahead: %d new, %d shown", run.new, run.shown)
    return entries
