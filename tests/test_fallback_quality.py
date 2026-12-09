"""fallback-quality-gate: cutoff, dangling and repeat rules, filler patterns, banner, alert."""

from __future__ import annotations

import json
import re

import pytest

from src.config import WriterConfig
from src.summarizers.claude_writer import WriterRun, check_section
from src.summarizers.writer import _fallback_alert
from src.validators.grounding import ValidatorRun
from src.validators.rules import REASONS, check_chunk_filler, validate_filler
from tests.test_cited_page import _articles, _render, _segments


def _reasons(text: str, **kw) -> list[tuple[str, str]]:
    result = validate_filler(text, **kw)
    return [(d.sentence, d.reason) for d in result.dropped]


def test_new_reasons_are_registered():
    assert {"cutoff", "dangling", "repeat"} <= set(REASONS)


# --- cutoff -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "cut",
    [
        "Odo Varn praised the ruling, noting that he himself had [[1,2]]",
        "The Declaration of Independence cited [[5,6]]",
        "Fennel Labs stated that Lumen can exhibit [[6]]",
    ],
)
def test_cutoff_sentence_is_dropped_mid_paragraph(cut):
    text = f"The council met on Tuesday. {cut} The vote passed by a wide margin."
    result = validate_filler(text)
    assert [d.reason for d in result.dropped] == ["cutoff"]
    assert "The council met on Tuesday." in result.text
    assert "The vote passed by a wide margin." in result.text
    assert "cited" not in result.text and "himself" not in result.text


def test_complete_sentences_before_markers_are_kept():
    text = (
        'The council met on Tuesday. [[1]] Ilsa Dorn said, "We will vote." [[2]] '
        "Done (really!) [[3]]"
    )
    assert validate_filler(text).dropped == []


def test_claude_chunk_with_proper_punctuation_before_marker_is_kept():
    assert check_chunk_filler("The council met on Tuesday.") is None
    assert check_chunk_filler("The council met on Tuesday") == "cutoff"
    article = {"id": 1, "title": "Council", "summary": "The council met on Tuesday.", "url": "u"}
    run = WriterRun()
    draft = check_section(
        "The council met on Tuesday. [[1]]", [article], WriterConfig(), ValidatorRun(), run
    )
    assert draft is not None
    assert "[[1]]" in draft.cited_text
    assert run.dropped.get("cutoff", 0) == 0


# --- dangling ---------------------------------------------------------------------


def test_demonstrative_opener_is_dropped_at_section_start():
    text = "This format has drawn attention. The council met on Tuesday."
    assert _reasons(text) == [("This format has drawn attention.", "dangling")]


def test_demonstrative_opener_is_dropped_after_a_dropped_sentence():
    text = (
        "Other coverage looked at the council.\n\n"
        "These events drew a crowd of residents. The mayor spoke."
    )
    assert _reasons(text) == [
        ("Other coverage looked at the council.", "meta"),
        ("These events drew a crowd of residents.", "dangling"),
    ]


def test_demonstrative_opener_is_kept_after_a_kept_sentence():
    text = "The council met on Tuesday.\n\nThis format has drawn attention."
    assert validate_filler(text).dropped == []


def test_claude_chunk_dangling_depends_on_section_position():
    chunk = "This format has drawn attention."
    assert check_chunk_filler(chunk) == "dangling"
    assert check_chunk_filler(chunk, opens_section=False) is None


# --- repeat -----------------------------------------------------------------------


def test_same_procurement_story_three_times_keeps_one():
    text = (
        "Halvern County awarded a contract for school buses to Brindle Transit.\n\n"
        "Brindle Transit won the Halvern County contract for school buses.\n\n"
        "The school buses contract in Halvern County went to Brindle Transit."
    )
    result = validate_filler(text)
    assert [d.reason for d in result.dropped] == ["repeat", "repeat"]
    assert len(result.kept) == 1


def test_repeat_sees_earlier_chunks_and_ignores_distinct_sentences():
    first = "Halvern County awarded a contract for school buses to Brindle Transit."
    assert check_chunk_filler(first, earlier=[first]) == "repeat"
    assert check_chunk_filler("The port reopened after the storm.", earlier=[first]) is None


# --- filler patterns --------------------------------------------------------------


@pytest.mark.parametrize(
    "sentence",
    [
        "These promotions and awards highlight ongoing engagement within the creative industries.",
        "These upcoming events indicate a sustained focus on regional arts funding.",
        "Developers will be watching how Fennel Labs responds.",
    ],
)
def test_summary_sentences_are_dropped_as_meta(sentence):
    assert _reasons(f"The council met on Tuesday. {sentence}") == [(sentence, "meta")]


@pytest.mark.parametrize(
    "sentence",
    [
        "The council approved a budget of $4 million for the harbor.",
        "Developers released version 2 of the Lumen toolkit on Monday.",
        "Officials said the awards ceremony will be held in March.",
        "Residents watched as the bridge reopened.",
    ],
)
def test_ordinary_news_sentences_are_kept(sentence):
    assert validate_filler(sentence).dropped == []


# --- banner -----------------------------------------------------------------------


def test_banner_text_is_in_the_page_and_only_local_sections_are_flagged():
    html = _render(articles=_articles(), segments=_segments())
    cited = json.loads(re.search(r'id="cited-data">(.*?)</script>', html, re.DOTALL).group(1))
    assert [c["writer"] for c in cited] == ["claude", "local fallback"]
    assert html.count("Local draft: not checked by the section writer") == 1
    assert '<p class="note">Local draft: not checked by the section writer</p>' in html


# --- alert ------------------------------------------------------------------------


def _run(fallback: int) -> WriterRun:
    run = WriterRun(sections=7, fallback=fallback)
    run.dropped.update({"name": 4, "cutoff": 2, "banned": 0})
    return run


def test_alert_fires_at_three_fallbacks_with_top_reasons():
    run = _run(3)
    _fallback_alert(run)
    assert run.alerts == [
        "3 of 7 sections fell back to the local writer (top drop reasons: name 4, cutoff 2)"
    ]


def test_alert_does_not_fire_at_two_fallbacks():
    run = _run(2)
    _fallback_alert(run)
    assert run.alerts == []


def test_short_follow_up_sentence_is_not_a_repeat():
    from src.validators.rules import _content_words, check_repeat

    earlier = [_content_words("Senators held a closed caucus vote to choose their next leader.")]
    assert check_repeat("The vote was 38 to 12.", earlier)
