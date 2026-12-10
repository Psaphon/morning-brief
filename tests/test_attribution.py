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


# --- regressions from the 2026-12-05 brief (fictional names) -----------------------------


@pytest.mark.parametrize(
    ("sentence", "claim"),
    [
        (
            "Ana Ruiz and Ben Cole said that in Harbor, the new model powers voice mode "
            "across the desktop app and CLI.",
            {
                "text": "In Harbor, the new model powers voice mode across the desktop app "
                "and CLI.",
                "speaker": "Ruiz and Cole",
                "subject": "developers",
                "kind": "stated",
            },
        ),
        (
            "The County Attorney's Office for the Northern District said it remains an "
            "active investigation.",
            {
                "text": "this remains an active investigation",
                "speaker": "County Attorney’s Office for the Northern District",
                "subject": "noncitizen voting",
                "kind": "stated",
            },
        ),
    ],
)
def test_topic_subject_does_not_have_to_be_named(sentence, claim):
    """A subject that is a topic, not a known person, only needs its speaker credited."""
    assert check_chunk_attribution(sentence, [], [claim]) is None


def test_subject_who_is_a_known_person_must_still_be_named(fx):
    claim = {
        "text": "the plan left the rainy-day fund empty",
        "speaker": "Maria Alvarez",
        "subject": "Tom Reed",
        "kind": "reported",
    }
    people = [
        {"name": "Maria Alvarez", "role": "Senate minority leader"},
        {"name": "Tom Reed", "role": "former governor"},
    ]
    sentence = "Alvarez said the plan left the rainy-day fund empty."
    assert check_chunk_attribution(sentence, people, [claim]) == "misattribution"


def test_role_given_on_first_mention_covers_later_sentences():
    people = [{"name": "Dana Holt", "role": ""}]
    text = (
        'President Dana Holt said he saw "nothing criminal" in the hearing. '
        "At a defense forum on Friday, Holt defended the trade deal."
    )
    result = validate_attribution(text, people, [])
    assert result.dropped == []
    assert len(result.kept) == 2


def test_role_from_a_dropped_sentence_does_not_carry_forward(fx):
    """A sentence the reader never sees cannot introduce anyone."""
    people = [*fx["people"], {"name": "Dana Holt", "role": ""}]
    text = f"{fx['misattributed']} Holt, the board chair, agreed. Holt left early."
    result = validate_attribution(text, people, fx["claims"])
    assert [d.reason for d in result.dropped] == ["misattribution"]
    assert result.kept == ["Holt, the board chair, agreed.", "Holt left early."]


def test_role_is_not_carried_into_an_earlier_sentence():
    people = [{"name": "Dana Holt", "role": ""}]
    text = "Holt defended the trade deal. President Dana Holt spoke on Friday."
    result = validate_attribution(text, people, [])
    assert [d.reason for d in result.dropped] == ["no_role"]
    assert result.kept == ["President Dana Holt spoke on Friday."]


def test_role_from_an_earlier_kept_chunk_covers_this_chunk():
    """The writer splits a section into chunks; a role on first mention spans them."""
    people = [{"name": "Dana Holt", "role": ""}]
    earlier = ['President Dana Holt said he saw "nothing criminal" in the hearing.']
    chunk = "At a defense forum on Friday, Holt defended the trade deal."
    assert check_chunk_attribution(chunk, people, [], earlier) is None
    assert check_chunk_attribution(chunk, people, []) == "no_role"


# --- regressions from the 2026-12-08 brief (fictional names) -----------------------------

HOLT = {"name": "Dana Holt", "role": "board chair"}
REED = {"name": "Tom Reed", "role": "former governor"}
HOLT_CLAIM = {
    "text": "we will fight for every one of these bills",
    "speaker": "Dana Holt",
    "subject": "bills",
    "kind": "quoted",
}
QUOTE = 'also said: "We will fight for every one of these bills."'


def test_pronoun_after_the_only_person_named_is_the_speaker():
    text = f"Holt opened the session on Monday. She {QUOTE}"
    assert check_chunk_attribution(text, [HOLT, REED], [HOLT_CLAIM]) is None


