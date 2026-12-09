"""section-polish: section titles, interest order, token budget and duplicate links.

Ollama and the Claude API are HTTP stubs on 127.0.0.1 (``stub_ollama`` / ``stub_claude``),
so the real ``write_sections``, story writer, local writer, ``bakeoff`` and
``render_dashboard`` code runs unmodified. All names, outlets and places are fictional.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import pytest

from src.config import load_config
from src.db import Database
from src.processors.interest import Interests, load_interests, order_by_interest
from src.processors.lanes import load_sections, route_articles, section_titles
from src.publishers.html import build_cited_sections, render_dashboard
from src.publishers.terminal import render_terminal
from src.summarizers.bakeoff import run_bakeoff
from src.summarizers.budget import estimate_tokens
from src.summarizers.claude_writer import THINKING_HEADROOM_TOKENS, request_text
from src.summarizers.local import BRIEFING_NUM_PREDICT
from src.summarizers.writer import write_sections
from src.validators.grounding import ValidatorRun
from tests.section_polish_day import (
    CRYPTO,
    DEV,
    GOLDEN,
    POLITICS,
    STRIKE,
    WORLD,
    add_article,
    make_config,
    record_bodies,
    seed_day,
    today,
    write_claude_day,
    write_credentials,
)
from tests.stub_claude import Reply, StubClaude, article_ids, good_chunks
from tests.stub_ollama import BRIEFING_MARKER, StubOllama

CPT = 4  # CHARS_PER_TOKEN default
MODEL = "test-model:7b"
TITLES = {
    CRYPTO: "Crypto",
    DEV: "Tech and AI",
    "Art / Ceramics / Visual": "Art",
    "Science / Space": "Science and Space",
}
SECTIONS_TOML = Path(__file__).resolve().parents[1] / "config" / "sections.toml"


# --- fixtures and helpers -----------------------------------------------------------


@pytest.fixture
def db(tmp_path: Path):
    database = Database(tmp_path / "t.db")
    database.connect()
    yield database
    database.close()


@pytest.fixture
def ollama():
    with StubOllama() as stub:
        yield stub


@pytest.fixture
def claude():
    with StubClaude() as stub:
        yield stub


@pytest.fixture
def credentials(tmp_path: Path, monkeypatch) -> Path:
    directory = write_credentials(tmp_path / "creds")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(directory))
    return directory


def interests_file(tmp_path: Path, keywords: dict[str, int]) -> Interests:
    path = tmp_path / "interests.toml"
    path.write_text(
        "[keywords]\n" + "".join(f'"{k}" = {w}\n' for k, w in keywords.items()),
        encoding="utf-8",
    )
    return load_interests(str(path))


def content(request: dict) -> str:
    return request["body"]["messages"][0]["content"]


def section_requests(stub: StubClaude, section: str | None = None) -> list[dict]:
    return [
        r
        for r in stub.requests
        if content(r).startswith("Section:")
        and (section is None or content(r).startswith(f"Section: {section}\n"))
    ]


def story_requests(stub: StubClaude) -> list[dict]:
    return [r for r in stub.requests if content(r).startswith("Story: ")]


def claude_tokens(request: dict) -> int:
    return estimate_tokens(request_text(request["body"]), CPT)


def ollama_text(call: dict) -> str:
    body = call["body"]
    return "\n".join(t for t in (body.get("system", ""), body["prompt"]) if t)


def ollama_tokens(call: dict) -> int:
    return estimate_tokens(ollama_text(call), CPT)


def prompt_ids(call: dict) -> list[int]:
    """Article ids in a local briefing prompt (``  [id] text``) or a bakeoff prompt."""
    text = ollama_text(call)
    return [int(m) for m in re.findall(r"^\s*\[(\d+)\] ", text, re.MULTILINE)]


def briefing_calls(stub: StubOllama) -> list[dict]:
    return [c for c in stub.generate_calls if BRIEFING_MARKER in c["body"].get("prompt", "")]


def budget_warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == "src.summarizers.budget" and r.levelno == logging.WARNING
    ]


def render(db: Database, segments: list[dict] | None, **kwargs) -> str:
    return render_dashboard(
        articles=db.get_todays_articles(),
        market_data=[],
        health_checks=[],
        briefing="brief",
        briefing_segments=segments,
        **kwargs,
    )


def cited_json(html: str) -> list[dict]:
    raw = re.search(r'id="cited-data">(.*?)</script>', html, re.S).group(1)
    return json.loads(raw)


def segment_json(html: str) -> list[dict]:
    raw = re.search(r'id="segment-data">(.*?)</script>', html, re.S).group(1)
    return json.loads(raw)


# Three World articles for the budget tests. Inserted Zephyr last, so it is first in
# today's order (newest first); interests rank it lowest.
TRIO = [
    (21, "Quist harbor dredged"),
    (22, "Marlow port expands"),
    (23, "Zephyr ferry route reopens"),
]
TRIO_INTERESTS = {"quist": 5, "marlow": 3}


def seed_trio(db: Database, keys: list[str] | tuple[str, ...] = ()) -> None:
    for n, title in TRIO:
        add_article(db, n, WORLD, title, keys)


# --- 1. titles ------------------------------------------------------------------------


def test_titles_are_optional_and_missing_shows_the_name():
    sections = load_sections()
    assert sections.display_titles() == TITLES
    assert sections.title_of(CRYPTO) == "Crypto"
    assert sections.title_of(WORLD) == WORLD  # no title: the name
    assert sections.title_of("Not a section") == "Not a section"
    # Names are unchanged: they stay the key.
    assert sections.names["crypto"] == CRYPTO and sections.names["software-dev"] == DEV


@pytest.mark.parametrize("value", ['""', '"   "', "5", "true", "[]"])
def test_empty_or_non_string_title_is_a_config_error(tmp_path, value):
    path = tmp_path / "sections.toml"
    path.write_text(
        f'[[sections]]\nid = "a"\nname = "A"\ntitle = {value}\n\n'
        '[[sections]]\nid = "drop"\nname = "Drop"\ndrop = true\n'
    )
    with pytest.raises(ValueError, match="title"):
        load_sections(path)
    assert section_titles(path) == {}  # renderers fall back to names, never crash


def test_routing_still_uses_names_with_titles_set():
    sections = load_sections()
    articles = [
        {"id": 1, "category": "Crypto / Web3 / ReFi feed"},
        {"id": 2, "category": "World News"},
        {"id": 3, "category": "Crypto / Web3 / ReFi"},
    ]
    routed = route_articles(articles, {2: "software-dev", 3: "not-a-section"}, sections)
    assert [a["category"] for a in routed] == [CRYPTO, DEV, CRYPTO]
    assert sections.default_for(CRYPTO) == "crypto"


async def test_titles_render_on_page_and_terminal_while_models_get_names(
    db, ollama, claude, credentials, capsys
):
    seed_day(db)
    # A crypto story, so the heading above a section's stories is checked too.
    add_article(
        db, 7, CRYPTO, "Tessel ledger halts withdrawals", ["Tessel ledger", "withdrawal halt"]
    )
    add_article(db, 8, CRYPTO, "Tessel ledger users wait", ["Tessel ledger", "withdrawal halt"])
    segments = await write_claude_day(db, make_config(ollama, claude))

    # Models and stored segments keep the raw names.
    assert {content(r).split("\n")[0] for r in section_requests(claude)} == {
        f"Section: {s}" for s in (CRYPTO, DEV, POLITICS, WORLD)
    }
    assert {s["topic"] for s in segments if s.get("kind") != "story"} == {
        CRYPTO,
        DEV,
        POLITICS,
        WORLD,
    }
    stories = [s for s in segments if s.get("kind") == "story"]
    assert {s["category"] for s in stories} == {CRYPTO, WORLD}  # matching still works

    html = render(db, segments)
    cited = cited_json(html)
    by_topic = {s["topic"]: s for s in cited if s.get("kind") != "story"}
    assert by_topic[DEV]["heading"] == "Tech and AI"
    assert by_topic[CRYPTO]["heading"] == "Crypto"
    assert "heading" not in by_topic[WORLD]  # no title: the page shows the name
    crypto_story = next(s for s in cited if s.get("kind") == "story" and s["category"] == CRYPTO)
    assert crypto_story["category_heading"] == "Crypto"
    world_story = next(s for s in cited if s.get("kind") == "story" and s["category"] == WORLD)
    assert "category_heading" not in world_story
    # Sections and the headline list are titled; the page shows titles, never names.
    assert "<h2>Tech and AI</h2>" in html and "<h2>Crypto</h2>" in html
    assert "<h3>Tech and AI</h3>" in html and "<h3>Crypto</h3>" in html
    assert f"<h2>{DEV}</h2>" not in html and f"<h3>{DEV}</h3>" not in html
    assert f'data-name="{DEV}"' in html  # the name stays the key

    render_terminal(
        articles=db.get_todays_articles(), market_data=[], health_checks=[], briefing="brief"
    )
    out = capsys.readouterr().out
    assert "Tech and AI" in out and DEV not in out


def test_an_old_stored_briefing_gets_titles(db):
    add_article(db, 1, DEV, "Quillon release adds build cache")
    old_shape = [{"topic": DEV, "text": "Old text.", "source_article_ids": [1]}]
    cited = [
        {
            "topic": DEV,
            "text": "Old text.",
            "cited_text": "Old text. [[1]]",
            "source_article_ids": [1],
            "writer": "claude",
        }
    ]

    html = render(db, old_shape)
    assert segment_json(html)[0]["heading"] == "Tech and AI"
    assert segment_json(html)[0]["topic"] == DEV
    assert "<h2>Tech and AI</h2>" in html and "Old text." in html

    html = render(db, cited)
    assert cited_json(html)[0]["heading"] == "Tech and AI"
    assert cited_json(html)[0]["topic"] == DEV


def test_explicit_empty_titles_render_names(db):
    add_article(db, 1, DEV, "Quillon release adds build cache")
    html = render(db, None, section_titles={})
    assert f"<h3>{DEV}</h3>" in html


# --- 2. order -------------------------------------------------------------------------


def _order(segments: list[dict]) -> list[tuple[str | None, str]]:
    return [(s.get("kind"), s.get("category") or s["topic"]) for s in segments]


DEFAULT_ORDER = [
    (None, CRYPTO),
    (None, DEV),
    (None, POLITICS),
    ("story", WORLD),
    (None, WORLD),
]


async def test_no_interests_keeps_todays_order(db, ollama, claude, credentials, tmp_path):
    seed_day(db)
    missing = load_interests(str(tmp_path / "no-such-file.toml"))
    assert not missing
    segments = await write_claude_day(db, make_config(ollama, claude), interests=missing)
    assert _order(segments) == DEFAULT_ORDER


async def test_no_interests_argument_keeps_todays_order(db, ollama, claude, credentials):
    seed_day(db)
    segments = await write_claude_day(db, make_config(ollama, claude))
    assert _order(segments) == DEFAULT_ORDER


async def test_sections_follow_their_best_article(db, ollama, claude, credentials, tmp_path):
    seed_day(db)
    interests = interests_file(tmp_path, {"riverbank": 5, "quillon": 2})
    segments = await write_claude_day(db, make_config(ollama, claude), interests=interests)
    # Politics (5), Dev (2), then the ties (0) in today's order.
    assert _order(segments) == [
        (None, POLITICS),
        (None, DEV),
        (None, CRYPTO),
        ("story", WORLD),
        (None, WORLD),
    ]
    # Page and terminal show the stored order.
    html = render(db, segments)
    assert [s["topic"] for s in segment_json(html)][:2] == [POLITICS, DEV]


async def test_story_articles_count_for_their_section(db, ollama, claude, credentials, tmp_path):
    seed_day(db)
    # Only story articles (1, 2) match: World still moves to the top.
    interests = interests_file(tmp_path, {"dockers": 4})
    segments = await write_claude_day(db, make_config(ollama, claude), interests=interests)
    assert _order(segments)[:2] == [("story", WORLD), (None, WORLD)]
    world = next(s for s in segments if s.get("topic") == WORLD)
    assert 2 not in world["source_article_ids"]  # article 2 went to the story


async def test_same_day_reuse_keeps_the_stored_order(db, ollama, claude, credentials, tmp_path):
    seed_day(db)
    first = await write_claude_day(
        db, make_config(ollama, claude), interests=interests_file(tmp_path, {"riverbank": 5})
    )
    again = await write_claude_day(
        db, make_config(ollama, claude), interests=interests_file(tmp_path, {"tessel": 5})
    )
    assert _order(again) == _order(first)


def test_reading_stays_in_place_and_ties_keep_order():
    interests = Interests(keywords={"vela": 5, "corvin": 2})
    groups = {
        "Alpha": [{"title": "Plain"}],
        "Reading": [{"title": "Port Vela essay"}],
        "Beta": [{"title": "Plain too"}],
        "Gamma": [{"title": "Corvin trial"}],
        "Delta": [{"title": "Port Vela strike"}],
    }
    assert list(order_by_interest(groups, interests)) == [
        "Delta",
        "Reading",
        "Gamma",
        "Alpha",
        "Beta",
    ]
    assert list(order_by_interest(groups, Interests())) == list(groups)
    assert list(order_by_interest(groups, None)) == list(groups)


async def test_local_whole_brief_orders_its_categories(db, ollama, tmp_path):
    seed_day(db)
    cfg = make_config(ollama)
    interests = interests_file(tmp_path, {"riverbank": 5})
    await write_sections(db, cfg, ValidatorRun.from_config(cfg), interests=interests)
    [call] = briefing_calls(ollama)
    headings = re.findall(r"^## (.*)$", call["body"]["prompt"], re.MULTILINE)
    assert headings == [POLITICS, CRYPTO, DEV, WORLD]


# --- 3. token budget ------------------------------------------------------------------


def test_writer_max_input_tokens_setting(monkeypatch):
    monkeypatch.delenv("WRITER_MAX_INPUT_TOKENS", raising=False)
    assert load_config().writer.max_input_tokens == 12000
    monkeypatch.setenv("WRITER_MAX_INPUT_TOKENS", "3000")
    assert load_config().writer.max_input_tokens == 3000


def test_default_request_bodies_are_byte_identical_to_develop():
    got = json.dumps(record_bodies(), indent=1, sort_keys=True) + "\n"
    assert got == GOLDEN.read_text()


async def _trio_baseline(tmp_path: Path, run) -> tuple[list[int], int]:
    """Order and size of the trio's request with the defaults (a separate database)."""
    database = Database(tmp_path / "baseline.db")
    database.connect()
    try:
        return await run(database)
    finally:
        database.close()


