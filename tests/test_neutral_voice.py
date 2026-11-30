"""neutral-voice: tone flag and neutral claim at extraction, loaded-term check on output."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.summarizers.claude_writer import WriterConfig, build_request
from src.summarizers.local import EXTRACTION_PROMPT
from src.summarizers.schema import EXTRACTION_SCHEMA, ExtractionError, parse_extraction
from src.validators.tone import (
    DEFAULT_TERMS_PATH,
    LoadedTerms,
    check_chunk_tone,
    load_loaded_terms,
    validate_tone,
)

LOADED = "Gov. Reed doubled down on a scathing attack on the budget."
CLAIMS = [
    {
        "text": "Reed doubled down on a scathing attack on the budget",
        "kind": "reported",
        "speaker": "Tom Reed",
        "subject": "Tom Reed",
        "tone": "evaluative",
        "neutral": "Reed announced a veto of the budget",
    }
]


def _reply(claims: list[dict]) -> str:
    return json.dumps(
        {
            "what_happened": "Reed vetoed the budget.",
            "details": [],
            "entities": [],
            "numbers": [],
            "event_date": None,
            "status": "happened",
            "is_roundup": False,
            "claims": claims,
        }
    )


# --- extraction: tone and neutral claim -------------------------------------


def test_prompt_and_schema_ask_for_tone_and_neutral():
    assert "evaluative" in EXTRACTION_PROMPT and "neutral" in EXTRACTION_PROMPT
    claim_props = EXTRACTION_SCHEMA["properties"]["claims"]["items"]["properties"]
    assert claim_props["tone"]["enum"] == ["neutral", "evaluative"]
    assert "neutral" in claim_props


def test_evaluative_claim_keeps_neutral_rewrite():
    claim = parse_extraction(_reply(CLAIMS), 40)["claims"][0]
    assert claim["tone"] == "evaluative"
    assert claim["neutral"] == "Reed announced a veto of the budget"


def test_evaluative_claim_without_neutral_is_invalid():
    bad = [{**CLAIMS[0], "neutral": ""}]
    with pytest.raises(ExtractionError):
        parse_extraction(_reply(bad), 40)


def test_older_claim_without_tone_still_parses():
    old = [{"text": "Rates rose.", "kind": "stated", "speaker": "", "subject": ""}]
    claim = parse_extraction(_reply(old), 40)["claims"][0]
    assert "tone" not in claim


def test_writer_sees_neutral_wording_not_loaded_words():
    article = {
        "id": 1,
        "title": "Budget",
        "source": "S",
        "summary": "Reed vetoed.",
        "claims": CLAIMS,
    }
    body = build_request(WriterConfig(), "US Politics", [article])["messages"][0]["content"]
    assert "Reed announced a veto of the budget" in body
    assert "scathing" not in body


# --- validator --------------------------------------------------------------


def test_config_lists_default_sections_and_terms():
    terms = load_loaded_terms(DEFAULT_TERMS_PATH)
    assert terms.applies_to("us-politics") and terms.applies_to("world-news")
    assert terms.applies_to("world") and terms.applies_to("US Politics")
    assert not terms.applies_to("crypto")
    assert "scathing" in terms.terms and Path(DEFAULT_TERMS_PATH).exists()


def test_loaded_term_outside_quote_is_dropped():
    result = validate_tone(LOADED, "us-politics", CLAIMS)
    assert result.text == ""
    assert result.dropped[0].reason == "loaded_term"


def test_same_term_in_attributed_quote_is_kept():
    text = 'Tom Reed said the budget was "a scathing indictment of the plan."'
    result = validate_tone(text, "us-politics", CLAIMS)
    assert result.text == text and not result.dropped


def test_quote_without_speaker_is_dropped():
    text = 'The budget was "a scathing indictment of the plan."'
    assert validate_tone(text, "world-news", []).dropped


def test_term_outside_quote_dropped_even_when_quote_is_attributed():
    text = 'Reed said "a scathing review" and called the vote shocking.'
    assert validate_tone(text, "us-politics", CLAIMS).dropped


def test_neutral_sentence_and_other_sections_pass():
    neutral = "Reed announced a veto of the budget."
    assert validate_tone(neutral, "us-politics", CLAIMS).text == neutral
    assert validate_tone(LOADED, "crypto", CLAIMS).text == LOADED


def test_only_failing_sentence_is_dropped():
    text = "Reed vetoed the budget. The move was shocking. The vote is Friday."
    result = validate_tone(text, "us-politics", [])
    assert result.text == "Reed vetoed the budget. The vote is Friday."


def test_subject_does_not_matter():
    for name in ("Reed", "Alvarez"):
        assert check_chunk_tone(f"{name} slammed the plan.", "us-politics") == "loaded_term"


def test_custom_terms_and_section_alias():
    terms = LoadedTerms(["foo bar"], ["world"])
    assert validate_tone("It was Foo Bar.", "world-news", terms=terms).dropped
    assert not validate_tone("It was foobar.", "world-news", terms=terms).dropped


def test_missing_config_disables_check(tmp_path):
    terms = load_loaded_terms(tmp_path / "nope.toml")
    assert not validate_tone(LOADED, "us-politics", terms=terms).dropped
