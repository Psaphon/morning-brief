"""Story storage and lifecycle.

Tables are created by ``src/db.py`` (``SCHEMA``), so an existing database gains them on
its next connect. ``story_items`` copies each article's title, url and source, so a
story still lists and renders after the 2-day article retention has deleted the rows.

Every date is a UTC ``YYYY-MM-DD`` string and every function that depends on the day
takes *today* as a parameter: there is no hidden clock.

Lifecycle (:func:`update_lifecycle`):

* an ``active`` story with no item for ``dormant_days`` goes ``dormant``;
* a ``dormant`` story that stays dormant for ``close_days`` goes ``closed``;
* a pinned story never goes dormant or closes by age;
* a new item reactivates a dormant story (:func:`add_item`); a closed story stays closed.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

logger = logging.getLogger(__name__)

STATUSES = ("active", "dormant", "closed")
SLUG_MAX_CHARS = 60


@dataclass
class Story:
    id: int
    slug: str
    title: str
    section: str
    keys: list[str]
    background: str
    started: str
    last_update: str
    status: str
    pinned: bool
    status_since: str
    items: int = 0
    items_today: list[int] = field(default_factory=list)

    def day(self, today: str) -> int:
        """Day N of the story: its start date is Day 1."""
        return (date.fromisoformat(today) - date.fromisoformat(self.started)).days + 1


@dataclass
class StoryPlan:
    """Today's matched stories, handed from matching to the writer.

    ``stories`` holds each active story with items today (``items_today`` lists the ids
    of today's briefing articles filed under it); ``by_article`` maps those ids back.
    """

    today: str
    stories: dict[int, Story] = field(default_factory=dict)
    by_article: dict[int, int] = field(default_factory=dict)


@dataclass
class StoryRun:
    """One run's story counts, reported in ``last_run.json`` under ``stories``."""

    active: int = 0
    new: int = 0
    written: int = 0
    fallback: int = 0

    def metadata(self) -> dict[str, int]:
        return {
            "active": self.active,
            "new": self.new,
            "written": self.written,
            "fallback": self.fallback,
        }


def _conn(db: Any) -> sqlite3.Connection:
    return db.conn


def _row_to_story(row: sqlite3.Row) -> Story:
    try:
        keys = json.loads(row["keys"])
    except (json.JSONDecodeError, TypeError):
        keys = []
    return Story(
        id=row["id"],
        slug=row["slug"],
        title=row["title"],
        section=row["section"],
        keys=[k for k in keys if isinstance(k, str)] if isinstance(keys, list) else [],
        background=row["background"] or "",
        started=row["started"],
        last_update=row["last_update"],
        status=row["status"],
        pinned=bool(row["pinned"]),
        status_since=row["status_since"],
        items=row["items"] if "items" in row.keys() else 0,
    )


_SELECT = """SELECT s.*, (SELECT COUNT(*) FROM story_items i WHERE i.story = s.id) AS items
             FROM stories s"""


def list_stories(db: Any, statuses: tuple[str, ...] = STATUSES) -> list[Story]:
    """Stories with one of *statuses*, pinned first, then most recently updated."""
    marks = ",".join("?" * len(statuses))
    rows = (
        _conn(db)
        .execute(
            f"{_SELECT} WHERE s.status IN ({marks}) "  # noqa: S608 (placeholders only)
            "ORDER BY s.pinned DESC, s.last_update DESC, s.id",
            statuses,
        )
        .fetchall()
    )
    return [_row_to_story(r) for r in rows]


def get_story(db: Any, slug: str) -> Story | None:
    row = _conn(db).execute(f"{_SELECT} WHERE s.slug = ?", (slug,)).fetchone()  # noqa: S608
    return _row_to_story(row) if row else None


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:SLUG_MAX_CHARS].strip("-")
    return slug or "story"


def _unique_slug(db: Any, base: str) -> str:
    slug, n = base, 2
    while _conn(db).execute("SELECT 1 FROM stories WHERE slug = ?", (slug,)).fetchone():
        slug, n = f"{base}-{n}", n + 1
    return slug


def create_story(
    db: Any, *, title: str, section: str, keys: list[str], today: str, background: str = ""
) -> Story:
    """A new active story started *today*; the slug is derived from *title* and unique."""
    slug = _unique_slug(db, slugify(title))
    _conn(db).execute(
        """INSERT INTO stories
           (slug, title, section, keys, background, started, last_update, status, pinned,
            status_since)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'active', 0, ?)""",
        (slug, title, section, json.dumps(keys), background, today, today, today),
    )
    _conn(db).commit()
    story = get_story(db, slug)
    assert story is not None
    logger.info("Stories: new story %r (%s) in %s", story.title, slug, section)
    return story


def created_on(db: Any, today: str) -> int:
    """Number of stories started on *today* (the new-per-day cap counts these)."""
    row = _conn(db).execute("SELECT COUNT(*) FROM stories WHERE started = ?", (today,)).fetchone()
    return int(row[0])


