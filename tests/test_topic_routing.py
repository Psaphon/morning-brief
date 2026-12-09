"""topic-routing: an article's section comes from its content, not its feed."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from src.db import Database
from src.processors.lanes import (
    DEFAULT_SECTIONS_PATH,
    FeedLanes,
    ReaderLaneDB,
    load_sections,
    route_articles,
)
from src.publishers.html import CATEGORY_ORDER, render_dashboard
from src.summarizers.schema import SECTION_IDS, parse_extraction

ROOT = Path(__file__).resolve().parents[1]
CRYPTO = "Crypto / Web3 / ReFi"

BASE = {
    "what_happened": "A firm signed data-center power leases.",
    "details": [],
    "entities": [],
    "numbers": [],
    "event_date": None,
    "status": "happened",
    "is_roundup": False,
}


def _extraction(**extra) -> str:
    return json.dumps({**BASE, **extra})


def _article(art_id: int, title: str, category: str = CRYPTO, source: str = "CoinFeed") -> dict:
    return {
        "id": art_id,
        "title": title,
        "url": f"https://example.com/{art_id}",
        "source": source,
        "category": category,
        "summary": f"Summary of {title}.",
    }


def _sections():
    return load_sections()


def test_sections_file_matches_schema_and_page_order():
    sections = _sections()
    assert tuple(sections.names) == SECTION_IDS
    assert {"science-space", "sports", "reading", "drop"} <= set(sections.names)
    assert sections.display_order() == CATEGORY_ORDER
    raw = tomllib.loads(DEFAULT_SECTIONS_PATH.read_text())
    assert [s["id"] for s in raw["sections"]] == list(SECTION_IDS)


def test_extraction_returns_section_from_closed_list():
    assert parse_extraction(_extraction(section="sports"), 40)["section"] == "sports"
    assert parse_extraction(_extraction(section="drop"), 40)["section"] == "drop"


def test_malformed_section_becomes_none_without_failing_extraction():
    for bad in ("technology", "", 7, None, ["sports"], {"a": 1}):
        assert parse_extraction(_extraction(section=bad), 40)["section"] is None
    assert parse_extraction(_extraction(), 40)["section"] is None


def test_content_wins_over_feed_lane():
    power = _article(1, "Data-center power leases")
    coin = _article(2, "Bitcoin ETF flows")
    routed = route_articles([power, coin], {1: "software-dev", 2: "crypto"}, _sections())
    by_id = {a["id"]: a["category"] for a in routed}
    assert by_id[1] == "Software Dev / DevOps / AI / ML"
    assert by_id[1] != CRYPTO
    assert by_id[2] == CRYPTO
    assert power["category"] == CRYPTO  # input not mutated


def test_missing_or_invalid_section_falls_back_to_feed_default():
    articles = [_article(1, "a"), _article(2, "b"), _article(3, "c")]
    routed = route_articles(articles, {1: None, 2: "not-a-section"}, _sections())
    assert [a["category"] for a in routed] == [CRYPTO] * 3


def test_malformed_extraction_in_db_falls_back(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.connect()
    for n in (1, 2):
        db.insert_article(f"https://e.com/{n}", f"h{n}", f"t{n}", "CoinFeed", CRYPTO)
    ids = [r["id"] for r in db.conn.execute("SELECT id FROM articles ORDER BY id")]
    good = parse_extraction(_extraction(section="sports"), 40)
    bad = parse_extraction(_extraction(section="bogus"), 40)
    db.save_extraction(ids[0], good, "m")
    db.save_extraction(ids[1], bad, "m")
    assert db.get_extraction_sections(ids) == {ids[0]: "sports", ids[1]: None}
    db.conn.execute("UPDATE extractions SET json = 'not json' WHERE article_id = ?", (ids[1],))
    assert db.get_extraction_sections(ids)[ids[1]] is None
    db.close()


def test_drop_leaves_item_out_of_every_section():
    crime = _article(1, "Local burglary arrest", category="Florida Politics")
    keep = _article(2, "Senate vote", category="US Politics")
    routed = route_articles([crime, keep], {1: "drop"}, _sections())
    assert [a["id"] for a in routed] == [2]


def test_reader_db_routes_and_drops():
    class FakeDB:
        def get_todays_articles(self, *a, **k):
            return [_article(1, "x"), _article(2, "y"), _article(3, "z")]

        def get_extraction_sections(self, ids):
            return {1: "sports", 2: "drop", 3: None}

        def get_extraction_kinds(self, ids):
            return {}

    reader = ReaderLaneDB(FakeDB(), FeedLanes(), _sections())
    got = reader.get_todays_articles()
    assert [(a["id"], a["category"]) for a in got] == [(1, "Sports"), (3, CRYPTO)]


def test_sports_and_science_render_as_own_sections(tmp_path: Path):
    articles = [
        _article(1, "Cup final result"),
        _article(2, "Telescope finds exoplanet"),
        _article(3, "Bitcoin ETF flows"),
    ]
    routed = route_articles(articles, {1: "sports", 2: "science-space", 3: "crypto"}, _sections())
    html = render_dashboard(routed, [], [], template_dir=ROOT / "templates")
    # Without a written brief, each section is a group of the Headlines block.
    assert "<h3>Sports</h3>" in html
    # Headings show the section titles (section-polish); routing still uses the names.
    assert "<h3>Science and Space</h3>" in html
    assert html.index("<h3>Crypto") < html.index("<h3>Science and Space</h3>")
    assert html.index("<h3>Science and Space</h3>") < html.index("<h3>Sports</h3>")
