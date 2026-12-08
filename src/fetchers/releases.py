"""For the stack: new GitHub releases of the tools this fleet runs, built in code.

No model calls: release notes are not news, and running the local model on them costs
GPU time for poor text. Releases are never stored as articles, so signals, stories,
Reading, Dates ahead and interest flags never see them.

* Repos come from ``config/stack-releases.toml`` (``STACK_RELEASES_FILE``): ``[[repo]]``
  entries with ``repo = "owner/name"``, optional ``name`` and ``major_minor_only``.
* Each repo's ``https://github.com/<repo>/releases.atom`` is fetched with the other feeds:
  15 s and 2 MB per repo, https to github.com only (redirects are followed only within
  github.com, so a renamed repo still works). A failing repo never affects the others.
* New means published after that repo's last shown release (kept in the
  ``stack_releases`` table) and at most 3 days old; a repo's first run shows only the
  last 24 hours. Several new releases of one repo become one line: the newest version
  and "+N more".
* Prerelease tags (rc, beta, alpha, dev, pre, nightly) are skipped; with
  ``major_minor_only``, so are patch releases. A release whose notes mention a CVE or
  GHSA id, a security fix or release, or a vulnerability is marked ``security``: it
  sorts first and is never skipped or cut by ``STACK_RELEASES_MAX``.
* Each line has at most one highlight: the first useful bullet or sentence of the notes
  (for a security release, the one with the match), plain text, at most 20 words.
* The state is saved only after the page is built (:func:`save_state`), so a failed run
  loses nothing, and a same-day re-run compares against the previous day's state and
  shows the same list.
"""

from __future__ import annotations

import asyncio
import calendar
import logging
import re
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import cached_property
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import feedparser
import httpx

from ..http import make_client
from .rss import html_to_text

logger = logging.getLogger(__name__)

DEFAULT_RELEASES_FILE = Path("config/stack-releases.toml")
DEFAULT_RELEASES_MAX = 8
FETCH_TIMEOUT = 15.0
MAX_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
ALLOWED_HOST = "github.com"
NEW_MAX_AGE = timedelta(days=3)
FIRST_RUN_AGE = timedelta(hours=24)
HIGHLIGHT_WORDS = 20

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TAG_PATH_RE = re.compile(r"^/[^/]+/[^/]+/releases/tag/(.+)$")
# v1.2.3, 1.2.3, name-v1.2.3 (the version must start the tag or follow a separator)
_VERSION_RE = re.compile(r"(?:^|[^0-9A-Za-z])v?(\d+)\.(\d+)(?:\.(\d+))?", re.I)
_PRERELEASE_RE = re.compile(r"(?<![a-z])(?:rc|beta|alpha|dev|pre|nightly)", re.I)
_SECURITY_RE = re.compile(
    r"\bCVE-\d{4}-\d{4,}\b|\bGHSA(?:-[0-9a-z]{4}){3}\b"
    r"|\bsecurity\s+(?:fix(?:es)?|release)\b|\bvulnerabilit(?:y|ies)\b",
    re.I,
)