async def test_claude_section_over_budget_drops_lowest_interest(db, credentials, tmp_path, caplog):
    async def baseline(database):
        seed_trio(database)
        with StubOllama() as o, StubClaude() as c:
            await write_claude_day(database, make_config(o, c))
            [req] = section_requests(c, WORLD)
            return article_ids(content(req)), claude_tokens(req)

    order, size = await _trio_baseline(tmp_path, baseline)
    assert order == [23, 22, 21]  # Zephyr first in today's order

    seed_trio(db)
    interests = interests_file(tmp_path, TRIO_INTERESTS)
    with StubOllama() as o, StubClaude() as c:
        # The reply also cites the left-out article: validation must not know it.
        c.reply(WORLD, f"{good_chunks(21, 2)} {good_chunks(22, 2)} {good_chunks(23, 1)}")
        cfg = make_config(o, c, writer={"max_input_tokens": size - 1})
        caplog.set_level(logging.WARNING)
        segments = await write_claude_day(db, cfg, interests=interests)
        [req] = section_requests(c, WORLD)

    assert claude_tokens(req) <= size - 1
    assert article_ids(content(req)) == [22, 21]  # Zephyr (no interest) left out
    [warning] = budget_warnings(caplog)
    assert repr(WORLD) in warning and "dropped 1 of 3" in warning
    world = next(s for s in segments if s["topic"] == WORLD)
    assert world["source_article_ids"] == [21, 22]
    # Left out of the request only: still on the page.
    assert "Zephyr ferry route reopens" in render(db, segments)


