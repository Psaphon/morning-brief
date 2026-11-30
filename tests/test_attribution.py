"""Attribution and roles: extraction schema, misattribution check, role check, writer prompt."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from src.config import load_config
from src.publishers.html import render_dashboard
from src.summarizers.claude_writer import SYSTEM_PROMPT, build_request
from src.summarizers.local import EXTRACTION_PROMPT, _build_briefing_prompt
from src.summarizers.schema import ExtractionError, parse_extraction
from src.validators.attribution import check_chunk_attribution, validate_attribution

FIXTURES = Path(__file__).parent / "fixtures" / "v2"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def fx() -> dict:
    return _load("attribution.json")


# --- extraction schema -------------------------------------------------------------------


def test_extraction_accepts_people_and_claims(fx):
    raw = _load("attribution_bad_extraction.json")
    raw["claims"][0]["speaker"] = "Maria Alvarez"
    parsed = parse_extraction(json.dumps(raw), 40)
    assert parsed["people"][0] == {"name": "Maria Alvarez", "role": "Senate minority leader"}
    assert parsed["claims"][0]["speaker"] == "Maria Alvarez"
    assert parsed["claims"][0]["subject"] == "Tom Reed"


def test_extraction_without_attribution_fields_still_parses():
    raw = _load("attribution_bad_extraction.json")
    del raw["people"], raw["claims"]
    parsed = parse_extraction(json.dumps(raw), 40)
    assert parsed["people"] == [] and parsed["claims"] == []


def test_quoted_claim_without_speaker_is_rejected():
    raw = (FIXTURES / "attribution_bad_extraction.json").read_text(encoding="utf-8")
    with pytest.raises(ExtractionError, match="quoted claim needs a speaker"):
        parse_extraction(raw, 40)


def test_reported_claim_without_speaker_is_rejected():
    raw = _load("attribution_bad_extraction.json")
    raw["claims"][0]["kind"] = "reported"
    with pytest.raises(ExtractionError, match="reported claim needs a speaker"):
        parse_extraction(json.dumps(raw), 40)


def test_stated_claim_needs_no_speaker():
    raw = _load("attribution_bad_extraction.json")
    raw["claims"][0]["kind"] = "stated"
    assert parse_extraction(json.dumps(raw), 40)["claims"][0]["speaker"] == ""


def test_person_without_name_is_rejected():
    raw = _load("attribution_bad_extraction.json")
    raw["people"] = [{"name": " ", "role": "mayor"}]
    with pytest.raises(ExtractionError):
        parse_extraction(json.dumps(raw), 40)


def test_extraction_prompt_asks_for_roles_and_speakers():
    prompt = EXTRACTION_PROMPT.format(title="t", source="s", category="c", published="p", text="x")
    assert "role" in prompt and "speaker" in prompt and "subject" in prompt


# --- misattribution ----------------------------------------------------------------------


def test_statement_given_to_a_about_a_is_dropped_and_correct_sentence_kept(fx):
    text = f"{fx['misattributed']} {fx['correct']}"
    result = validate_attribution(text, fx["people"], fx["claims"])
    assert [d.sentence for d in result.dropped] == [fx["misattributed"]]
    assert result.dropped[0].reason == "misattribution"
    assert result.kept == [fx["correct"]]
    assert result.text == fx["correct"]


def test_statement_given_to_the_wrong_person_is_dropped(fx):
    assert check_chunk_attribution(fx["wrong_speaker"], fx["people"], fx["claims"]) == (
        "misattribution"
    )


def test_according_to_the_speaker_is_kept(fx):
    sentence = (
        "Reed's term as governor left the state's rainy-day fund empty, according to Alvarez."
    )
    assert check_chunk_attribution(sentence, fx["people"], fx["claims"]) is None


def test_sentence_that_leaves_out_the_speaker_is_dropped(fx):
    sentence = "Reed's term as governor left the state's rainy-day fund empty."
    assert check_chunk_attribution(sentence, fx["people"], fx["claims"]) == "misattribution"


def test_unrelated_sentence_is_not_checked(fx):
    sentence = "The Senate meets again on Tuesday."
    assert check_chunk_attribution(sentence, fx["people"], fx["claims"]) is None


# --- roles -------------------------------------------------------------------------------


def test_sentence_naming_a_person_with_no_role_is_dropped(fx):
    people = fx["roleless"]["people"]
    sentence = "Alvarez said Reed's term as governor left the state's rainy-day fund empty."
    result = validate_attribution(sentence, people, [])
    assert [d.reason for d in result.dropped] == ["no_role"]


def test_same_sentence_is_kept_once_role_is_added_to_people(fx):
    people = copy.deepcopy(fx["roleless"]["people"])
    for person, role in zip(people, ("Senate minority leader", "former governor"), strict=True):
        person["role"] = role
    sentence = fx["roleless"]["sentence"]
    assert validate_attribution(sentence, fx["roleless"]["people"], []).dropped
    assert not validate_attribution(sentence, people, []).dropped


@pytest.mark.parametrize(
    "sentence",
    [
        "Maria Alvarez, the Senate minority leader, spoke on Monday.",
        "Sen. Maria Alvarez spoke on Monday.",
        "Senate Minority Leader Maria Alvarez spoke on Monday.",
    ],
)
def test_role_in_the_sentence_satisfies_the_check(sentence):
    people = [{"name": "Maria Alvarez", "role": ""}]
    assert check_chunk_attribution(sentence, people, []) is None


def test_roles_in_sentence_keep_the_whole_fixture_sentence(fx):
    people = fx["roleless"]["people"]
    assert check_chunk_attribution(fx["roleless"]["with_role_in_sentence"], people, []) is None


def test_person_not_mentioned_needs_no_role():
    people = [{"name": "Maria Alvarez", "role": ""}]
    assert check_chunk_attribution("The vote is on Tuesday.", people, []) is None


# --- writer prompts and rendered page ----------------------------------------------------


def test_writer_prompts_require_roles_and_speakers():
    for prompt in (SYSTEM_PROMPT, _build_briefing_prompt({"World": [(1, "Fact.")]})):
        lowered = prompt.lower()
        assert "first mention" in lowered and "role" in lowered
        assert "speaker" in lowered


def test_writer_request_carries_people_and_claims(fx):
    config = load_config().writer
    article = {
        "id": 1,
        "title": "Budget row",
        "source": "Wire",
        "summary": "Alvarez criticized Reed.",
        "people": fx["people"],
        "claims": fx["claims"],
    }
    content = build_request(config, "State", [article])["messages"][0]["content"]
    assert "Maria Alvarez: Senate minority leader" in content
    assert "Maria Alvarez (reported)" in content


def test_rendered_fixture_page_shows_roles_on_first_mention(fx):
    text = fx["page"]["text"]
    assert validate_attribution(text, fx["people"], fx["claims"]).text == text
    html = render_dashboard(
        articles=[],
        market_data=[],
        health_checks=[],
        briefing=text,
        briefing_segments=[
            {
                "topic": fx["page"]["topic"],
                "text": text,
                "cited_text": text.replace("empty.", "empty.[[1]]"),
                "source_article_ids": [1],
                "writer": "claude",
            }
        ],
    )
    assert "Maria Alvarez, the Senate minority leader" in html
