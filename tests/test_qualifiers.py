"""qualifier-fidelity: numbers keep their conditions from extraction to sentence.

Ollama and the Claude API are HTTP stubs on 127.0.0.1, so the real extraction, request,
validation and bakeoff code runs unmodified. All people, places and figures are fictional.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from src import cli as cli_mod
from src.config import Config, OllamaConfig, WriterConfig, load_config
from src.db import Database
from src.stories.writer import STORY_SYSTEM_PROMPT, build_story_request, parse_story_reply
from src.summarizers import schema
from src.summarizers.bakeoff import (
    QUALIFIER_FIXTURES,
    capture_score,
    control_qualifiers,
    load_qualifier_fixtures,
    run_qualifier_bakeoff,
)
from src.summarizers.claude_writer import (
    SYSTEM_PROMPT,
    WriterRun,
    article_lines,
    check_section,
    grounding_text,
)
from src.summarizers.local import (
    EXTRACTION_PROMPT,
    _briefing_text,
    _build_briefing_prompt,
    extract_post,
    generate_section_local,
    summarize_single,
    validate_briefing,
    with_details,
)
from src.summarizers.schema import (
    EXTRACTION_SCHEMA,
    PARSE_REQUIRED,
    ExtractionError,
    parse_extraction,
)
from src.summarizers.writer import write_sections
from src.validators.grounding import ValidatorRun, check_chunk
from src.validators.qualifiers import (
    Family,
    check_sentence,
    clean_qualified_numbers,
    family_of,
    keeps_condition,
    load_families,
    numbers_in,
    parse_number,
    same_number,
)
from tests.stub_claude import StubClaude, good_chunks
from tests.stub_ollama import StubOllama, canned_extraction

FAKE_KEY = "sk-test-NOT-A-REAL-KEY-456"
PAID = {"number": "$14,400", "qualifier": "already paid"}
ARTICLE_TEXT = (
    "Marrow County reimbursed Dana Reyes the $14,400 she had already paid in late fees. "
    "The housing office reviewed 1,870 leases. The council proposed a $5 million fund."
)


def _article(qualified=None, *, id: int = 1, summary: str | None = None, **extra) -> dict:
    """A writer article (as ``with_details`` gives it) with qualified numbers."""
    return {
        "id": id,
        "title": "Marrow County refunds tenants",
        "source": "Fixture Wire",
        "category": "World",
        "summary": summary or "Marrow County refunded late fees to Dana Reyes, a tenant.",
        "details": ["The housing office reviewed 1,870 leases."],
        "people": [{"name": "Dana Reyes", "role": "a tenant"}],
        "claims": [],
        "qualified_numbers": [PAID] if qualified is None else qualified,
        **extra,
    }


def _reply(**fields) -> str:
    return json.dumps({**canned_extraction("t"), **fields})


# --- 1. extraction field ----------------------------------------------------------------


def test_schema_field_sits_after_claims_and_before_section():
    keys = list(EXTRACTION_SCHEMA["properties"])
    assert keys.index("claims") + 1 == keys.index("qualified_numbers")
    assert keys.index("qualified_numbers") + 1 == keys.index("section")
    field = EXTRACTION_SCHEMA["properties"]["qualified_numbers"]
    assert field["maxItems"] == 5
    assert field["items"]["required"] == ["number", "qualifier"]
    # numbers is unchanged: signals and the grounding check read it.
    assert EXTRACTION_SCHEMA["properties"]["numbers"]["items"] == {"type": "string"}


def _objects(node: dict, path: str = "$"):
    if node.get("type") == "object" and "properties" in node:
        yield path, node
        for key, child in node["properties"].items():
            yield from _objects(child, f"{path}.{key}")
    if isinstance(node.get("items"), dict):
        yield from _objects(node["items"], f"{path}[]")


def test_model_schema_requires_every_field_except_ticker_sentiment():
    # The local model skips optional fields (2026-12-08: one optional field cost people,
    # claims, section and kind on all 113 articles), so every object requires its fields.
    for path, node in _objects(EXTRACTION_SCHEMA):
        optional = set(node["properties"]) - set(node["required"])
        assert optional == ({"ticker_sentiment"} if path == "$" else set()), path
    for path, node in _objects(schema.BASE_EXTRACTION_SCHEMA):
        assert set(node["properties"]) == set(node["required"]), path
    assert "qualified_numbers" not in PARSE_REQUIRED
    assert PARSE_REQUIRED == (
        "what_happened",
        "details",
        "entities",
        "numbers",
        "event_date",
        "status",
        "is_roundup",
    )


def test_prompt_has_one_rule_with_one_fictional_example():
    rules = [line for line in EXTRACTION_PROMPT.splitlines() if "qualified_numbers" in line]
    assert len(rules) == 1 and rules[0].startswith("- qualified_numbers:")
    text = EXTRACTION_PROMPT.format(title="", source="", category="", published="", text="")
    assert '"Port Vela would spend up to $3 million on the pier"' in text
    assert '{"number": "$3 million", "qualifier": "up to"}' in text
    assert "Use [] if no figure has one." in text
    for word in ("proposed", "pending", "estimated", "if approved", "already paid", "alleged"):
        assert word in text


def test_output_cap_fits_a_maximal_reply_with_qualified_numbers():
    # The maximal reply of test_extraction.py's cap test, plus the new field at its limits
    # (5 items, 8-word qualifiers): about 200 more estimated tokens.
    words = lambda n: " ".join(["council"] * n)  # noqa: E731
    reply = {
        "what_happened": words(120),
        "details": [words(schema.DETAIL_MAX_WORDS)] * schema.MAX_DETAILS,
        "entities": ["Example Name"] * schema.MAX_LIST_ITEMS,
        "numbers": ["$1.2 billion"] * schema.MAX_LIST_ITEMS,
        "event_date": "2026-12-01",
        "status": "happened",
        "is_roundup": False,
        "people": [{"name": "Mara Velin", "role": words(6)}] * schema.MAX_PEOPLE,
        "claims": [
            {
                "text": words(35),
                "kind": "reported",
                "speaker": "Mara Velin",
                "subject": words(4),
                "tone": "evaluative",
                "neutral": words(30),
            }
        ]
        * schema.MAX_CLAIMS,
        "qualified_numbers": [{"number": "$1.2 billion", "qualifier": words(8)}]
        * schema.MAX_QUALIFIED,
        "section": "us-politics",
        "kind": "news",
        "ticker_sentiment": {},
    }
    assert len(json.dumps(reply, indent=2)) / 3.4 <= OllamaConfig().extract_num_predict


def test_parse_keeps_items_found_in_the_article():
    raw = _reply(qualified_numbers=[PAID, {"number": "$5 million", "qualifier": "proposed"}])
    got = parse_extraction(raw, 60, article_text=ARTICLE_TEXT)
    assert got["qualified_numbers"] == [PAID, {"number": "$5 million", "qualifier": "proposed"}]


def test_invented_qualifier_is_dropped_at_parse():
    raw = _reply(
        qualified_numbers=[
            {"number": "$14,400", "qualifier": "per year"},  # not in the article
            {"number": "$99,000", "qualifier": "already paid"},  # number not in the article
            {"number": "$14,40", "qualifier": "already paid"},  # only part of a number
            PAID,
        ]
    )
    assert parse_extraction(raw, 60, article_text=ARTICLE_TEXT)["qualified_numbers"] == [PAID]


def test_match_ignores_case_whitespace_and_quote_style():
    text = "The fund is ‘proposed’ for now. Reyes had  ALREADY\npaid $14,400."
    items = [
        {"number": "$14,400", "qualifier": "already paid"},
        {"number": "$14,400", "qualifier": "'Proposed'"},
    ]
    assert clean_qualified_numbers(items, text) == items


@pytest.mark.parametrize(
    "value",
    [
        "already paid",
        {"number": "$14,400"},
        None,
        42,
        [["$14,400", "already paid"]],
        [{"number": "$14,400"}],
        [{"number": 14400, "qualifier": "already paid"}],
        [{"number": "$14,400", "qualifier": ""}],
        [{"number": "$14,400", "qualifier": "already paid in full by the tenant last year"}],
        [{"number": "fourteen", "qualifier": "already paid"}],
    ],
)
def test_malformed_values_never_fail_an_extraction(value):
    got = parse_extraction(_reply(qualified_numbers=value), 60, article_text=ARTICLE_TEXT)
    assert got["qualified_numbers"] == []


def test_missing_field_and_missing_text_give_empty():
    assert parse_extraction(_reply(), 60, article_text=ARTICLE_TEXT)["qualified_numbers"] == []
    assert parse_extraction(_reply(qualified_numbers=[PAID]), 60)["qualified_numbers"] == []
    with pytest.raises(ExtractionError):  # the old rules still hold
        parse_extraction(json.dumps({"what_happened": "x"}), 60, article_text=ARTICLE_TEXT)


def test_at_most_five_items_and_no_repeats():
    items = [PAID, PAID]
    items += [{"number": f"{n},000", "qualifier": "proposed"} for n in range(101, 107)]
    text = ARTICLE_TEXT + " " + " ".join(f"A proposed {n},000." for n in range(101, 107))
    got = clean_qualified_numbers(items, text)
    assert len(got) == 5 and got[0] == PAID


@pytest.mark.parametrize(
    ("number", "qualifier", "kept"),
    [
        # Shapes the local model really returned (2026-12-08 check): descriptions, not
        # conditions. Enforcing them would drop good sentences.
        ("163,000", "light years away", False),
        ("39 percent", "of the vote", False),
        ("$600 million", "nearly", False),
        ("100", "days into its five-year mission", False),
        ("33%", "pending", True),
        ("$45 billion", "over the next five years", True),
        ("$475", "per share", True),
    ],
)
def test_only_real_conditions_are_kept(number: str, qualifier: str, kept: bool):
    item = {"number": number, "qualifier": qualifier}
    assert bool(clean_qualified_numbers([item], f"It was {number} {qualifier}.")) is kept


def test_a_condition_far_from_its_number_is_not_its_condition():
    text = "The plan is proposed. " + "The council met again. " * 12 + "It counted 4,200 trees."
    assert clean_qualified_numbers([{"number": "4,200", "qualifier": "proposed"}], text) == []


async def test_real_extraction_keeps_only_grounded_items():
    full_text = ARTICLE_TEXT * 2
    with StubOllama() as stub:
        stub.set_extraction_extra(
            lambda title: {
                "qualified_numbers": [PAID, {"number": "$5 million", "qualifier": "per year"}]
            }
        )
        from src.http import make_client

        async with make_client() as client:
            result = await summarize_single(
                client,
                OllamaConfig(host=stub.url),
                {"id": 7, "title": "Refunds", "full_text": full_text},
            )
        [call] = stub.generate_calls
    assert result.success and result.extraction["qualified_numbers"] == [PAID]
    assert "qualified_numbers" in call["body"]["format"]["required"]


def test_posts_have_none():
    result = extract_post({"id": 3, "full_text": "Paid $14,400 already, the post says."})
    assert result.extraction["qualified_numbers"] == []


def test_old_stored_extraction_still_loads(tmp_path: Path):
    db = Database(tmp_path / "t.db")
    db.connect()
    now = datetime.now(timezone.utc).isoformat()
    for n in (1, 2, 3):
        db.conn.execute(
            "INSERT INTO articles (url, url_hash, title, source, category, fetched_at, summary) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"https://e.test/{n}", f"h{n}", f"T{n}", "S", "World", now, f"Summary {n}."),
        )
    db.conn.commit()
    old = {
        "what_happened": "Summary 1.",
        "details": [],
        "entities": [],
        "numbers": [],
        "event_date": None,
        "status": "happened",
        "is_roundup": False,
    }
    db.save_extraction(1, old, "m")  # saved before the field existed
    db.save_extraction(2, {**old, "qualified_numbers": [PAID]}, "m")
    db.save_extraction(3, {**old, "qualified_numbers": "junk"}, "m")
    assert db.get_extraction_qualified_numbers([1, 2, 3]) == {1: [], 2: [PAID], 3: []}
    articles = with_details(db, db.get_todays_articles())
    by_id = {a["id"]: a for a in articles}
    assert by_id[1]["qualified_numbers"] == [] and by_id[2]["qualified_numbers"] == [PAID]
    assert "Conditions" not in "\n".join(article_lines([by_id[1]]))
    assert check_sentence("It reimbursed $14,400.", [by_id[1]]) is None
    db.close()


# --- 2. writers ---------------------------------------------------------------------------


def test_article_lines_list_the_conditions():
    lines = article_lines([_article([PAID, {"number": "$5 million", "qualifier": "proposed"}])])
    i = lines.index("Conditions:")
    assert lines[i + 1 : i + 3] == ["- $14,400: already paid", "- $5 million: proposed"]
    assert "Conditions:" not in article_lines([_article([])])


def test_local_briefing_text_lists_the_conditions_in_the_same_form():
    assert "Conditions: $14,400: already paid." in _briefing_text(_article())
    assert "Conditions" not in _briefing_text(_article([]))


def test_grounding_text_covers_the_condition_lines():
    article = _article(summary="Marrow County refunded late fees to Dana Reyes, a tenant.")
    source = grounding_text(article)
    for line in article_lines([article]):
        if line.startswith("- $"):
            assert check_chunk(line, [source]) is None
    assert check_chunk("Reyes had already paid $14,400.", [source]) is None


def test_every_writer_prompt_has_the_rule():
    local = _build_briefing_prompt({"World": [(1, "Fact.")]})
    for prompt in (SYSTEM_PROMPT, STORY_SYSTEM_PROMPT, local):
        assert "condition" in prompt and "same sentence, or leave the number out" in prompt


def test_story_request_carries_the_conditions():
    from src.stories.store import Story

    config = Config(writer=WriterConfig(mode="claude"))
    story = Story(
        id=1,
        slug="marrow-refunds",
        title="Marrow refunds",
        section="World",
        keys=["Marrow County"],
        background="",
        started="2026-12-08",
        last_update="2026-12-08",
        status="active",
        pinned=False,
        status_since="2026-12-08",
    )
    body = build_story_request(config, story, [_article()], "2026-12-08")
    assert "Conditions:\n- $14,400: already paid" in body["messages"][0]["content"]


# --- 3. the check -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sentence", "fails"),
    [
        # The two DEVPLAN fixture sentences.
        ("Marrow County reimbursed $14,400 to Dana Reyes, a tenant.", True),
        ("Marrow County reimbursed the $14,400 she had already paid.", False),
        ("The county refunded the $14,400 Reyes previously paid.", False),
        ("The county counted 14,400 tenants.", False),  # not the same number: no "$"
        ("The housing office reviewed 1,870 leases.", False),  # no qualifier
    ],
)
def test_devplan_fixtures(sentence, fails):
    assert (check_sentence(sentence, [_article()]) is not None) == fails


def test_proposed_cost_and_unit_matching():
    article = _article([{"number": "$5 million", "qualifier": "proposed"}])
    assert check_sentence("The council would cost $5 million.", [article]) is None
    assert check_sentence("The fund would cost $5 million.", [article]) is None
    miss = check_sentence("The fund costs $5 million.", [article])
    assert miss is not None and (miss.number, miss.qualifier) == ("$5 million", "proposed")
    assert check_sentence("The fund costs $5M.", [article]) is not None
    assert check_sentence("The fund costs $5,000,000.", [article]) is not None
    assert check_sentence("The program helped 5 million people.", [article]) is None
    people = _article([{"number": "5 million people", "qualifier": "proposed"}])
    assert check_sentence("The fund costs $5 million.", [people]) is None


def test_number_normalization():
    assert same_number(parse_number("$1.2 million"), parse_number("$1.2M"))
    assert same_number(parse_number("$1.2 million"), parse_number("$1,200,000"))
    assert not same_number(parse_number("$14,400"), parse_number("14,400 people"))
    assert not same_number(parse_number("$5 million"), parse_number("5 million people"))
    assert not same_number(parse_number("14,400 people"), parse_number("14,400 workers"))
    assert same_number(parse_number("12%"), parse_number("12 percent"))
    assert same_number(parse_number("$3 billion"), parse_number("3 billion dollars"))


def test_years_and_small_counts_are_skipped():
    year = _article([{"number": "2027", "qualifier": "proposed"}])
    assert check_sentence("The bridge opens in 2027.", [year]) is None
    small = _article([{"number": "12 lawmakers", "qualifier": "proposed"}])
    assert check_sentence("Twelve votes came from 12 lawmakers.", [small]) is None
    assert [m.skip for m in numbers_in("In 2027, 12 lawmakers, 12% and $12 and 340")] == [
        True,
        True,
        False,
        False,
        False,
    ]


def test_bare_duplicate_in_another_cited_article_passes():
    bare = _article([], id=2, summary="The county refunded $14,400 to a tenant.")
    sentence = "Marrow County reimbursed $14,400."
    assert check_sentence(sentence, [_article(), bare]) is None
    assert check_sentence(sentence, [_article()]) is not None  # not cited: still fails
    # Another article that gives the number with the same condition is not bare.
    same = _article([], id=2, summary="The tenant had already paid $14,400.")
    assert check_sentence(sentence, [_article(), same]) is not None


def test_bare_in_the_same_articles_what_happened_passes():
    article = _article(summary="Marrow County refunded $14,400 to Dana Reyes, a tenant.")
    assert check_sentence("Marrow County reimbursed $14,400.", [article]) is None
    # A bare mention only in details does not count.
    detail = _article(details=["The county refunded $14,400."])
    assert check_sentence("Marrow County reimbursed $14,400.", [detail]) is not None


@pytest.mark.parametrize(
    ("qualifier", "family", "kept"),
    [
        ("if approved", "proposed", "The plan could cost $9 million."),
        ("pending", "proposed", "The deal, awaiting a vote, is worth $9 million."),
        ("estimated", "estimated", "Repairs cost roughly $9 million."),
        ("up to", "estimated", "Repairs could cost as much as $9 million."),
        ("had already paid", "past_payment", "Reyes previously paid $9 million."),
        ("alleged", "alleged", "Prosecutors accused the firm of taking $9 million."),
        ("per year", "rate", "The charge is $9 million annually."),
        ("over ten years", "rate", "The 10-year deal is worth $9 million."),
    ],
)
def test_families(qualifier, family, kept):
    assert family_of(qualifier).name == family
    article = _article([{"number": "$9 million", "qualifier": qualifier}])
    assert check_sentence(kept, [article]) is None
    assert check_sentence("The firm got $9 million.", [article]) is not None


def test_one_family_per_qualifier_chosen_by_its_words():
    families = (Family("a", ("would",)), Family("b", ("already", "had paid")))
    assert family_of("had already paid", families).name == "b"  # two hits beat one
    assert family_of("would", families).name == "a"
    assert family_of("for the first phase", families) is None


def test_shared_content_word_with_stemming_or_family_wording():
    article = _article([{"number": "$9 million", "qualifier": "subject to approval"}])
    assert family_of("for the first phase") is None
    assert check_sentence("Once approved, the grant is $9 million.", [article]) is None
    assert check_sentence("The grant would be $9 million.", [article]) is None
    assert check_sentence("The grant is $9 million.", [article]) is not None
    assert keeps_condition("It covers the first phases.", "for the first phase")


def test_families_file_loads_and_a_bad_file_gives_none(tmp_path: Path):
    names = [f.name for f in load_families()]
    assert names == ["proposed", "estimated", "past_payment", "alleged", "rate"]
    bad = tmp_path / "bad.toml"
    bad.write_text("not [valid", encoding="utf-8")
    assert load_families(bad) == ()


# --- 3b. where the check runs, and its modes ---------------------------------------------

BAD = "A refund check for $14,400 went out from Marrow County. [[1]]"
GOOD = "Marrow County reimbursed the $14,400 Dana Reyes, a tenant, had already paid. [[1]]"
_TAILS = ("cargo", "crate", "pallet", "freight", "barge")


def _good(n: int) -> str:
    """*n* distinct grounded chunks (lowercase tail words keep them from repeating)."""
    return " ".join(
        "The housing office reviewed 1,870 leases "
        + " ".join(f"{t}{chr(97 + k)}x" for t in _TAILS)
        + ". [[1]]"
        for k in range(n)
    )


def test_check_section_drops_with_reason_and_logs_number_and_condition(caplog):
    run = WriterRun()
    with caplog.at_level(logging.INFO, logger="src.summarizers.claude_writer"):
        draft = check_section(
            f"{GOOD} {BAD} {_good(3)}", [_article()], WriterConfig(), ValidatorRun(), run
        )
    assert draft is not None and "$14,400 Dana Reyes" in draft.text
    assert "refund check for $14,400" not in draft.text
    assert run.dropped["qualifier"] == 1
    assert 'Writer dropped a chunk (qualifier: $14,400 without "already paid")' in caplog.text


def test_story_paragraph_goes_through_the_check():
    reply = json.dumps({"today": f"{GOOD} {BAD} {_good(3)}", "background": "x"})
    today, _ = parse_story_reply(reply)
    run = WriterRun()
    draft = check_section(today, [_article()], WriterConfig(), ValidatorRun(), run, "World")
    assert draft is not None and run.dropped["qualifier"] == 1
    assert "refund check for $14,400" not in draft.text


@pytest.mark.parametrize(
    ("mode", "dropped", "kept_bad", "warned"),
    [("enforce", 1, False, False), ("warn", 0, True, True), ("off", 0, True, False)],
)
def test_modes_in_the_claude_writer(caplog, mode, dropped, kept_bad, warned):
    run = WriterRun()
    validator = ValidatorRun(qualifier_mode=mode)
    with caplog.at_level(logging.INFO):
        draft = check_section(f"{BAD} {_good(4)}", [_article()], WriterConfig(), validator, run)
    assert run.dropped.get("qualifier", 0) == dropped
    assert ("refund check for $14,400" in draft.text) == kept_bad
    assert ("Qualifier check ($14,400 without" in caplog.text) == warned


@pytest.mark.parametrize(
    ("mode", "kept_bad", "logged"),
    [("enforce", False, True), ("warn", True, True), ("off", True, False)],
)
def test_modes_on_the_local_path(caplog, mode, kept_bad, logged):
    text = (
        "Marrow County reimbursed $14,400 to Dana Reyes, a tenant. "
        "The housing office reviewed 1,870 leases."
    )
    segments = json.dumps([{"topic": "World", "text": text, "source_article_ids": [1]}])
    article = _article(details=["The housing office reviewed 1,870 leases."])
    with caplog.at_level(logging.INFO, logger="src.summarizers.local"):
        rendered, _ = validate_briefing(
            text, segments, [article], ValidatorRun(qualifier_mode=mode), "world-news"
        )
    assert ("reimbursed $14,400" in rendered) == kept_bad
    assert "reviewed 1,870 leases" in rendered
    assert ("Qualifier check ($14,400 without" in caplog.text) == logged


async def test_local_section_writer_drops_the_sentence():
    text = (
        "Marrow County reimbursed $14,400 to Dana Reyes, a tenant. "
        "The housing office reviewed 1,870 leases."
    )
    briefing = {"segments": [{"topic": "World", "text": text, "source_article_ids": [1]}]}
    with StubOllama(briefing=briefing) as stub:
        segments = await generate_section_local(
            OllamaConfig(host=stub.url), "World", [_article()], ValidatorRun()
        )
    assert segments == [
        {
            "topic": "World",
            "text": "The housing office reviewed 1,870 leases.",
            "source_article_ids": [1],
        }
    ]


def test_qualifier_check_setting(monkeypatch):
    monkeypatch.delenv("QUALIFIER_CHECK", raising=False)
    assert load_config().qualifier_check == "enforce"
    for raw, want in (("warn", "warn"), (" OFF ", "off"), ("bogus", "enforce"), ("", "enforce")):
        monkeypatch.setenv("QUALIFIER_CHECK", raw)
        config = load_config()
        assert config.qualifier_check == want
        assert ValidatorRun.from_config(config).qualifier_mode == want


# --- full write_sections run --------------------------------------------------------------


@pytest.fixture
def writer_db(tmp_path: Path):
    database = Database(tmp_path / "w.db")
    database.connect()
    now = datetime.now(timezone.utc).isoformat()
    for n in (1, 2):
        database.conn.execute(
            "INSERT INTO articles (url, url_hash, title, source, category, fetched_at, "
            "full_text) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"https://e.test/{n}", f"h{n}", f"Widget report {n}", f"Source {n}", "Tech", now, "x"),
        )
    database.conn.commit()
    for n in (1, 2):
        database.save_extraction(
            n,
            {
                "what_happened": f"Orion Corp reported {n}00 widgets shipped to Lisbon.",
                "details": ["Orion Corp would spend $5 million on a new plant."],
                "entities": [],
                "numbers": [],
                "event_date": None,
                "status": "happened",
                "is_roundup": False,
                "qualified_numbers": [{"number": "$5 million", "qualifier": "would spend"}],
            },
            "m",
        )
    yield database
    database.close()


async def test_full_write_sections_run_counts_the_drop_in_last_run_json(
    writer_db, tmp_path, monkeypatch
):
    from src.main import _write_status

    creds = tmp_path / "creds"
    creds.mkdir()
    (creds / "anthropic_api_key").write_text(FAKE_KEY, encoding="utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    bad = "Orion Corp spent $5 million on a new plant in Lisbon. [[1]]"
    with StubClaude() as claude, StubOllama() as ollama:
        claude.reply("Tech", f"{good_chunks(1, 2)} {bad} {good_chunks(2, 2)}")
        config = Config(
            ollama=OllamaConfig(host=ollama.url),
            writer=WriterConfig(
                mode="claude",
                api_url=claude.url,
                price_in_per_mtok=3.0,
                price_out_per_mtok=15.0,
            ),
        )
        run = WriterRun()
        await write_sections(writer_db, config, ValidatorRun.from_config(config), run)
        [request] = claude.requests
    assert "Conditions:\n- $5 million: would spend" in request["body"]["messages"][0]["content"]
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    [segment] = writer_db.get_briefing(today)["segment_map"]
    assert segment["writer"] == "claude" and "$5 million" not in segment["text"]
    assert segment["stats"]["dropped"]["qualifier"] == 1

    _write_status(tmp_path, "ok", "done", writer=run.metadata())
    status = json.loads((tmp_path / "last_run.json").read_text(encoding="utf-8"))
    assert status["writer"]["dropped"]["qualifier"] == 1


# --- 4. measurement -----------------------------------------------------------------------


def test_ten_fixture_articles_with_planted_and_plain_numbers():
    fixtures = load_qualifier_fixtures()
    assert len(fixtures) == 10
    for article in fixtures:
        assert article["planted"]
        for item in article["planted"]:
            assert clean_qualified_numbers([item], article["text"]) == [item]
        planted = [parse_number(p["number"]) for p in article["planted"]]
        assert len(article["plain"]) >= 3
        for plain in article["plain"]:
            assert plain in article["text"]
            number = parse_number(plain)
            assert not any(same_number(number, p) for p in planted), plain


def test_control_echoes_so_it_captures_but_is_imprecise():
    fixtures = load_qualifier_fixtures()
    control = capture_score([control_qualifiers(a) for a in fixtures], fixtures)
    assert control["capture"] == 1.0
    assert control["precision"] < 0.5
    perfect = capture_score([a["planted"] for a in fixtures], fixtures)
    assert perfect == {"capture": 1.0, "precision": 1.0, "returned": perfect["returned"]}
    assert capture_score([[] for _ in fixtures], fixtures)["precision"] is None


def _planted_by_title(title: str) -> dict:
    by_title = {a["title"]: a["planted"] for a in load_qualifier_fixtures()}
    return {"qualified_numbers": by_title.get(title, [])}


async def test_run_qualifier_bakeoff_scores_both_arms():
    with StubOllama(model="fixture-model:1b") as stub:
        stub.set_extraction_extra(_planted_by_title)
        config = Config(ollama=OllamaConfig(host=stub.url))
        report = await run_qualifier_bakeoff(config, "fixture-model:1b", QUALIFIER_FIXTURES)
        assert len(stub.generate_calls) == 10
    assert report["extraction"] == {"capture": 1.0, "precision": 1.0, "returned": 11, "failed": 0}
    assert report["control"]["capture"] == 1.0 and report["control"]["precision"] < 0.5


def test_cli_prints_both_arms_and_exits_0(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "t.db"))
    with StubOllama(model="fixture-model:1b") as stub:
        stub.set_extraction_extra(_planted_by_title)
        monkeypatch.setenv("OLLAMA_HOST", stub.url)
        result = CliRunner().invoke(
            cli_mod.cli, ["bakeoff", "--qualifiers", "--model", "fixture-model:1b"]
        )
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert "10 fixture articles" in lines[0]
    assert lines[1].split() == ["arm", "capture", "precision", "returned"]
    assert lines[2].split()[:3] == ["extraction", "100%", "100%"]
    assert lines[3].split()[:2] == ["control", "100%"]


def test_cli_without_ollama_exits_1_and_without_model_needs_qualifiers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:1")
    result = CliRunner().invoke(cli_mod.cli, ["bakeoff", "--qualifiers"])
    assert result.exit_code == 1 and "not reachable" in result.output
    result = CliRunner().invoke(cli_mod.cli, ["bakeoff"])
    assert result.exit_code == 2 and "--model" in result.output