async def test_ties_drop_the_last_in_todays_order(db, credentials, tmp_path):
    seed_trio(db)
    with StubOllama() as o, StubClaude() as c:
        await write_claude_day(db, make_config(o, c))
        [req] = section_requests(c, WORLD)
    size = claude_tokens(req)
    db.conn.execute("DELETE FROM daily_briefings")
    db.conn.commit()
    with StubOllama() as o, StubClaude() as c:
        await write_claude_day(db, make_config(o, c, writer={"max_input_tokens": size - 1}))
        [req] = section_requests(c, WORLD)
    assert article_ids(content(req)) == [23, 22]  # 21 was last


async def test_story_over_budget_returns_the_dropped_article_to_its_section(
    db, credentials, tmp_path, caplog
):
    async def baseline(database):
        seed_trio(database, STRIKE)
        with StubOllama() as o, StubClaude() as c:
            await write_claude_day(database, make_config(o, c))
            [req] = story_requests(c)
            return sorted(article_ids(content(req))), claude_tokens(req)

    ids, size = await _trio_baseline(tmp_path, baseline)
    assert ids == [21, 22, 23]

    seed_trio(db, STRIKE)
    with StubOllama() as o, StubClaude() as c:
        cfg = make_config(o, c, writer={"max_input_tokens": size - 1})
        caplog.set_level(logging.WARNING)
        segments = await write_claude_day(
            db, cfg, interests=interests_file(tmp_path, TRIO_INTERESTS)
        )
        [story_req] = story_requests(c)
        [world_req] = section_requests(c, WORLD)

    assert claude_tokens(story_req) <= size - 1
    assert sorted(article_ids(content(story_req))) == [21, 22]
    assert article_ids(content(world_req)) == [23]  # back to its section
    [story] = [s for s in segments if s.get("kind") == "story"]
    assert story["source_article_ids"] == [21, 22]
    assert sorted(s["id"] for s in story["sources"]) == [21, 22]
    world = next(s for s in segments if s.get("topic") == WORLD)
    assert world["source_article_ids"] == [23]
    [warning] = budget_warnings(caplog)
    assert "Story" in warning and repr(WORLD) in warning and "dropped 1 of 3" in warning