# Notes markup that never yields a highlight: dropped with its content.
_DROP_BLOCK_RE = re.compile(
    r"<(script|style|h[1-6]|template|noscript)\b[^>]*>.*?</\1\s*>|<!--.*?-->", re.I | re.S
)
_SCRIPT_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_URL_RE = re.compile(r"\bhttps?://\S+", re.I)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_BULLET_RE = re.compile(r"^(?:[*\-•·+]|\d+[.)])\s+")
# GitHub's generated "by @user in https://github.com/.../pull/1" (or "in #1") suffix.
_ATTRIBUTION_RE = re.compile(r" (?:by @[\w-]+(?: in \S+)?|in #\d+) ?\.?$", re.I)
_SKIP_LINE_RES = tuple(
    re.compile(p, re.I)
    for p in (
        r"^what'?s\s+changed\b",
        r"^new\s+contributors?\b",
        r"^(?:\*\*)?full\s+changelog\b",
        r"^(?:changelog|release\s+notes|changes|highlights|features|bug\s*fixes|fixes)\s*:?$",
        r"\bmade\s+(?:their|his|her)\s+first\s+contribution\b",
        r"^(?:thanks?|thank\s+you)\b",
        r"^(?:please\s+)?(?:see|refer\s+to|read|check(?:\s+out)?)\b.*\b(?:changelog|release\s+notes)\b",
        r"^(?:contributors?|co-authored-by)\b",
        r"^@[\w-]+\b",
        # version bumps: "Bump x from 1.2 to 1.3", "chore(deps): update ...", "Release v1.2.3"
        r"^(?:chore|build)(?:\([^)]*\))?:",
        r"^bump(?:s|ed)?\b",
        r"^(?:update|upgrade)[sd]?\b.*\b(?:to|from)\s+v?\d+(?:\.\d+)+",
        r"^(?:release|version)\s+v?\d+(?:\.\d+)+\S*$",
        r"^v?\d+(?:\.\d+)+\S*$",
    )
)
_SECURITY_LEAD_RE = re.compile(r"^this is a security (?:fix )?release[.!:]?\s*", re.I)
# Trailing PR references: "(#21000)", "(#1, #2)".
# No nested repeats in these patterns: release notes are untrusted text.
_PR_REFS_RE = re.compile(r" ?\(#\d{1,9}(?:, ?#\d{1,9})*\)")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(])")


@dataclass(frozen=True)
class RepoSpec:
    repo: str  # owner/name
    name: str
    major_minor_only: bool = False

    @property
    def feed_url(self) -> str:
        return f"https://{ALLOWED_HOST}/{self.repo}/releases.atom"


@dataclass(frozen=True)
class Release:
    repo: str
    tag: str
    url: str
    published: datetime
    notes_html: str = ""

    @property
    def version(self) -> tuple[int, int, int | None] | None:
        return parse_version(self.tag)

    @property
    def prerelease(self) -> bool:
        return is_prerelease(self.tag)

    @cached_property
    def security(self) -> bool:
        return bool(_SECURITY_RE.search(_full_text(self.notes_html)))


@dataclass
class RepoResult:
    spec: RepoSpec
    releases: list[Release] = field(default_factory=list)
    ok: bool = True


@dataclass
class ReleasesRun:
    repos: int = 0
    failed: int = 0
    shown: int = 0
    security: int = 0

    def metadata(self) -> dict[str, int]:
        return {
            "repos": self.repos,
            "failed": self.failed,
            "shown": self.shown,
            "security": self.security,
        }


class ReleaseFetchError(Exception):
    """A repo's feed could not be used (host, size, redirects, status or XML)."""


# --- tags and notes ----------------------------------------------------------


def parse_version(tag: str) -> tuple[int, int, int | None] | None:
    """``(major, minor, patch)`` from tags such as ``v1.2.3``, ``1.2`` or ``name-v1.2.3``."""
    m = _VERSION_RE.search(tag or "")
    if not m:
        return None
    patch = int(m.group(3)) if m.group(3) is not None else None
    return int(m.group(1)), int(m.group(2)), patch


def is_prerelease(tag: str) -> bool:
    """True for rc, beta, alpha, dev, pre and nightly tags.

    Only the version and what follows it are checked, so a ``name-`` prefix such as
    ``devtools-v1.2.3`` does not count.
    """
    tag = tag or ""
    m = _VERSION_RE.search(tag)
    return bool(_PRERELEASE_RE.search(tag[m.start() :] if m else tag))


def is_patch(tag: str) -> bool:
    version = parse_version(tag)
    return version is not None and bool(version[2])


def _full_text(notes_html: str) -> str:
    """All of the notes as text (headings included), for the security check."""
    cleaned = _SCRIPT_RE.sub(" ", notes_html or "")
    return html_to_text(cleaned)