def add_item(db: Any, story: Story, article: dict[str, Any], today: str) -> bool:
    """Record *article* under *story* for *today*; False if the article is already filed.

    A dormant story is reactivated. A closed story is never changed (False).
    """
    if story.status == "closed":
        return False
    cur = _conn(db).execute(
        """INSERT OR IGNORE INTO story_items (story, article, date, title, url, source)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            story.id,
            article["id"],
            today,
            article.get("title") or "",
            article.get("url") or "",
            article.get("source") or "",
        ),
    )
    if cur.rowcount != 1:
        _conn(db).commit()
        return False
    _conn(db).execute(
        "UPDATE stories SET last_update = MAX(last_update, ?) WHERE id = ?", (today, story.id)
    )
    if story.status == "dormant":
        _conn(db).execute(
            "UPDATE stories SET status = 'active', status_since = ? WHERE id = ?",
            (today, story.id),
        )
        story.status = "active"
        logger.info("Stories: %s reactivated by a new item", story.slug)
    _conn(db).commit()
    story.last_update = max(story.last_update, today)
    return True


def filed_articles(db: Any, article_ids: list[int]) -> dict[int, int]:
    """``{article_id: story_id}`` for the given articles that are already in a story."""
    out: dict[int, int] = {}
    for i in range(0, len(article_ids), 500):
        chunk = article_ids[i : i + 500]
        marks = ",".join("?" * len(chunk))
        rows = (
            _conn(db)
            .execute(
                f"SELECT article, story FROM story_items WHERE article IN ({marks})",  # noqa: S608
                chunk,
            )
            .fetchall()
        )
        out.update({r["article"]: r["story"] for r in rows})
    return out


def items(db: Any, story_id: int, on: str | None = None) -> list[dict[str, Any]]:
    """A story's items (copies, independent of retention), oldest first; *on* filters a date."""
    sql = "SELECT article, date, title, url, source FROM story_items WHERE story = ?"
    args: tuple[Any, ...] = (story_id,)
    if on is not None:
        sql += " AND date = ?"
        args += (on,)
    rows = _conn(db).execute(sql + " ORDER BY date, id", args).fetchall()
    return [dict(r) for r in rows]


def set_title(db: Any, story_id: int, title: str) -> None:
    _conn(db).execute("UPDATE stories SET title = ? WHERE id = ?", (title, story_id))
    _conn(db).commit()


def set_background(db: Any, story_id: int, background: str) -> None:
    _conn(db).execute("UPDATE stories SET background = ? WHERE id = ?", (background, story_id))
    _conn(db).commit()


def close(db: Any, slug: str, today: str) -> bool:
    cur = _conn(db).execute(
        "UPDATE stories SET status = 'closed', status_since = ? WHERE slug = ?", (today, slug)
    )
    _conn(db).commit()
    return cur.rowcount == 1


def pin(db: Any, slug: str, today: str, pinned: bool = True) -> bool:
    """Pin (or unpin) a story. Pinning a dormant story makes it active again."""
    cur = _conn(db).execute("UPDATE stories SET pinned = ? WHERE slug = ?", (int(pinned), slug))
    if cur.rowcount == 1 and pinned:
        _conn(db).execute(
            "UPDATE stories SET status = 'active', status_since = ? "
            "WHERE slug = ? AND status = 'dormant'",
            (today, slug),
        )
    _conn(db).commit()
    return cur.rowcount == 1


def rename(db: Any, slug: str, title: str) -> bool:
    """Change a story's display title; the slug stays, so links and the CLI keep working."""
    title = " ".join(title.split())
    if not title:
        raise ValueError("title must not be empty")
    cur = _conn(db).execute("UPDATE stories SET title = ? WHERE slug = ?", (title, slug))
    _conn(db).commit()
    return cur.rowcount == 1


def update_lifecycle(db: Any, today: str, dormant_days: int, close_days: int) -> dict[str, int]:
    """Apply the age rules for *today*; returns ``{"dormant": n, "closed": n}``.

    Idempotent: a second call on the same day changes nothing.
    """
    day = date.fromisoformat(today)
    quiet_since = (day - timedelta(days=dormant_days)).isoformat()
    dormant_since = (day - timedelta(days=close_days)).isoformat()
    conn = _conn(db)
    dormant = conn.execute(
        """UPDATE stories SET status = 'dormant', status_since = ?
           WHERE status = 'active' AND pinned = 0 AND last_update <= ?""",
        (today, quiet_since),
    ).rowcount
    closed = conn.execute(
        """UPDATE stories SET status = 'closed', status_since = ?
           WHERE status = 'dormant' AND pinned = 0 AND status_since <= ?""",
        (today, dormant_since),
    ).rowcount
    conn.commit()
    if dormant or closed:
        logger.info("Stories: %d went dormant, %d closed", dormant, closed)
    return {"dormant": dormant, "closed": closed}
