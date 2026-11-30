"""reading-section: pool, date-seeded weighted sampling, per-source cap, no popularity."""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlsplit

from src.config import OllamaConfig
from src.db import Database
from src.processors import reading
from src.processors.interest import Interests
from src.processors.lanes import FeedLanes, ReaderLaneDB, load_feed_lanes
from src.processors.reading import (
    build_pool,
    build_reading,
    in_reading_lane,
    reading_weight,
    select_reading,
    source_domain,
    trim_why,
)
from src.publishers.html import render_dashboard

ROOT = Path(__file__).resolve().parents[1]
INTERESTS = Interests(keywords={"sqlite": 3, "python": 1, "rust": 2})


def _art(i: int, source: str = "Blog A", text: str = "sqlite and python", **extra) -> dict:
    return {
        "id": i,
        "title": f"Post {i}",
        "url": f"https://{source.replace(' ', '').lower()}.example.com/{i}",
        "source": source,
        "category": "Reading",
        "full_text": text,
        "summary": f"Notes about post {i}.",
        **extra,
    }


def _pool(n: int = 30) -> list[dict]:
    return [_art(i, f"Blog {i % 6}") for i in range(n)]


def test_pool_is_reading_lane_plus_routed_and_filters_interest():
    lane = [_art(1, "HN"), _art(2, "HN", text="gardening only")]
    reader = [_art(3, "News", category="Reading"), _art(4, "News", category="US Politics")]
    pool = build_pool(reader, lane, INTERESTS)
    assert {a["id"] for a in pool} == {1, 3}  # 2 fails interest, 4 is not routed to reading


def test_feed_minimum_gates_pool():
    interests = Interests(keywords={"sqlite": 3}, feed_minimums={"HN": 5})
    assert build_pool([], [_art(1, "HN")], interests) == []
    assert len(build_pool([], [_art(1, "Other")], interests)) == 1


def test_no_interests_configured_admits_everything_with_equal_weight():
    assert len(build_pool([], [_art(1, text="anything")], Interests())) == 1
    assert reading_weight(_art(1), Interests()) == 1.0


def test_same_date_same_picks_different_date_different_picks():
    pool = _pool()
    a = select_reading(pool, INTERESTS, "2026-11-30")
    assert a == select_reading(list(reversed(pool)), INTERESTS, "2026-11-30")
    assert len(a) == 6
    others = {
        tuple(x["id"] for x in select_reading(pool, INTERESTS, f"2026-12-{d:02d}"))
        for d in range(1, 8)
    }
    assert tuple(x["id"] for x in a) not in others or len(others) > 1


def test_at_most_two_per_source():
    pool = [_art(i, "Only Blog") for i in range(10)] + [_art(20 + i, "Other") for i in range(3)]
    picked = select_reading(pool, INTERESTS, "2026-11-30", count=6)
    counts: dict[str, int] = {}
    for a in picked:
        counts[a["source"]] = counts.get(a["source"], 0) + 1
    assert max(counts.values()) <= 2
    assert len(picked) == 4


def test_higher_interest_is_picked_more_often():
    heavy = _art(1, "A", text="sqlite rust python")  # weight 6
    light = _art(2, "B", text="python")  # weight 1
    wins = sum(
        select_reading([heavy, light], INTERESTS, f"d{n}", count=1)[0]["id"] == 1
        for n in range(200)
    )
    assert wins > 130


class _Spy(dict):
    """A dict that records every key read."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.reads: set[str] = set()

    def get(self, key, default=None):
        self.reads.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.reads.add(key)
        return super().__getitem__(key)


def test_scoring_never_reads_popularity_fields():
    popularity = {"points": 900, "hn_points": 900, "rank": 1, "comments": 400, "num_comments": 400}
    spy = _Spy({**_art(1), **popularity})
    reading_weight(spy, INTERESTS)
    build_pool([], [spy], INTERESTS)
    select_reading([spy], INTERESTS, "2026-11-30")
    assert spy.reads
    assert spy.reads <= {"title", "full_text", "source", "id", "url", "duplicate_of"}
    assert not spy.reads & (set(popularity) | {"score"})


def test_popularity_does_not_change_picks():
    plain = _pool()
    boosted = [{**a, "points": 1000 - a["id"], "rank": a["id"], "comments": a["id"]} for a in plain]
    ids = lambda xs: [x["id"] for x in xs]  # noqa: E731
    assert ids(select_reading(plain, INTERESTS, "x")) == ids(
        select_reading(boosted, INTERESTS, "x")
    )


def test_trim_why_limits_words_and_sentences():
    long = "Word " * 40 + "end. Second sentence here."
    out = trim_why(f'"{long}"')
    assert len(out.split()) <= 25
    assert "Second" not in out
    assert trim_why("Short and sweet.") == "Short and sweet."


def test_source_domain():
    assert source_domain("https://www.example.com/a/b") == "example.com"
    assert source_domain(None) == ""


def test_build_reading_item_format_and_model_failure(monkeypatch):
    async def fake_why(config, article, interests):
        return "Because it covers sqlite internals." if article["id"] % 2 else None

    monkeypatch.setattr(reading, "generate_why", fake_why)
    items = asyncio.run(build_reading(_pool(), INTERESTS, "2026-11-30", OllamaConfig(), count=4))
    assert len(items) == 4
    for item in items:
        assert set(item) == {"title", "domain", "why", "url"}
        # Exact host comparison: a suffix check on a URL reads as incomplete URL
        # sanitization to CodeQL (high), even in a test.
        parts = urlsplit(item["url"])
        assert parts.scheme == "https"
        assert parts.hostname == item["domain"]
        assert item["domain"].split(".", 1)[1] == "example.com"


def test_committed_lanes_mark_hn_and_newsletter_reading():
    lanes = load_feed_lanes()
    assert in_reading_lane({"source": "Hacker News (100+ pts)"}, lanes)
    assert in_reading_lane({"source": "Import AI"}, lanes)
    assert not in_reading_lane({"source": "BBC World"}, lanes)


def test_reading_items_excluded_from_news_sections():
    lanes = FeedLanes(feeds={"HN": frozenset({"reading", "signals"})})

    class FakeDB:
        def get_todays_articles(self):
            return [
                _art(1, "HN"),
                _art(2, "News", category="Reading"),
                _art(3, "News", category="Sports"),
            ]

        def get_extraction_sections(self, ids):
            return {}

    got = ReaderLaneDB(FakeDB(), lanes).get_todays_articles()
    assert [a["id"] for a in got] == [3]
    kept = ReaderLaneDB(FakeDB(), lanes).route(FakeDB().get_todays_articles(), include_reading=True)
    assert [a["id"] for a in kept] == [1, 2, 3]


def test_dashboard_renders_reading_list_without_citations():
    items = [
        {
            "title": "A <b>post</b>",
            "domain": "ex.com",
            "why": "Covers sqlite.",
            "url": "https://ex.com/a",
        },
        {"title": "Bad link", "domain": "x", "why": None, "url": "javascript:alert(1)"},
    ]
    html = render_dashboard([], [], [], reading=items, template_dir=ROOT / "templates")
    assert "<h2>Reading</h2>" in html
    assert 'href="https://ex.com/a"' in html
    assert "Covers sqlite." in html
    assert "A &lt;b&gt;post" in html
    assert "alert(1)" not in html
    assert "<h2>Reading</h2>" not in render_dashboard([], [], [], template_dir=ROOT / "templates")


def test_db_extraction_details_feed_pool(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.connect()
    assert db.get_extraction_details([]) == {}
    db.close()