def _plain(line: str) -> str:
    line = _CONTROL_RE.sub("", line).replace("`", "").replace("**", "")
    line = _BULLET_RE.sub("", line.strip())
    return " ".join(line.split())[:2000]


def _candidate(line: str) -> str:
    """*line* as a highlight, or "" when it is not a useful one."""
    # The security mark already says it: start at what the release fixes.
    text = _SECURITY_LEAD_RE.sub("", _plain(line))
    if not text or text.endswith(":"):
        return ""
    if any(p.search(text) for p in _SKIP_LINE_RES):
        return ""
    text = _ATTRIBUTION_RE.sub("", text)
    text = " ".join(_URL_RE.sub("", text).split()).strip(" -–—:;,(")
    text = _PR_REFS_RE.sub("", text)
    text = re.sub(r"\(\s*\)|\[\s*\]", "", text).strip()
    if len(re.findall(r"[A-Za-z]{2,}", text)) < 2:  # bare links, ids, "v1.2"
        return ""
    sentence = _SENTENCE_END_RE.split(text, maxsplit=1)[0]
    words = sentence.split()
    if len(words) > HIGHLIGHT_WORDS:
        return " ".join(words[:HIGHLIGHT_WORDS]).rstrip(",;:") + "…"
    return sentence


def highlight(notes_html: str, *, security: bool = False) -> str:
    """The first useful bullet or sentence of *notes_html* as plain text ("" if none).

    Headings, "What's Changed", contributor lines, bare links and version bumps are
    skipped. With *security*, the first useful line that names the security match wins.
    """
    body = _DROP_BLOCK_RE.sub("\n", notes_html or "")
    candidates = [c for c in (_candidate(line) for line in html_to_text(body).splitlines()) if c]
    if security:
        for line in html_to_text(body).splitlines():
            if _SECURITY_RE.search(line) and (c := _candidate(line)):
                return c
    return candidates[0] if candidates else ""


# --- config ------------------------------------------------------------------


def load_repos(path: Path) -> list[RepoSpec]:
    """The ``[[repo]]`` entries of *path*; a missing or unreadable file gives [] (logged).

    An entry with an invalid ``repo`` is skipped with a warning; a repeat is ignored.
    """
    if not path.exists():
        logger.info("No stack releases file at %s; the For the stack block is off", path)
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        logger.exception("Stack releases file %s is unusable; no releases this run", path)
        return []
    specs: list[RepoSpec] = []
    seen: set[str] = set()
    entries = data.get("repo", [])
    for entry in entries if isinstance(entries, list) else []:
        repo = entry.get("repo") if isinstance(entry, dict) else None
        if not isinstance(repo, str) or not _REPO_RE.match(repo.strip()) or ".." in repo:
            logger.warning("Skipping stack release entry with invalid repo: %r", entry)
            continue
        repo = repo.strip()
        if repo.lower() in seen:
            continue
        seen.add(repo.lower())
        name = entry.get("name")
        specs.append(
            RepoSpec(
                repo=repo,
                name=name.strip() if isinstance(name, str) and name.strip() else repo,
                major_minor_only=entry.get("major_minor_only") is True,
            )
        )
    return specs


# --- fetch -------------------------------------------------------------------


def _allowed(url: str) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and (parts.hostname or "").lower() == ALLOWED_HOST
        and parts.port in (None, 443)
        and not parts.username
        and not parts.password
    )


