"""filing-events: item-number events, standalone guidance, and unchanged earnings records.

Synthetic filings only (made-up CIKs and accessions, fictional releases). The model is the
HTTP-level Ollama stub.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from src.config import Config
from src.db import Database
from src.processors.filing_events import event_types, is_guidance_candidate
from src.processors.filing_facts import extract_filings
from src.processors.filings_backfill import backfill_counts, history_lines, write_history
from src.publishers.signals import load_ticker_map
from src.publishers.signals_filings import SCHEMA_PATH, build_events
from tests.stub_ollama import StubOllama
from tests.test_filing_facts import BASIC, add_filing, basic_reply, facts_row, make_config, val
from tests.test_filings_signals import (
    COMPONENT_KEYS,
    GOLDEN_PATH,
    NOW,
    TICKER_MAP_PATH,
    add,
    emit,
    load,
    seed_golden,
)
from tests.test_filings_signals import make_config as emit_config

PREVIOUS_EARNINGS = (
    Path(__file__).parent / "fixtures" / "filings" / "earnings-records.pre-filing-events.json"
)
NULL_COMPONENTS = dict.fromkeys(COMPONENT_KEYS)
GUIDANCE_ROW = {
    "eps_diluted_current": None,
    "guidance_metric": "revenue",
    "guidance_period_label": "fiscal 2027",
    "guidance_low": 4.0e9,
    "guidance_high": 4.2e9,
}


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "t.db")
    d.connect()
    yield d
    d.close()


@pytest.fixture(scope="module")
def ticker_map():
    return load_ticker_map(TICKER_MAP_PATH)


@pytest.fixture
def stub():
    with StubOllama() as s:
        yield s


def events_for(db, ticker_map):
    return build_events(db, ticker_map, emit_config(), NOW)


def assert_valid(document: dict) -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    assert list(Draft202012Validator(schema).iter_errors(document)) == []


# --- item mapping -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "items, events, candidate",
    [
        ("1.01", ["agreement"], False),
        ("2.01", ["acquisition"], False),
        ("5.02", ["exec_change"], False),
        ("7.01", [], True),
        ("8.01", [], True),
        ("2.02", [], False),
        ("7.01,8.01", [], True),
        ("2.02,7.01", [], False),
        ("2.02,8.01", [], False),
        ("2.02,5.02", ["exec_change"], False),
        ("5.02,2.01,1.01", ["agreement", "acquisition", "exec_change"], False),
        ("1.01,1.01,9.01", ["agreement"], False),
        ("1.01,7.01", ["agreement"], True),
        ("2.01,8.01", ["acquisition"], True),
        ("1.01,2.02,2.01,5.02,7.01,8.01", ["agreement", "acquisition", "exec_change"], False),
        ("9.01", [], False),
        ("", [], False),
    ],
)
def test_item_mapping(items, events, candidate):
    assert event_types(items) == events
    assert is_guidance_candidate(items) is candidate


# --- emitting ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "item, event", [("1.01", "agreement"), ("2.01", "acquisition"), ("5.02", "exec_change")]
)
def test_item_event_needs_no_facts_and_has_no_direction(
    db,
    ticker_map,
    tmp_path,
    item,
    event,
):
    add(db, 1, "AAPL", "2026-11-05T20:00:00Z", items=(item,), facts=False)
    document = load(emit(db, ticker_map, tmp_path))
    assert_valid(document)
    (record,) = document["events"]
    assert record["event"] == event and record["origin"] == "edgar"
    assert record["wire_id"] is None and record["period_end"] is None
    assert record["direction"] is None and record["direction_n"] == 0
    assert record["components"] == NULL_COMPONENTS
    assert record["knowable_at"] == "2026-11-05T20:00:00Z"
    assert record["in_model_window"] is False


def test_item_event_ignores_figures_in_a_facts_row(db, ticker_map):
    add(db, 1, "AAPL", "2026-11-05T20:00:00Z", items=("5.02",), direction=0.5, direction_n=1)
    (record,) = events_for(db, ticker_map)
    assert record["direction"] is None and record["direction_n"] == 0


def test_2_02_with_5_02_gives_both_records_in_event_order(db, ticker_map):
    add(db, 1, "AAPL", "2026-11-05T20:00:00Z", items=("2.02", "5.02"))
    assert [e["event"] for e in events_for(db, ticker_map)] == ["earnings", "exec_change"]


def test_item_events_without_earnings_figures_or_facts(db, ticker_map):
    add(db, 1, "AAPL", "2026-11-05T20:00:00Z", items=("2.02", "5.02"), facts=False)
    add(
        db,
        2,
        "MSFT",
        "2026-11-06T20:00:00Z",
        items=("2.02", "1.01"),
        eps_diluted_current=None,
    )
    assert [e["event"] for e in events_for(db, ticker_map)] == ["exec_change", "agreement"]


def test_item_events_respect_the_filing_checks(db, ticker_map):
    add(db, 1, "ZZZ", "2026-11-05T20:00:00Z", items=("1.01",), facts=False)
    add(db, 2, "AAPL", "2026-10-22T11:00:00Z", items=("1.01",), facts=False)  # too old
    add(db, 3, "AAPL", "2026-11-23T11:00:00Z", items=("1.01",), facts=False)  # after now
    add(
        db,
        4,
        "AAPL",
        "2026-11-05T20:00:00Z",
        fetched="2026-11-05T19:00:00Z",
        items=("1.01",),
        facts=False,
    )
    assert events_for(db, ticker_map) == []


# --- extraction to guidance -------------------------------------------------------------

UPDATE = "Example Robotics now expects fiscal 2027 revenue of $4.0 billion to $4.2 billion."
RELEASE = (
    "Example Robotics reported diluted EPS of $2.10, compared with $1.95. "
    "It expects fiscal 2027 revenue of $4.4 billion to $4.6 billion."
)


def guidance_reply(low: str, high: str, **overrides) -> dict:
    reply = {
        "eps_diluted_current": val(None),
        "eps_diluted_prior": val(None),
        "revenue_current": val(None),
        "revenue_prior": val(None),
        "period_label": None,
        "guidance": {
            "metric": "revenue",
            "period_label": "fiscal 2027",
            "low": val(low, "billions"),
            "high": val(high, "billions"),
        },
    }
    reply.update(overrides)
    return reply


@pytest.mark.parametrize("item", ["7.01", "8.01"])
async def test_verified_guidance_is_emitted(db, stub, ticker_map, item):
    stub.set_filing_reply(guidance_reply("$4.0 billion", "$4.2 billion"))
    add_filing(db, UPDATE, ticker="AAPL", items=(item,))
    await extract_filings(make_config(stub), db)

    (record,) = events_for(db, ticker_map)
    assert record["event"] == "guidance" and record["period_end"] is None
    # Nothing earlier to compare with.
    assert record["components"] == NULL_COMPONENTS
    assert record["direction"] is None and record["direction_n"] == 0


async def test_guidance_change_and_direction_against_an_earlier_row(
    db,
    stub,
    ticker_map,
    tmp_path,
):
    add(
        db,
        1,
        "AAPL",
        "2026-08-01T12:00:00Z",
        items=("7.01",),
        **{**GUIDANCE_ROW, "guidance_low": 3.0e9, "guidance_high": 3.2e9},
    )
    stub.set_filing_reply(guidance_reply("$4.0 billion", "$4.2 billion"))
    add_filing(db, UPDATE, ticker="AAPL", items=("7.01",))
    await extract_filings(make_config(stub), db)

    document = load(emit(db, ticker_map, tmp_path))
    assert_valid(document)
    (record,) = document["events"]
    assert record["event"] == "guidance"
    assert record["components"] == {**NULL_COMPONENTS, "guidance_change": 1}
    assert record["direction_n"] == 1
    assert record["direction"] == pytest.approx(0.7615941559557649)


@pytest.mark.parametrize("item", ["7.01", "8.01"])
@pytest.mark.parametrize(
    "reply",
    [
        guidance_reply("$4.0 billion", "$4.2 billion", guidance=None),
        guidance_reply("$4.0 billion", "$9.9 billion"),  # high bound is not in the text
    ],
    ids=["none", "unverified"],
)
async def test_no_verified_guidance_gives_nothing(db, stub, ticker_map, item, reply):
    stub.set_filing_reply(reply)
    acc = add_filing(db, UPDATE, ticker="AAPL", items=(item,))
    await extract_filings(make_config(stub), db)
    assert facts_row(db, acc) is not None
    assert events_for(db, ticker_map) == []


def test_failed_facts_row_gives_no_guidance(db, ticker_map):
    add(db, 1, "AAPL", "2026-11-05T20:00:00Z", items=("7.01",), status="failed", **GUIDANCE_ROW)
    assert events_for(db, ticker_map) == []


@pytest.mark.parametrize("figure", ["eps_diluted_current", "revenue_current"])
def test_guidance_with_current_figures_is_skipped_and_counted(
    db,
    ticker_map,
    caplog,
    figure,
):
    add(db, 1, "AAPL", "2026-11-05T20:00:00Z", items=("8.01",), **{**GUIDANCE_ROW, figure: 2.0})
    with caplog.at_level(logging.INFO):
        assert events_for(db, ticker_map) == []
    assert "Skipped 1 guidance candidate(s)" in caplog.text


async def test_item_only_filings_never_reach_the_model(db, stub):
    for item in ("1.01", "2.01", "5.02"):
        add_filing(db, items=(item, "9.01"))
    await extract_filings(make_config(stub), db)
    await extract_filings(make_config(stub), db, redo=True)
    assert stub.generate_calls == []


def test_extraction_order_is_oldest_first_across_both_paths(db):
    late = add_filing(db, items=("2.02",), accepted="2026-11-06T12:00:00Z")
    early = add_filing(db, items=("8.01",), accepted="2026-11-05T12:00:00Z")
    assert [r["accession"] for r in db.filings_for_extraction()] == [early, late]


async def test_7_01_update_is_the_baseline_for_the_next_release(db, stub, ticker_map):
    def reply(prompt: str) -> dict:
        if "now expects" in prompt:
            return guidance_reply("$4.0 billion", "$4.2 billion")
        return guidance_reply(
            "$4.4 billion",
            "$4.6 billion",
            eps_diluted_current=val("$2.10"),
            eps_diluted_prior=val("$1.95"),
        )

    stub.set_filing_reply(reply)
    add_filing(db, UPDATE, ticker="AAPL", items=("7.01",), accepted="2026-10-28T12:00:00Z")
    release = add_filing(db, RELEASE, ticker="AAPL", accepted="2026-11-05T21:00:00Z")
    await extract_filings(make_config(stub), db)

    assert facts_row(db, release)["guidance_change"] == 1
    events = events_for(db, ticker_map)
    assert [e["event"] for e in events] == ["guidance", "earnings"]
    assert events[1]["components"]["guidance_change"] == 1


async def test_a_2_02_release_with_7_01_stays_on_the_earnings_path(
    db,
    stub,
    ticker_map,
):
    stub.set_filing_reply(basic_reply())
    add_filing(db, BASIC, ticker="AAPL", items=("2.02", "7.01"))
    await extract_filings(make_config(stub), db)
    assert [e["event"] for e in events_for(db, ticker_map)] == ["earnings"]


# --- golden, history, counts, logging ---------------------------------------------------


def test_earnings_records_are_unchanged_field_by_field(db, ticker_map, tmp_path):
    seed_golden(db)
    new = {
        e["accession"]: e
        for e in load(emit(db, ticker_map, tmp_path))["events"]
        if e["event"] == "earnings"
    }
    previous = json.loads(PREVIOUS_EARNINGS.read_text(encoding="utf-8"))
    assert len(previous) == 4
    for old in previous:
        record = new[old["accession"]]
        assert set(record) == set(old)
        for key, value in old.items():
            assert record[key] == value, (old["accession"], key)


def test_golden_file_has_every_event_type():
    document = load(GOLDEN_PATH)
    assert_valid(document)
    assert {e["event"] for e in document["events"]} == {
        "earnings",
        "guidance",
        "agreement",
        "acquisition",
        "exec_change",
    }


def test_history_file_contains_the_new_records(db, ticker_map, tmp_path):
    seed_golden(db)
    add(db, 14, "AAPL", "2025-01-10T12:00:00Z", items=("2.01",), facts=False)  # old
    path = tmp_path / "history.jsonl"
    assert write_history(path, history_lines(db, ticker_map, emit_config(), NOW))

    records = [json.loads(line) for line in path.read_text().splitlines()]
    assert records[0]["accession"].endswith("000014")
    assert {r["event"] for r in records} == {
        "earnings",
        "guidance",
        "agreement",
        "acquisition",
        "exec_change",
    }


def test_counts_verification_rate_covers_earnings_only(db, ticker_map):
    add(db, 1, "AAPL", "2026-11-05T20:00:00Z", items=("2.02", "5.02"))
    add(db, 2, "MSFT", "2026-11-05T20:00:00Z", items=("1.01",), facts=False)
    text = backfill_counts(db, ticker_map, Config(), NOW)
    assert "events: 3" in text
    assert "(1 of 4 values verified)" in text


def test_one_info_line_with_counts_per_type(db, ticker_map, caplog):
    seed_golden(db)
    with caplog.at_level(logging.INFO):
        events_for(db, ticker_map)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Filings events")]
    assert lines == [
        "Filings events: earnings=5, guidance=1, agreement=1, acquisition=1, exec_change=2"
    ]
