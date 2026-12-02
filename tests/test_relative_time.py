"""relative-time-gate: relative event dates in writer input, stale-tense check, missing dates.

The brief date is passed down (never read from the clock inside the code under test), so
every test fixes it: the brief is read on 2026-12-02.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from src.config import WriterConfig
from src.db import Database
from src.processors.freshness import lacks_event_date, relative_when
from src.summarizers.claude_writer import WriterRun, build_request, check_section
from src.summarizers.local import _briefing_summaries, _build_briefing_prompt, with_details
from src.validators.grounding import ValidatorRun
from src.validators.rules import (
    REASONS,
    check_chunk_filler,
    load_stale_tense_words,
    validate_filler,
)
from tests.stub_ollama import StubOllama
from tests.test_reader_coverage import _isolated  # noqa: F401  (autouse env isolation)
from tests.test_signals_golden import load_fixture_articles, run_pipeline_on

BRIEF = "2026-12-02"  # the frozen "today"
SENTENCE = "Senators will meet today to choose a leader."


def _article(art_id: int, event_date: str | None, **extra) -> dict:
    return {
        "id": art_id,
        "title": "Senate caucus picks a leader",
        "source": "Example Wire",
        "category": "US Politics",
        "summary": "The Quillfeather caucus chose Odo Varn as its leader.",
        "details": [],
        "event_date": event_date,
        "brief_date": BRIEF,
        **extra,
    }


def _writer_config() -> WriterConfig:
    return WriterConfig(
        mode="claude", model="claude-test", min_words=10, max_words=100, max_drop_share=0.5
    )


def _user_text(articles: list[dict]) -> str:
    return build_request(_writer_config(), "US Politics", articles)["messages"][0]["content"]


# --- writer input ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ("2026-12-01", "yesterday (2026-12-01)"),
        ("2026-12-02", "today (2026-12-02)"),
        ("2026-12-03", "tomorrow (2026-12-03)"),
        ("2026-11-03", "2026-11-03 (29 days ago)"),
        ("2026-12-09", "2026-12-09 (in 7 days)"),
    ],
)
def test_relative_when(event, expected):
    assert relative_when(event, BRIEF) == expected
    assert relative_when(date.fromisoformat(event), date.fromisoformat(BRIEF)) == expected


@pytest.mark.parametrize("event", [None, "", "soon", 20261201])
def test_relative_when_without_a_usable_date(event):
    assert relative_when(event, BRIEF) is None
    assert relative_when("2026-12-01", None) is None


def test_claude_request_says_yesterday_for_a_1201_event():
    text = _user_text([_article(1, "2026-12-01")])
    assert "When: yesterday (2026-12-01)" in text
    assert f"Brief date: {BRIEF}" in text


def test_claude_request_states_older_and_future_events():
    text = _user_text([_article(1, "2026-11-03"), _article(2, "2026-12-03")])
    assert "When: 2026-11-03 (29 days ago)" in text
    assert "When: tomorrow (2026-12-03)" in text


def test_claude_request_has_no_when_line_without_event_date():
    assert "When:" not in _user_text([_article(1, None)])


def test_system_prompts_carry_the_tense_rule():
    rule = "Write tense from the brief date: past events in past tense"
    system = build_request(_writer_config(), "US Politics", [_article(1, None)])["system"]
    assert rule in system
    assert rule in _build_briefing_prompt({"US Politics": [(1, "x")]})


def test_local_prompt_states_event_date_relative_to_brief_date():
    pairs = _briefing_summaries([_article(1, "2026-12-01")])["US Politics"]
    assert pairs[0][1].startswith("(When: yesterday (2026-12-01)) ")
    prompt = _build_briefing_prompt({"US Politics": pairs})
    assert "[1] (When: yesterday (2026-12-01))" in prompt


def test_with_details_carries_event_and_brief_date(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.connect()
    now = datetime.now(timezone.utc).isoformat()
    db.conn.execute(
        "INSERT INTO articles (id, url, url_hash, title, source, category, fetched_at, summary)"
        " VALUES (1, 'https://x.test/1', 'h1', 'T', 'S', 'C', ?, 'what happened')",
        (now,),
    )
    db.conn.commit()
    extraction = {"what_happened": "what happened", "is_roundup": False, "event_date": "2026-12-01"}
    db.save_extraction(1, extraction, "m")
    (article,) = with_details(db, db.get_todays_articles(), BRIEF)
    assert (article["event_date"], article["brief_date"]) == ("2026-12-01", BRIEF)
    db.close()


# --- tense check -------------------------------------------------------------------


def test_stale_tense_is_a_registered_reason():
    assert "stale_tense" in REASONS


def test_word_list_lives_in_the_config_file():
    words = load_stale_tense_words()
    assert {"today", "tonight", "tomorrow", "this morning", "is scheduled to"} <= set(words)
    assert {"will meet", "will vote", "will testify", "ahead of"} <= set(words)


def _filler(text: str, event_date: str | None, **kw):
    return validate_filler(text, event_dates=[event_date], brief_date=BRIEF, **kw)


def test_stale_sentence_for_a_past_event_is_dropped():
    result = _filler(SENTENCE, "2026-12-01")
    assert [(d.sentence, d.reason) for d in result.dropped] == [(SENTENCE, "stale_tense")]
    assert result.text == ""


def test_same_sentence_for_a_future_event_is_kept():
    result = _filler(SENTENCE, "2026-12-03")
    assert result.dropped == []
    assert result.text == SENTENCE


def test_same_sentence_for_an_event_on_the_brief_date_is_kept():
    assert _filler(SENTENCE, "2026-12-02").text == SENTENCE


def test_missing_event_date_is_not_judged():
    assert _filler(SENTENCE, None).text == SENTENCE


def test_every_cited_article_must_be_past_to_drop():
    mixed = validate_filler(SENTENCE, event_dates=["2026-12-01", "2026-12-03"], brief_date=BRIEF)
    assert mixed.text == SENTENCE
    one_undated = validate_filler(SENTENCE, event_dates=["2026-12-01", None], brief_date=BRIEF)
    assert one_undated.text == SENTENCE


def test_no_dates_or_no_brief_date_leaves_the_text_alone():
    assert validate_filler(SENTENCE).text == SENTENCE
    assert validate_filler(SENTENCE, event_dates=["2026-12-01"]).text == SENTENCE


@pytest.mark.parametrize(
    "sentence",
    [
        "Tonight the panel is scheduled to hear the case.",
        "Officials said this morning that talks continue.",
        "Members will vote on the plan.",
        "The witness will testify next week.",
        "Markets rose ahead of the report.",
        "The caucus chose a leader Tomorrow's agenda is open.",
    ],
)
def test_each_listed_phrase_is_caught_on_a_past_event(sentence):
    assert _filler(sentence, "2026-11-24").dropped[0].reason == "stale_tense"


def test_past_tense_sentence_for_a_past_event_is_kept():
    text = "Senators met on Tuesday to choose a leader."
    assert _filler(text, "2026-12-01").text == text


def test_words_match_whole_words_only():
    text = "The todayshow host interviewed Odo Varn."
    assert _filler(text, "2026-12-01").text == text


def test_only_the_stale_sentence_is_dropped():
    kept = "The Quillfeather caucus chose Odo Varn as its leader on Tuesday."
    result = _filler(f"{kept} {SENTENCE}", "2026-12-01")
    assert result.text == kept
    assert [d.reason for d in result.dropped] == ["stale_tense"]


# --- Claude path -------------------------------------------------------------------


def test_chunk_filler_returns_stale_tense():
    assert check_chunk_filler(SENTENCE, event_dates=["2026-12-01"], brief_date=BRIEF) == (
        "stale_tense"
    )
    assert check_chunk_filler(SENTENCE, event_dates=["2026-12-03"], brief_date=BRIEF) is None


def _check(text: str, articles: list[dict], mode: str = "enforce"):
    run = WriterRun()
    validator = ValidatorRun(mode=mode)
    draft = check_section(text, articles, _writer_config(), validator, run, "US Politics")
    return draft, run


def test_claude_chunk_for_a_past_event_is_dropped_and_counted():
    articles = [_article(1, "2026-12-01"), _article(2, "2026-12-03", title="Other vote")]
    reply = (
        "The Quillfeather caucus chose Odo Varn as its leader. [[1]] "
        f"{SENTENCE.replace('Senators', 'Quillfeather members')} [[1]] "
        f"{SENTENCE.replace('Senators', 'Quillfeather members')} [[2]]"
    )
    draft, run = _check(reply, articles)
    assert draft is not None
    assert draft.source_article_ids == [1, 2]
    assert run.dropped["stale_tense"] == 1
    assert draft.text.count("will meet today") == 1


# --- local path --------------------------------------------------------------------


def _briefing(event_date: str) -> tuple[str, str, list[dict]]:
    articles = [_article(1, event_date)]
    segments = [{"topic": "Leadership", "text": SENTENCE, "source_article_ids": [1]}]
    rendered, segment_json = SENTENCE, json.dumps(segments)
    return rendered, segment_json, articles


def test_local_briefing_drops_the_stale_sentence():
    from src.summarizers.local import validate_briefing

    rendered, segment_json, articles = _briefing("2026-12-01")
    out, out_json = validate_briefing(rendered, segment_json, articles, ValidatorRun())
    assert (out, out_json) == ("", None)


def test_local_briefing_keeps_it_for_a_future_event():
    from src.summarizers.local import validate_briefing

    rendered, segment_json, articles = _briefing("2026-12-03")
    out, out_json = validate_briefing(rendered, segment_json, articles, ValidatorRun())
    assert out == SENTENCE
    assert json.loads(out_json)[0]["text"] == SENTENCE


def test_local_warn_mode_logs_and_keeps(caplog):
    from src.summarizers.local import validate_briefing

    rendered, segment_json, articles = _briefing("2026-12-01")
    with caplog.at_level(logging.INFO):
        out, _ = validate_briefing(rendered, segment_json, articles, ValidatorRun(mode="warn"))
    assert out == SENTENCE
    assert "stale_tense" in caplog.text


# --- missing event dates -----------------------------------------------------------


def test_lacks_event_date():
    assert lacks_event_date({"event_date": None})
    assert lacks_event_date({})
    assert lacks_event_date({"event_date": "not a date"})
    assert not lacks_event_date({"event_date": "2026-12-01"})


def test_missing_event_date_count_is_in_run_metadata_and_logged(tmp_path, monkeypatch, caplog):
    # The stub model returns event_date null, so every saved fact lacks one.
    monkeypatch.setattr("tests.test_signals_golden.StubOllama", lambda: StubOllama())
    with caplog.at_level(logging.INFO):
        run_pipeline_on(load_fixture_articles(), tmp_path / "run")
    data = tmp_path / "run" / "data"
    status = json.loads((data / "last_run.json").read_text(encoding="utf-8"))
    count = status["missing_event_date"]
    assert count > 0
    assert "validator" in status  # next to the validator counts
    lines = [r.getMessage() for r in caplog.records if "no parseable event_date" in r.getMessage()]
    assert len(lines) == 1
    assert f"Saved {count} facts" in lines[0]
    assert "article ids" in lines[0]


def test_1103_vote_reported_on_1201_is_dropped_by_the_freshness_gate():
    from src.processors.freshness import is_fresh

    article = {"title": "Quillfeather caucus vote recap", "published_at": "2026-12-01"}
    stale = {"event_date": "2026-11-03"}
    assert not is_fresh(stale, article, freshness_days=4, today=date(2026, 12, 2))
    # A missing date is still kept (product decision): that is why it is counted.
    assert is_fresh({"event_date": None}, article, freshness_days=4, today=date(2026, 12, 2))


def test_grounding_sees_the_when_line_the_writer_was_shown():
    from src.summarizers.claude_writer import grounding_text
    from src.validators.grounding import check_chunk

    article = {
        "id": 1,
        "title": "Council approves budget",
        "source": "Example Wire",
        "summary": "The council approved the budget.",
        "details": [],
        "event_date": "2026-11-03",
        "brief_date": "2026-12-02",
    }
    sentence = "The council approved the budget on November 3, 29 days ago."
    assert check_chunk(sentence, [grounding_text(article)]) is None