async def test_local_section_over_budget(db, credentials, tmp_path, caplog):
    def local_calls(o):
        return [c for c in briefing_calls(o)]

    async def baseline(database):
        seed_trio(database)
        with StubOllama() as o, StubClaude() as c:
            c.reply(WORLD, Reply(status=500))
            await write_claude_day(database, make_config(o, c))
            [call] = local_calls(o)
            return prompt_ids(call), ollama_tokens(call)

    order, size = await _trio_baseline(tmp_path, baseline)
    assert order == [23, 22, 21]

    seed_trio(db)
    with StubOllama() as o, StubClaude() as c:
        c.reply(WORLD, Reply(status=500))
        cfg = make_config(o, c, ollama_opts={"briefing_num_ctx": BRIEFING_NUM_PREDICT + size - 1})
        caplog.set_level(logging.WARNING)
        await write_claude_day(db, cfg, interests=interests_file(tmp_path, TRIO_INTERESTS))
        [call] = local_calls(o)

    assert ollama_tokens(call) <= size - 1
    assert prompt_ids(call) == [22, 21]
    [warning] = budget_warnings(caplog)
    assert repr(WORLD) in warning and "dropped 1 of 3" in warning


async def test_whole_brief_local_over_budget(db, tmp_path, caplog):
    async def baseline(database):
        seed_trio(database)
        with StubOllama() as o:
            cfg = make_config(o)
            await write_sections(database, cfg, ValidatorRun.from_config(cfg))
            [call] = briefing_calls(o)
            return prompt_ids(call), ollama_tokens(call)

    order, size = await _trio_baseline(tmp_path, baseline)
    assert order == [23, 22, 21]

    seed_trio(db)
    with StubOllama() as o:
        cfg = make_config(o, ollama_opts={"briefing_num_ctx": BRIEFING_NUM_PREDICT + size - 1})
        caplog.set_level(logging.WARNING)
        await write_sections(
            db,
            cfg,
            ValidatorRun.from_config(cfg),
            interests=interests_file(tmp_path, TRIO_INTERESTS),
        )
        [call] = briefing_calls(o)

    assert ollama_tokens(call) <= size - 1
    assert prompt_ids(call) == [22, 21]
    [warning] = budget_warnings(caplog)
    assert "Whole brief" in warning and "dropped 1 of 3" in warning


