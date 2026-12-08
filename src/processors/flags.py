"""Flags for a downstream triage tool: a cheap keyword net over today's articles.

The contract is one shared directory, ``$MORNING_BRIEF_LINK_DIR``:

* ``interests/*.toml`` — flag files written by the operator's tooling, read here.
* ``flags/YYYY-MM-DD.jsonl`` — flag records written here, one JSON object per line.

A flag file looks like an interests file with ``action = "flag"``::

    action = "flag"
    label = "Worth a look"        # optional; tags matching bullets on the page
    min_score = 3                 # optional (default 3)

    [keywords]
    term = 2                      # weight, an integer from 1 to 5

An operator interests file (``$MORNING_BRIEF_INTERESTS``) with ``action = "flag"`` is a
flag file too, and only that. Flag files never touch interest scores: they add their
label through the existing label path and produce flags, nothing else.

Flag records come from web articles and are read by an agent downstream, so they are
untrusted data with fixed fields, capped lengths, no control characters and no full
text. Nothing here is ever fatal to the brief.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import tomllib
import unicodedata
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..timeutil import normalise_timestamp, parse_timestamp
from .interest import DEFAULT_PATH, ENV_VAR, FLAG_ACTION, Interests, _haystack, _matches

logger = logging.getLogger(__name__)

INTERESTS_SUBDIR = "interests"
FLAGS_SUBDIR = "flags"
MAX_FILES = 20
MAX_FILE_BYTES = 100 * 1024
DEFAULT_MIN_SCORE = 3
MIN_WEIGHT, MAX_WEIGHT = 1, 5
MAX_TERM_CHARS = 100
MAX_LABEL_CHARS = 60
LANES = frozenset({"reader", "reading"})
PER_SOURCE = 2
REPEAT_DAYS = 30
# The downstream reader's limits.
MAX_URL_CHARS = 2048
MAX_RECORDS = 50
MAX_OUTPUT_BYTES = 1024 * 1024
# Record caps.
TITLE_CHARS = 200
SOURCE_CHARS = 200
WHAT_HAPPENED_WORDS = 60
RECORD_KEYS = (
    "url",
    "title",
    "source",
    "published",
    "matched_keywords",
    "score",
    "what_happened",
)


@dataclass(frozen=True)
class FlagFile:
    """One loaded flag file."""

    name: str
    keywords: dict[str, int]
    min_score: int = DEFAULT_MIN_SCORE
    label: str | None = None


@dataclass
class FlagRun:
    """What one run did, for ``last_run.json``."""

    files: int = 0
    matched: int = 0
    written: int = 0

    def metadata(self) -> dict[str, int]:
        return {"files": self.files, "matched": self.matched, "written": self.written}


@dataclass(frozen=True)
class Candidate:
    article: dict[str, Any]
    score: int
    terms: tuple[str, ...]
    newest: datetime = field(default=datetime.min.replace(tzinfo=timezone.utc))


# --- Loading -----------------------------------------------------------------------


def _int_value(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_flag_file(data: dict[str, Any], name: str) -> FlagFile | None:
    """A :class:`FlagFile` from parsed TOML, or None (warned) when the file is unusable."""
    min_score = data.get("min_score", DEFAULT_MIN_SCORE)
    if _int_value(min_score) is None or min_score < 1:
        logger.warning("Flag file %s: min_score must be a positive integer; skipped", name)
        return None

    label = data.get("label")
    if label is not None:
        label = clean_text(label, MAX_LABEL_CHARS) if isinstance(label, str) else ""
        if not label:
            logger.warning("Flag file %s: label is not usable text; no label", name)
            label = None

    raw_keywords = data.get("keywords")
    if not isinstance(raw_keywords, dict):
        logger.warning("Flag file %s: no [keywords] table; skipped", name)
        return None
    keywords: dict[str, int] = {}
    for term, weight in raw_keywords.items():
        key = clean_text(term, MAX_TERM_CHARS + 1).lower()
        w = _int_value(weight)
        if not key or len(key) > MAX_TERM_CHARS or w is None or not MIN_WEIGHT <= w <= MAX_WEIGHT:
            logger.warning("Flag file %s: ignoring invalid keyword %r", name, term)
            continue
        keywords[key] = max(w, keywords.get(key, w))
    if not keywords:
        logger.warning("Flag file %s: no valid keywords; skipped", name)
        return None
    return FlagFile(name=name, keywords=keywords, min_score=min_score, label=label)


def _read_toml(path: Path) -> dict[str, Any] | None:
    """Parsed TOML of a regular file of at most MAX_FILE_BYTES, or None (warned)."""
    try:
        if path.is_symlink() or not path.is_file():
            logger.warning("Flag file %s is not a regular file; skipped", path)
            return None
        if path.stat().st_size > MAX_FILE_BYTES:
            logger.warning("Flag file %s is over %d bytes; skipped", path, MAX_FILE_BYTES)
            return None
        with path.open("rb") as fh:
            raw = fh.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            logger.warning("Flag file %s is over %d bytes; skipped", path, MAX_FILE_BYTES)
            return None
        return tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        logger.warning("Could not read flag file %s: %s", path, exc)
        return None


def _operator_flag_files(spec: str) -> list[FlagFile]:
    files: list[FlagFile] = []
    for raw in spec.split(":"):
        if not raw.strip():
            continue
        path = Path(raw.strip()).expanduser()
        if not path.is_file():
            continue  # load_interests already logs a missing file
        try:
            with path.open("rb") as fh:
                head = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError):
            continue  # load_interests already warns
        if head.get("action") != FLAG_ACTION:
            continue  # an ordinary interests file
        data = _read_toml(path)
        parsed = parse_flag_file(data, str(path)) if data is not None else None
        if parsed:
            files.append(parsed)
    return files


def _link_flag_files(link_dir: Path) -> list[FlagFile]:
    folder = link_dir / INTERESTS_SUBDIR
    if not folder.is_dir():
        logger.info("No flag files directory at %s", folder)
        return []
    paths = sorted(folder.glob("*.toml"), key=lambda p: p.name)
    if len(paths) > MAX_FILES:
        logger.warning(
            "%d flag files in %s; reading the first %d by name", len(paths), folder, MAX_FILES
        )
        paths = paths[:MAX_FILES]
    files: list[FlagFile] = []
    for path in paths:
        data = _read_toml(path)
        if data is None:
            continue
        if data.get("action") != FLAG_ACTION:
            logger.warning('Flag file %s does not set action = "flag"; ignored', path)
            continue
        parsed = parse_flag_file(data, str(path))
        if parsed:
            files.append(parsed)
    return files


def load_flag_files(link_dir: Path | None, spec: str | None = None) -> list[FlagFile]:
    """Flag files from the operator interests (``spec``) and ``link_dir``. Never raises."""
    if spec is None:
        spec = os.environ.get(ENV_VAR) or DEFAULT_PATH
    try:
        files = _operator_flag_files(spec)
        if link_dir is not None:
            files += _link_flag_files(link_dir)
    except Exception:
        logger.exception("Flag files could not be loaded; no flags this run")
        return []
    if files:
        logger.info("Loaded %d flag file(s)", len(files))
    return files


def with_flag_labels(interests: Interests, files: list[FlagFile]) -> Interests:
    """*interests* plus the flag files' labels; keywords and feed minimums are untouched."""
    extra = [(f.label, frozenset(f.keywords)) for f in files if f.label]
    if not extra:
        return interests
    return replace(interests, labelled=[*interests.labelled, *extra])