@pytest.mark.parametrize(
    "before",
    [
        "",  # nothing to point back to
        "Reed opened the session on Monday. ",  # the wrong person
        "Holt met Reed on Monday. ",  # either of them
        "Holt opened the session. She said she had met Reed. ",  # either of them
        "Holt opened the session. Jane Example disagreed. ",  # someone we do not know
    ],
)
def test_unclear_or_wrong_pronoun_is_still_dropped(before):
    result = validate_attribution(f"{before}She {QUOTE}", [HOLT, REED], [HOLT_CLAIM])
    assert [d.reason for d in result.dropped] == ["misattribution"]


def test_pronoun_after_a_dropped_sentence_is_dropped():
    people = [HOLT, {"name": "Tom Reed", "role": ""}]
    text = f"Holt opened the session. Reed left early. She {QUOTE}"
    result = validate_attribution(text, people, [HOLT_CLAIM])
    assert [d.reason for d in result.dropped] == ["no_role", "misattribution"]


def test_pronoun_points_into_the_previous_chunk_only_when_adjacent():
    earlier = ["Holt opened the session on Monday."]
    args = (f"She {QUOTE}", [HOLT], [HOLT_CLAIM], earlier)
    assert check_chunk_attribution(*args, continues=True) is None
    assert check_chunk_attribution(*args) == "misattribution"


def test_the_companies_stands_for_organizations_not_people():
    claim = {
        "text": "the flaws have always existed",
        "speaker": "Acme and Borealis",
        "subject": "the flaws",
        "kind": "quoted",
    }
    sentence = 'The two companies said the flaws "have always existed."'
    ok = f"Acme and Borealis published a joint statement. {sentence}"
    assert check_chunk_attribution(ok, [], [claim]) is None
    person = {**claim, "speaker": "Dana Holt"}
    wrong = f"Holt published a statement. {sentence}"
    assert check_chunk_attribution(wrong, [HOLT], [person]) == "misattribution"


def test_possessive_employer_and_topic_are_not_the_speaker():
    claim = {
        "text": "Acme made a concession to keep the engineering staff",
        "speaker": "Tim Vale",
        "subject": "Acme",
        "kind": "reported",
    }
    people = [{"name": "Tim Vale", "role": "general counsel"}, {"name": "Acme", "role": "firm"}]
    sentence = (
        "Tim Vale, Acme's general counsel, said it made a concession to keep the engineering staff."
    )
    assert check_chunk_attribution(sentence, people, [claim]) is None


def test_unnamed_source_needs_attribution_but_not_to_a_known_person():
    claim = {
        "text": "the strike killed two civilians",
        "speaker": "defense official",
        "subject": "the strike",
        "kind": "quoted",
    }

    def check(sentence: str) -> str | None:
        return check_chunk_attribution(sentence, [HOLT], [claim])

    assert check("The Example Post reported that the strike killed two civilians.") is None
    assert check("The strike killed two civilians.") == "misattribution"
    assert check("Holt said the strike killed two civilians.") == "misattribution"


def test_contend_and_similar_verbs_attribute_a_claim():
    claim = {
        "text": "the case is not about whether the owner can host small prayer groups at home",
        "speaker": "the defendants",
        "subject": "the owner",
        "kind": "reported",
    }
    for verb in ("contend", "maintain", "wrote", "testified"):
        sentence = (
            f"The defendants {verb} the case is not about whether the owner can host small "
            "prayer groups at home."
        )
        assert check_chunk_attribution(sentence, [], [claim]) is None, verb


def test_two_quoted_speakers_in_a_row_are_each_credited():
    claims = [
        {"text": "This is the right call.", "speaker": "Tom Reed", "subject": "", "kind": "quoted"},
        {"text": "We are out of time.", "speaker": "Ana Vale", "subject": "", "kind": "quoted"},
    ]
    people = [{"name": "Tom Reed", "role": "speaker"}, {"name": "Ana Vale", "role": "leader"}]
    text = 'Tom Reed said: "This is the right call." Ana Vale said: "We are out of time."'
    assert check_chunk_attribution(text, people, claims) is None