async def test_bakeoff_uses_the_smaller_budget(db, tmp_path, caplog):
    async def baseline(database):
        seed_trio(database)
        with StubOllama() as o:
            await run_bakeoff(database, make_config(o), MODEL, today())
            [call] = o.generate_calls
            return prompt_ids(call), ollama_tokens(call)

    order, size = await _trio_baseline(tmp_path, baseline)
    assert order == [23, 22, 21]

    seed_trio(db)
    with StubOllama() as o:
        o.section_reply(WORLD, f"{good_chunks(21)} {good_chunks(23)}")
        # The Claude budget is the smaller one here.
        cfg = make_config(o)
        cfg.writer.max_input_tokens = size - 1
        caplog.set_level(logging.WARNING)
        report = await run_bakeoff(
            db, cfg, MODEL, today(), interests_file(tmp_path, TRIO_INTERESTS)
        )
        [call] = o.generate_calls
    assert ollama_tokens(call) <= size - 1
    assert prompt_ids(call) == [22, 21]
    [warning] = budget_warnings(caplog)
    assert repr(WORLD) in warning and "dropped 1 of 3" in warning
    # Scored against the articles sent: 23 is unknown, 21 is 1 of 2 covered.
    assert report["sections"][WORLD]["local"]["coverage"] == 0.5

    # And the local window when that is the smaller one.
    with StubOllama() as o:
        cfg = make_config(o)
        num_predict = cfg.writer.max_words * 3 + 300 + THINKING_HEADROOM_TOKENS
        cfg.ollama.briefing_num_ctx = num_predict + size - 1
        await run_bakeoff(db, cfg, MODEL, today())
        [call] = o.generate_calls
    assert ollama_tokens(call) <= size - 1
    assert prompt_ids(call) == [23, 22]