# --- Selection ---------------------------------------------------------------------


def clean_text(value: Any, limit: int) -> str:
    """*value* as one line: control, format and separator characters become spaces,
    whitespace runs collapse, and the result is cut to *limit* characters. Linear time."""
    if not isinstance(value, str):
        return ""
    out: list[str] = []
    space = True  # drops leading whitespace
    for ch in value:
        if ch.isspace() or unicodedata.category(ch)[0] in "CZ":
            if not space:
                out.append(" ")
                space = True
            continue
        out.append(ch)
        space = False
    return "".join(out).strip()[:limit].rstrip()


def safe_url(value: Any) -> str | None:
    """*value* when it is a plain http(s) URL the downstream reader accepts, else None."""
    if not isinstance(value, str) or not value or len(value) > MAX_URL_CHARS:
        return None
    if not value.isascii() or any(ch.isspace() or not ch.isprintable() for ch in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    return value


def score_article(article: dict[str, Any], files: list[FlagFile]) -> tuple[int, tuple[str, ...]]:
    """(score, matched terms) under the file where *article* scores highest at or above
    its ``min_score``; (0, ()) when no file reaches its minimum. Ties go to the first file."""
    text = _haystack(article)
    best: tuple[int, tuple[str, ...]] = (0, ())
    for f in files:
        terms = tuple(sorted(t for t in f.keywords if _matches(t, text)))
        score = sum(f.keywords[t] for t in terms)
        if score >= f.min_score and score > best[0]:
            best = (score, terms)
    return best


def _newest(article: dict[str, Any]) -> datetime:
    for key in ("published_at", "fetched_at"):
        dt = parse_timestamp(article.get(key))
        if dt is not None:
            return dt
    return datetime.min.replace(tzinfo=timezone.utc)


def eligible(article: dict[str, Any], lanes: Any, kinds: dict[Any, str | None]) -> bool:
    """Reader or Reading lane; not a duplicate, post, promo or roundup; a usable URL."""
    source = article.get("source") or ""
    if not (LANES & lanes.lanes_for(source)) or lanes.kind_for(source) == "post":
        return False
    if article.get("duplicate_of") is not None or article.get("is_roundup"):
        return False
    if kinds.get(article.get("id")) == "promo":
        return False
    return safe_url(article.get("url")) is not None


def select(
    articles: list[dict[str, Any]],
    files: list[FlagFile],
    *,
    lanes: Any,
    kinds: dict[Any, str | None],
    recent: set[str],
    limit: int,
) -> tuple[list[Candidate], int]:
    """(chosen candidates, articles that matched). Highest score first, then newest,
    at most PER_SOURCE per source and *limit* in all; *recent* URLs are skipped."""
    matched: list[Candidate] = []
    for article in articles:
        if not eligible(article, lanes, kinds):
            continue
        score, terms = score_article(article, files)
        if score:
            matched.append(Candidate(article, score, terms, _newest(article)))
    matched.sort(key=lambda c: (-c.score, -c.newest.timestamp(), c.article.get("url") or ""))
    chosen: list[Candidate] = []
    per_source: dict[str, int] = {}
    for c in matched:
        if len(chosen) >= limit:
            break
        if c.article["url"] in recent:
            continue
        source = c.article.get("source") or ""
        if per_source.get(source, 0) >= PER_SOURCE:
            continue
        per_source[source] = per_source.get(source, 0) + 1
        chosen.append(c)
    return chosen, len(matched)


def build_record(candidate: Candidate, what_happened: str | None) -> dict[str, Any]:
    """The flag record: exactly RECORD_KEYS, cleaned and capped."""
    a = candidate.article
    summary = None
    if what_happened:
        words = clean_text(what_happened, len(what_happened)).split(" ")
        summary = " ".join(words[:WHAT_HAPPENED_WORDS]) or None
    return {
        "url": a["url"],
        "title": clean_text(a.get("title"), TITLE_CHARS),
        "source": clean_text(a.get("source"), SOURCE_CHARS),
        "published": normalise_timestamp(a.get("published_at")),
        "matched_keywords": list(candidate.terms),
        "score": candidate.score,
        "what_happened": summary,
    }


# --- Output ------------------------------------------------------------------------


class FlagWriteError(Exception):
    """The flag file could not be written (logged by the caller)."""


def encode(record: dict[str, Any]) -> str:
    return json.dumps(record, ensure_ascii=True, separators=(",", ":"))


def _read_existing(target: Path) -> list[dict[str, Any]]:
    """Today's earlier records; a symlink at *target* is refused."""
    try:
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise FlagWriteError(f"refusing {target}: {exc}") from exc
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read(2 * MAX_OUTPUT_BYTES)
    records: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and set(rec) == set(RECORD_KEYS) and safe_url(rec["url"]):
            records.append(rec)
    return records


def write_flags(
    flags_dir: Path, day: str, records: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Write ``flags_dir/<day>.jsonl`` atomically: today's earlier records plus the new
    ones, no URL twice, within the reader's limits. Returns (earlier, added)."""
    if not flags_dir.is_dir() or flags_dir.is_symlink():
        raise FlagWriteError(f"{flags_dir} is not a directory")
    target = flags_dir / f"{day}.jsonl"
    if target.is_symlink():
        raise FlagWriteError(f"refusing symlink at {target}")
    earlier = _read_existing(target)
    seen = {r["url"] for r in earlier}
    added: list[dict[str, Any]] = []
    for rec in records:
        if rec["url"] not in seen and len(earlier) + len(added) < MAX_RECORDS:
            seen.add(rec["url"])
            added.append(rec)
    while added and len("".join(encode(r) + "\n" for r in earlier + added)) > MAX_OUTPUT_BYTES:
        added.pop()
    if not added:
        return earlier, []

    body = "".join(encode(r) + "\n" for r in earlier + added).encode("ascii")
    fd, tmp = tempfile.mkstemp(dir=flags_dir, prefix=f".{day}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(body)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return earlier, added


# --- One run -----------------------------------------------------------------------


def run_flags(
    config: Any,
    db: Any,
    lanes: Any,
    files: list[FlagFile],
    run: FlagRun,
    *,
    now: datetime | None = None,
) -> None:
    """Flag today's articles into the link directory. Logs and returns on any error."""
    run.files = len(files)
    try:
        if not files:
            return
        if config.flags_per_run <= 0:
            logger.info("Flags off (FLAGS_PER_RUN=0)")
            return
        if config.link_dir is None:
            logger.info("No link directory (MORNING_BRIEF_LINK_DIR); no flags written")
            return
        now = now or datetime.now(timezone.utc)
        articles = db.get_todays_articles()
        kinds = db.get_extraction_kinds([a["id"] for a in articles])
        recent = db.flagged_urls_since(now - timedelta(days=REPEAT_DAYS))
        chosen, run.matched = select(
            articles, files, lanes=lanes, kinds=kinds, recent=recent, limit=config.flags_per_run
        )
        flags_dir = config.link_dir / FLAGS_SUBDIR
        day = now.strftime("%Y-%m-%d")
        if not chosen and not (flags_dir / f"{day}.jsonl").exists():
            logger.info("Flags: %d matched, none to write", run.matched)
            return
        summaries = db.get_extraction_what_happened([c.article["id"] for c in chosen])
        records = [build_record(c, summaries.get(c.article["id"])) for c in chosen]
        earlier, added = write_flags(flags_dir, day, records)
        run.written = len(added)
        logger.info("Flags: %d matched, %d written to %s", run.matched, run.written, flags_dir)
        # Only now that the file is in place. Earlier records are recorded again so a
        # crash between the file and the database heals on the next run.
        db.record_flagged([r["url"] for r in earlier + added], now, keep_days=REPEAT_DAYS)
    except Exception:
        logger.exception("Flags failed; the brief goes on")
