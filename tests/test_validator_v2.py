"""Validator rules v2: meta-sentences, truncation, cross-source arithmetic, page chrome."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from src.cli import cli
from src.processors.extractor import _strip_page_chrome
from src.summarizers.schema import parse_extraction
from src.validators.rules import (
    DEFAULT_PATTERNS_PATH,
    check_arithmetic,
    check_truncation,
    load_filler_patterns,
    validate_filler,
)

FIXTURE = Path(__file__).parent / "fixtures" / "v2" / "filler.json"


# --- meta-sentences ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "sentence",
    [
        "Other coverage looked at the plant's history.",
        "A review noted that the closing follows a decline.",
        "In other news, the county met.",
        "Acme has two matters in view.",
    ],
)
def test_meta_sentences_dropped(sentence):
    result = validate_filler(sentence, [])
    assert [d.reason for d in result.dropped] == ["meta"]


def test_new_pattern_in_toml_takes_effect_without_code_changes(tmp_path):
    sentence = "Readers may also recall the earlier closing."
    assert validate_filler(sentence, []).kept == [sentence]
    copy = tmp_path / "filler-patterns.toml"
    shutil.copy(DEFAULT_PATTERNS_PATH, copy)
    copy.write_text(
        copy.read_text(encoding="utf-8").replace(
            "patterns = [", "patterns = [\n  '^readers may also recall',", 1
        ),
        encoding="utf-8",
    )
    result = validate_filler(sentence, [], patterns=load_filler_patterns(copy))
    assert [d.reason for d in result.dropped] == ["meta"]


def test_bad_pattern_is_skipped(tmp_path, caplog):
    path = tmp_path / "p.toml"
    path.write_text("[meta]\npatterns = ['(unclosed', '^ok']\n", encoding="utf-8")
    assert [p.pattern for p in load_filler_patterns(path)] == ["^ok"]
    assert "Skipping bad filler pattern" in caplog.text


# --- truncation --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["Notices go out until Nov.", "Talks were led by Sen.", "The vote was set for", "He went to"],
)
def test_truncated_paragraph_end_dropped(text):
    assert not check_truncation(text)
    assert [d.reason for d in validate_filler(f"The plant closes. {text}", []).dropped] == [
        "truncated"
    ]


def test_us_and_inc_endings_kept():
    assert check_truncation("Sales rose in the U.S.")
    assert check_truncation("It was bought by Acme Inc.")


def test_abbreviation_mid_paragraph_is_not_truncation():
    text = (
        "Notices go out until Nov. 30 for the wind-down. Acme Inc. Officials declined to comment."
    )
    assert validate_filler(text, []).dropped == []


# --- cross-source arithmetic -------------------------------------------------------------


def test_numbers_in_one_cited_extraction_kept():
    assert check_arithmetic("The plant employs 410 people.", ["It employs 410 people.", "x"])


def test_numbers_from_different_cited_extractions_kept():
    sources = ["Budget approved 8 March.", "Plant closes 12 March."]
    assert check_arithmetic("Approved 8 March, ahead of the closing on 12 March.", sources)


def test_number_in_no_cited_extraction_dropped():
    assert not check_arithmetic("Approved 9 March, ahead of 12 March.", ["8 March", "12 March"])


def test_date_interval_not_in_any_extraction_dropped():
    sources = ["Plant closes 12 March."]
    assert not check_arithmetic("It closes four days before the vote.", sources)
    assert check_arithmetic("It closes four days before the vote.", ["Closes 4 days before."])


def test_compared_with_figure_missing_dropped():
    assert not check_arithmetic("Up compared with 37 last year.", ["Up to 40 this year."])


def test_no_numbers_or_no_citations_pass():
    assert check_arithmetic("Nothing numeric here.", ["a 1"])
    assert check_arithmetic("There are 5 here.", [])


# --- page metadata -----------------------------------------------------------------------

_RAW = {
    "what_happened": "The mayor opened the bridge. The page has 66 images, 0 videos.",
    "details": ["Gallery: 66 images, 0 videos.", "The span is 400 metres long."],
    "entities": ["Mayor", "66 images"],
    "numbers": ["400 metres", "66 images, 0 videos"],
    "event_date": None,
    "status": "happened",
    "is_roundup": False,
}


def test_extraction_drops_page_chrome_facts():
    parsed = parse_extraction(json.dumps(_RAW), 60)
    blob = json.dumps(parsed)
    assert "images" not in blob and "videos" not in blob
    assert parsed["details"] == ["The span is 400 metres long."]
    assert parsed["what_happened"] == "The mayor opened the bridge."


def test_extraction_of_only_chrome_is_rejected():
    from src.summarizers.schema import ExtractionError

    with pytest.raises(ExtractionError):
        parse_extraction(json.dumps({**_RAW, "what_happened": "66 images, 0 videos."}), 60)


def test_extractor_strips_chrome_lines_from_page_text():
    text = "The mayor opened the bridge.\n66 images, 0 videos\nIt is 400 metres long."
    assert _strip_page_chrome(text) == "The mayor opened the bridge.\nIt is 400 metres long."


def test_prompt_mentions_page_chrome():
    from src.summarizers.local import EXTRACTION_PROMPT

    assert re.search(r"page chrome", EXTRACTION_PROMPT)


# --- fixture run -------------------------------------------------------------------------


def test_cli_fixture_drops_exactly_the_flagged_sentences():
    result = CliRunner().invoke(cli, ["validate", str(FIXTURE)])
    assert result.exit_code == 0, result.output
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    flagged = {s["text"] for p in data["paragraphs"] for s in p["sentences"] if s["flag"]}
    controls = {s["text"] for p in data["paragraphs"] for s in p["sentences"] if not s["flag"]}
    assert flagged and controls
    lines = result.output.splitlines()
    for text in flagged:
        assert any(line.startswith("ok: drop(") and line.endswith(text) for line in lines)
    assert result.output.count("ok: keep") == len(controls)
    assert "MISMATCH" not in result.output


def test_cli_exits_nonzero_on_mismatch(tmp_path):
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    data["paragraphs"][0]["sentences"][0]["flag"] = "meta"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(data), encoding="utf-8")
    assert CliRunner().invoke(cli, ["validate", str(bad)]).exit_code == 1