async def test_single_oversized_article_keeps_its_first_sentence(db, credentials, tmp_path):
    first = "Orion Corp reported 1900 widgets shipped to Lisbon."
    summary = first + " " + " ".join(f"Filler sentence number {i} runs long." for i in range(60))
    details = [f"Detail sentence {i} about the harbor crews." for i in range(40)]
    add_article(db, 19, WORLD, "Harbor crews finish", summary=summary, details=details)
    budget = 600
    with StubOllama() as o, StubClaude() as c:
        c.reply(WORLD, good_chunks(19, 1))
        cfg = make_config(o, c, writer={"max_input_tokens": budget})
        segments = await write_claude_day(db, cfg)
        [req] = section_requests(c, WORLD)

    sent = content(req)
    assert claude_tokens(req) <= budget
    assert article_ids(sent) == [19]
    assert "Details:" not in sent or sent.count("- Detail sentence") < len(details)
    what = re.search(r"^What happened: (.*)$", sent, re.MULTILINE).group(1)
    assert what.startswith(first) and what.endswith(".") and what in summary
    assert len(what) < len(summary)
    world = next(s for s in segments if s["topic"] == WORLD)
    assert world["writer"] == "claude" and world["source_article_ids"] == [19]


# --- 4. also covered by ---------------------------------------------------------------


def _chain_day(db: Database) -> None:
    # 12 duplicates 11; 13 duplicates 12 (a chain); 15 has a javascript: URL; 16 an outlet
    # name with markup. (URLs are unique in the database: same-URL is a unit test below.)
    add_article(db, 12, WORLD, "Dredging begins", source="Port Ledger", duplicate_of=11)
    add_article(db, 13, WORLD, "Dredgers arrive", source="Bay Herald", duplicate_of=12)
    add_article(
        db,
        15,
        WORLD,
        "Dredging link",
        source="Bad Link",
        url="javascript:alert(1)",
        duplicate_of=11,
    )
    add_article(
        db,
        16,
        WORLD,
        "Dredging noted",
        source="<script>alert(2)</script>",
        url="https://evil.example.test/a",
        duplicate_of=13,
    )
    # Inserted last, so it is first in today's order: the brief keeps (and cites) it.
    add_article(db, 11, WORLD, "Harbor dredging starts", source="Vela Courier")