async def _get_capped(client: httpx.AsyncClient, url: str) -> bytes:
    """The body of *url*, following redirects only within https://github.com, at most 2 MB."""
    for _ in range(MAX_REDIRECTS + 1):
        if not _allowed(url):
            raise ReleaseFetchError(f"refusing non-github.com URL {url!r}")
        async with client.stream(
            "GET", url, follow_redirects=False, timeout=FETCH_TIMEOUT
        ) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers.get("location", ""))
                continue
            response.raise_for_status()
            length = response.headers.get("content-length", "")
            if length.isdigit() and int(length) > MAX_BYTES:
                raise ReleaseFetchError(f"feed is {length} bytes, over {MAX_BYTES}")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ReleaseFetchError(f"feed is over {MAX_BYTES} bytes")
            return bytes(body)
    raise ReleaseFetchError(f"more than {MAX_REDIRECTS} redirects")


def _entry_time(entry: Any) -> datetime | None:
    stamp = entry.get("published_parsed") or entry.get("updated_parsed")
    if not stamp:
        return None
    return datetime.fromtimestamp(calendar.timegm(stamp), tz=timezone.utc)


def _entry_tag(entry: Any) -> tuple[str, str]:
    """(tag, release URL) from the entry's link, else its title and no URL."""
    link = str(entry.get("link") or "")
    m = _TAG_PATH_RE.match(urlsplit(link).path) if _allowed(link) else None
    if m:
        return unquote(m.group(1)), link
    return " ".join(str(entry.get("title") or "").split()), ""


def parse_releases(spec: RepoSpec, body: bytes) -> list[Release]:
    """Releases in a releases.atom *body*; raises :class:`ReleaseFetchError` on bad XML."""
    parsed = feedparser.parse(body)
    if parsed.bozo and not isinstance(parsed.bozo_exception, feedparser.CharacterEncodingOverride):
        raise ReleaseFetchError(f"malformed feed: {parsed.bozo_exception}")
    releases: list[Release] = []
    seen: set[str] = set()
    for entry in parsed.entries:
        tag, url = _entry_tag(entry)
        published = _entry_time(entry)
        if not tag or published is None or tag in seen:
            continue
        seen.add(tag)
        content = entry.get("content")
        notes = content[0].get("value", "") if content else entry.get("summary", "")
        releases.append(Release(spec.repo, tag[:100], url, published, str(notes or "")))
    return releases


async def fetch_repo(client: httpx.AsyncClient, spec: RepoSpec) -> RepoResult:
    """One repo's releases; never raises (a failure gives ``ok=False``, logged)."""
    try:
        body = await asyncio.wait_for(_get_capped(client, spec.feed_url), FETCH_TIMEOUT)
        return RepoResult(spec, parse_releases(spec, body))
    except Exception as exc:  # one repo must never affect the others
        logger.warning("Stack releases: %s failed: %s", spec.repo, exc or type(exc).__name__)
        return RepoResult(spec, ok=False)


async def fetch_releases(
    specs: list[RepoSpec], client: httpx.AsyncClient | None = None
) -> list[RepoResult]:
    """All repos concurrently, in *specs* order. Never raises."""
    if not specs:
        return []
    if client is None:
        async with make_client(follow_redirects=False, timeout=FETCH_TIMEOUT) as own:
            return await fetch_releases(specs, own)
    results = await asyncio.gather(*(fetch_repo(client, s) for s in specs), return_exceptions=True)
    return [
        r if isinstance(r, RepoResult) else RepoResult(s, ok=False) for s, r in zip(specs, results)
    ]


# --- selection and state -------------------------------------------------------


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_state(db) -> dict[str, dict[str, Any]]:
    """``{repo: row}`` from the ``stack_releases`` table."""
    rows = db.conn.execute(
        "SELECT repo, first_seen, last_shown, shown_on, prev_shown FROM stack_releases"
    ).fetchall()
    return {row["repo"]: dict(row) for row in rows}


def _baseline(row: dict[str, Any] | None, today: str) -> tuple[bool, datetime | None]:
    """(first run, last shown release time) for a repo's state *row* on *today*.

    A same-day re-run uses the state from before today, so it shows the same list.
    """
    if row is None or row.get("first_seen") == today:
        return True, None
    key = "prev_shown" if row.get("shown_on") == today else "last_shown"
    return False, _parse_ts(row.get(key))


