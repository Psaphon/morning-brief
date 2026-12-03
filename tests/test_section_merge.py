"""section-merge: one page section per reader section; no article in two sections."""

from __future__ import annotations

import logging
import re

from src.processors.lanes import load_sections, route_articles
from src.publishers.html import build_cited_sections, render_dashboard
from src.summarizers.writer import _group_by_section

POLITICS = "US Politics"
OVERLAY = "US Politics (factual, non-opinion)"
CRYPTO = "Crypto / Web3 / ReFi"
DEV = "Software Dev / DevOps / AI / ML"


def _article(art_id: int, category: str, **extra) -> dict:
    return {
        "id": art_id,
        "title": f"Story {art_id}",
        "url": f"https://news.example.test/{art_id}",
        "source": "Example Gazette",
        "category": category,
        "summary": f"Summary of story {art_id}.",
        **extra,
    }


def test_overlay_category_merges_into_one_section():
    articles = [_article(1, POLITICS), _article(2, OVERLAY)]
    routed = route_articles(articles, {}, load_sections())
    grouped = _group_by_section(routed)
    assert list(grouped) == [POLITICS]
    assert [a["id"] for a in grouped[POLITICS]] == [1, 2]


def test_extracted_section_beats_category_default():
    routed = route_articles([_article(1, OVERLAY)], {1: "crypto"}, load_sections())
    assert routed[0]["category"] == CRYPTO


def test_unknown_extracted_id_falls_back_to_category_default():
    routed = route_articles([_article(1, OVERLAY)], {1: "no-such-section"}, load_sections())
    assert routed[0]["category"] == POLITICS


def test_unmatched_category_is_kept():
    routed = route_articles([_article(1, "Local Gardening")], {}, load_sections())
    assert routed[0]["category"] == "Local Gardening"


def test_drop_still_removes_article():
    assert route_articles([_article(1, OVERLAY)], {1: "drop"}, load_sections()) == []


def test_same_id_in_two_sections_is_kept_once(caplog):
    articles = [_article(1, DEV), _article(1, CRYPTO), _article(2, CRYPTO)]
    with caplog.at_level(logging.INFO, logger="src.summarizers.writer"):
        grouped = _group_by_section(articles)
    assert [a["id"] for a in grouped[DEV]] == [1]
    assert [a["id"] for a in grouped[CRYPTO]] == [2]
    assert sum("Dropping article 1" in r.message for r in caplog.records) == 1


def test_duplicate_of_group_keeps_first_in_order(caplog):
    articles = [
        _article(5, CRYPTO),
        _article(3, DEV, duplicate_of=5),
        _article(4, DEV, duplicate_of=3),
        _article(6, DEV),
    ]
    with caplog.at_level(logging.INFO, logger="src.summarizers.writer"):
        grouped = _group_by_section(articles)
    assert [a["id"] for a in grouped[CRYPTO]] == [5]
    assert [a["id"] for a in grouped[DEV]] == [6]
    assert sum("Dropping article" in r.message for r in caplog.records) == 2


def test_header_counts_rendered_sections():
    articles = [_article(1, POLITICS), _article(2, OVERLAY), _article(3, CRYPTO)]
    routed = route_articles(articles, {}, load_sections())
    segments = [
        {"topic": topic, "cited_text": f"Text.[[{ids}]]", "writer": "claude"}
        for topic, ids in ((POLITICS, "1,2"), (CRYPTO, "3"))
    ]
    html = render_dashboard(
        articles=routed, market_data=[], health_checks=[], briefing="x", briefing_segments=segments
    )
    by_id = {str(a["id"]): a for a in routed}
    rendered = len(build_cited_sections(segments, by_id))
    assert rendered == 2
    assert re.search(rf"3 articles across {rendered} sections", html)


def test_header_without_briefing_counts_page_sections():
    routed = route_articles([_article(1, POLITICS), _article(2, OVERLAY)], {}, load_sections())
    html = render_dashboard(articles=routed, market_data=[], health_checks=[])
    assert "2 articles across 1 sections" in html