async def test_sources_list_duplicates_through_chains(db, ollama, claude, credentials):
    _chain_day(db)
    segments = await write_claude_day(db, make_config(ollama, claude))
    [req] = section_requests(claude, WORLD)
    assert article_ids(content(req)) == [11]  # duplicates never reach the writer

    html = render(db, segments)
    [world] = [s for s in cited_json(html) if s["topic"] == WORLD]
    [source] = world["sources"]
    assert source["id"] == 11
    assert sorted(source["also"], key=lambda d: d["url"]) == [
        {"source": "<script>alert(2)</script>", "url": "https://evil.example.test/a"},
        {"source": "Port Ledger", "url": "https://news.example.test/story-12"},
        {"source": "Bay Herald", "url": "https://news.example.test/story-13"},
    ]  # javascript: (15) skipped
    assert "<script>alert(2)" not in html  # escaped in the JSON and the headline list
    assert "javascript:alert(1)" not in html.split('id="cited-data">')[1].split("</script>")[0]
    assert 'href="javascript:' not in html  # the headline list's links too
    # The source list shows the duplicates as escaped text with http(s) hrefs only.
    also = html[html.index('<p class="also">Also covered by: ') :].split("</p>", 1)[0]
    assert 'href="https://news.example.test/story-12"' in also and "Port Ledger" in also
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in also and "javascript" not in also


def test_cited_same_url_and_non_http_duplicates_are_skipped():
    articles = {
        "1": {"id": 1, "title": "A", "source": "Vela Courier", "url": "https://a.test/1"},
        "2": {"id": 2, "title": "B", "source": "Port Ledger", "url": "https://a.test/2"},
    }
    duplicates = {
        "1": [
            {"id": 2, "source": "Port Ledger", "url": "https://a.test/2"},  # cited below
            {"id": 3, "source": "Bay Herald", "url": "https://a.test/3"},
            {"id": 4, "source": "Wire Copy", "url": "https://a.test/1"},  # its own URL
            {"id": 5, "source": "Bay Herald", "url": "https://a.test/3"},  # a repeat
            {"id": 6, "source": "Bad Link", "url": "data:text/html,x"},
        ],
        "2": [{"id": 1, "source": "Vela Courier", "url": "https://a.test/1"}],
    }
    segment = {"topic": WORLD, "cited_text": "One. [[1]] Two. [[2]]", "source_article_ids": [1, 2]}
    [section] = build_cited_sections([segment], articles, duplicates=duplicates)
    first, second = section["sources"]
    assert first["also"] == [{"source": "Bay Herald", "url": "https://a.test/3"}]
    assert "also" not in second


def test_old_stored_briefings_render_as_before(db):
    add_article(db, 1, WORLD, "Harbor dredging starts")
    add_article(db, 2, WORLD, "Dredging begins", duplicate_of=1)
    segment = {"topic": WORLD, "cited_text": "One. [[1]]", "source_article_ids": [1]}
    articles = {"1": {"id": 1, "title": "A", "source": "S", "url": "https://a.test/1"}}
    # Without duplicates (or titles) the sections are exactly the old shape.
    assert build_cited_sections([segment], articles) == build_cited_sections(
        [segment], articles, titles={}, duplicates={}
    )
    assert "also" not in build_cited_sections([segment], articles)[0]["sources"][0]
    # Old-shape segments (no cited_text) give no cited sections and no links.
    html = render(db, [{"topic": WORLD, "text": "Old.", "source_article_ids": [1]}])
    assert cited_json(html) == []
    assert segment_json(html) == [{"topic": WORLD, "text": "Old.", "source_article_ids": [1]}]


async def test_fixed_order_follows_the_section_list(db, ollama, claude, credentials, tmp_path):
    import dataclasses

    seed_day(db)
    cfg = dataclasses.replace(make_config(ollama, claude), section_order="fixed")
    interests = interests_file(tmp_path, {"riverbank": 5})  # would move World first
    segments = await write_claude_day(db, cfg, interests=interests)
    listed = load_sections().display_order()
    topics = [t for _, t in _order(segments)]
    assert topics == sorted(topics, key=listed.index)


def test_section_order_setting(monkeypatch):
    monkeypatch.delenv("SECTION_ORDER", raising=False)
    assert load_config().section_order == "fixed"
    monkeypatch.setenv("SECTION_ORDER", "interest")
    assert load_config().section_order == "interest"