def age_label(published: datetime, now: datetime) -> str:
    seconds = max(0.0, (now - published).total_seconds())
    if seconds < 3600:
        return "<1h"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def _keep(release: Release, spec: RepoSpec) -> bool:
    if release.security:
        return True  # never skipped
    if release.prerelease:
        return False
    return not (spec.major_minor_only and is_patch(release.tag))


def select(
    results: list[RepoResult],
    state: dict[str, dict[str, Any]],
    now: datetime,
    limit: int,
) -> list[dict[str, Any]]:
    """The lines to show: one per repo with new releases, security first, then newest.

    Security lines are never cut; the rest fill up to *limit* lines. Pure: no I/O.
    """
    today = now.date().isoformat()
    lines: list[dict[str, Any]] = []
    for result in results:
        if not result.ok:
            continue
        spec = result.spec
        first, baseline = _baseline(state.get(spec.repo), today)
        floor = now - (FIRST_RUN_AGE if first else NEW_MAX_AGE)
        new = sorted(
            (
                r
                for r in result.releases
                if r.published >= floor
                and (baseline is None or r.published > baseline)
                and _keep(r, spec)
            ),
            key=lambda r: r.published,
            reverse=True,
        )
        if not new:
            continue
        newest = new[0]
        security = [r for r in new if r.security]
        lines.append(
            {
                "repo": spec.repo,
                "name": spec.name,
                "version": newest.tag,
                "url": newest.url,
                "more": len(new) - 1,
                "security": bool(security),
                "highlight": highlight((security or new)[0].notes_html, security=bool(security)),
                "age": age_label(newest.published, now),
                "published": newest.published.isoformat(),
            }
        )
    lines.sort(key=lambda line: line["published"], reverse=True)
    lines.sort(key=lambda line: not line["security"])  # stable: security first, then newest
    room = max(0, limit - sum(1 for line in lines if line["security"]))
    kept = []
    for line in lines:
        if line["security"]:
            kept.append(line)
        elif room > 0:
            kept.append(line)
            room -= 1
    return kept


def build(
    db, results: list[RepoResult], now: datetime, limit: int, run: ReleasesRun
) -> list[dict[str, Any]]:
    """The lines to show this run (state is read, not written)."""
    if limit <= 0 or not results:
        return []
    lines = select(results, load_state(db), now, limit)
    run.shown = len(lines)
    run.security = sum(1 for line in lines if line["security"])
    return lines


def save_state(db, results: list[RepoResult], lines: list[dict[str, Any]], now: datetime) -> None:
    """Record what was shown. Call only after the page is built.

    Every repo that fetched gets a row (so its later runs use the 3-day window, not the
    first-run 24 hours); a repo with a line moves its last shown release forward. The
    previous value is kept for same-day re-runs. Failed repos are left untouched.
    """
    today = now.date().isoformat()
    shown = {line["repo"]: line["published"] for line in lines}
    state = load_state(db)
    conn = db.conn
    for result in results:
        if not result.ok:
            continue
        repo = result.spec.repo
        row = state.get(repo)
        newest = shown.get(repo)
        if row is None:
            conn.execute(
                "INSERT INTO stack_releases (repo, first_seen, last_shown, shown_on, prev_shown) "
                "VALUES (?, ?, ?, ?, NULL)",
                (repo, today, newest, today if newest else None),
            )
        elif newest:
            prev = row["prev_shown"] if row["shown_on"] == today else row["last_shown"]
            last = _parse_ts(row["last_shown"])
            if row["shown_on"] == today and last and last > _parse_ts(newest):
                newest = row["last_shown"]
            conn.execute(
                "UPDATE stack_releases SET last_shown = ?, shown_on = ?, prev_shown = ? "
                "WHERE repo = ?",
                (newest, today, prev, repo),
            )
    conn.commit()
