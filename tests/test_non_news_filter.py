"""non-news-filter: promos are dropped; opinion and essays stay out of news sections."""

from __future__ import annotations

import json
from pathlib import Path

from src.db import Database
from src.processors.lanes import FeedLanes, ReaderLaneDB, load_sections, route_articles
from src.summarizers.local import EXTRACTION_PROMPT
from src.summarizers.schema import parse_extraction

BASE = {
    "what_happened": "Harbor Museum offers members 20% off.",
    "details": [],
    "entities": [],
    "numbers": [],
    "event_date": None,
    "status": "happened",
    "is_roundup": False,
}


def _reply(**extra) -> str:
    """A stub Ollama extraction reply (fictional names)."""
    return json.dumps({**BASE, **extra})


def _article(art_id: int, category: str) -> dict:
    return {
        "id": art_id,
        "title": f"Item {art_id}",
        "url": f"https://example.com/{art_id}",
        "source": "Fictional Wire",
        "category": category,
        "summary": "Summary.",
    }


def test_parse_extraction_reads_kind():
    assert parse_extraction(_reply(kind="promo"), 40)["kind"] == "promo"
    assert parse_extraction(_reply(kind="essay", section="us-politics"), 40)["kind"] == "essay"


def test_invalid_or_missing_kind_counts_as_news():
    assert parse_extraction(_reply(kind="advert"), 40)["kind"] == "news"
    assert parse_extraction(_reply(kind=3), 40)["kind"] == "news"
    assert parse_extraction(_reply(), 40)["kind"] == "news"


def test_promo_is_dropped():
    routed = route_articles(
        [_article(1, "Art / Ceramics / Visual")], {1: "art"}, _sections(), {1: "promo"}
    )
    assert routed == []


def test_essay_is_dropped_from_us_politics():
    routed = route_articles(
        [_article(1, "US Politics")], {1: "us-politics"}, _sections(), {1: "essay"}
    )
    assert routed == []


def test_opinion_is_dropped_from_news_sections():
    sections = _sections()
    for sid in ("us-politics", "florida-politics", "world-news"):
        assert sid not in sections.allow_opinion
        assert route_articles([_article(1, "x")], {1: sid}, sections, {1: "opinion"}) == []


def test_news_is_kept():
    routed = route_articles(
        [_article(1, "US Politics")], {1: "us-politics"}, _sections(), {1: "news"}
    )
    assert [a["id"] for a in routed] == [1]


def test_invalid_kind_in_routing_counts_as_news():
    articles = [_article(1, "US Politics"), _article(2, "US Politics")]
    routed = route_articles(articles, {1: "us-politics"}, _sections(), {1: "bogus", 2: None})
    assert [a["id"] for a in routed] == [1, 2]


def test_allow_opinion_keeps_essay(tmp_path: Path):
    path = tmp_path / "sections.toml"
    path.write_text(
        '[[sections]]\nid = "us-politics"\nname = "US Politics"\nallow_opinion = true\n'
        '[[sections]]\nid = "drop"\nname = "Drop"\n'
    )
    routed = route_articles(
        [_article(1, "US Politics")], {1: "us-politics"}, load_sections(path), {1: "essay"}
    )
    assert [a["id"] for a in routed] == [1]


def test_reading_section_keeps_essays():
    routed = route_articles([_article(1, "Reading")], {1: "reading"}, _sections(), {1: "essay"})
    assert [a["id"] for a in routed] == [1]


def test_stored_kind_drives_reader_routing(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.connect()
    for n in (1, 2, 3):
        db.insert_article(f"https://e.com/{n}", f"h{n}", f"t{n}", "Fictional Wire", "US Politics")
    ids = [r["id"] for r in db.conn.execute("SELECT id FROM articles ORDER BY id")]
    db.save_extraction(ids[0], parse_extraction(_reply(kind="essay"), 40), "m")
    db.save_extraction(ids[1], parse_extraction(_reply(kind="news"), 40), "m")
    # ids[2]: no extraction at all (an old row) counts as news
    assert db.get_extraction_kinds(ids) == {ids[0]: "essay", ids[1]: "news"}
    view = ReaderLaneDB(db, FeedLanes(), _sections())
    kept = [a["id"] for a in view.route([_article(i, "US Politics") for i in ids])]
    assert kept == ids[1:]
    db.close()


def test_prompt_routes_ai_labs_to_software_dev_and_defines_kind():
    assert "AI labs, AI models and AI policy go to software-dev" in EXTRACTION_PROMPT
    assert "crypto means blockchain, tokens and exchanges" in EXTRACTION_PROMPT
    assert '- kind: "news"' in EXTRACTION_PROMPT


def _sections():
    return load_sections()
