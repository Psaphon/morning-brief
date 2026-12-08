"""story-threads: persistent ongoing stories with a background and a daily update.

Ollama and the Claude API are HTTP stubs on 127.0.0.1 (``stub_ollama`` / ``stub_claude``),
so the real matching, request, validation, spend-guard, ``write_sections`` and
``render_dashboard`` code runs unmodified. All names and places are fictional.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest
from click.testing import CliRunner

from src.config import Config, OllamaConfig, StoryConfig, WriterConfig, load_config
from src.db import Database
from src.processors.freshness import is_fresh
from src.processors.lanes import load_sections
from src.publishers.html import build_cited_sections, render_dashboard
from src.publishers.terminal import render_terminal
from src.stories import store
from src.stories.match import (
    StoryMatcher,
    prepare_stories,
    shortlist,
    stale_story_matches,
)
from src.stories.store import StoryRun
from src.stories.writer import (
    BACKGROUND_MAX_WORDS,
    check_background,
    check_title,
    parse_story_reply,
)
from src.summarizers.claude_writer import WriterRun
from src.summarizers.local import EXTRACTION_PROMPT
from src.summarizers.schema import EXTRACTION_SCHEMA, parse_extraction
from src.summarizers.writer import write_sections
from src.validators.grounding import ValidatorRun
from tests.stub_claude import Reply, StubClaude, article_ids, story_text
from tests.stub_ollama import STORY_CONFIRM_MARKER, StubOllama

FAKE_KEY = "sk-test-NOT-A-REAL-KEY-456"
TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")
WORLD, POLITICS, DEV = "World News", "US Politics", "Software Dev / DevOps / AI / ML"

STRIKE = ["Example Bay bridge", "harbor strike", "Port Vela"]
TRIAL = ["Corvin trial", "Judge Amsel", "Northgate court"]
BILL = ["Riverbank bill", "Senator Ostrova", "water rights"]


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
    directory = tmp_path / "creds"
    directory.mkdir()
    (directory / "anthropic_api_key").write_text(FAKE_KEY, encoding="utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(directory))
    return directory


def add_article(
    db: Database,
    n: int,
    *,
    category: str = WORLD,
    source: str | None = None,
    keys=(),
    title: str | None = None,
) -> None:
    """Article *n* fetched now, with an extraction grounded for ``stub_claude``."""
    db.conn.execute(
        "INSERT INTO articles (id, url, url_hash, title, source, category, fetched_at, "
        "full_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            n,
            f"https://news.example.test/story-{n}",
            f"h{n}",
            title or f"Harbor report {n}",
            source or f"Source {n}",
            category,
            datetime.now(timezone.utc).isoformat(),
            "Body text. " * 50,
        ),
    )
    db.conn.commit()
    db.save_extraction(
        n,
        {
            "what_happened": f"Orion Corp reported {n}00 widgets shipped to Lisbon.",
            "details": [],
            "entities": [],
            "numbers": [],
            "event_date": None,
            "status": "ongoing",
            "is_roundup": False,
            "topic_keys": list(keys),
        },
        "m",
    )


def delete_articles(db: Database) -> None:
    """What retention does after 2 days."""
    db.conn.execute("DELETE FROM extractions")
    db.conn.execute("DELETE FROM articles")
    db.conn.commit()


def config(ollama: StubOllama | None = None, claude: StubClaude | None = None, **stories) -> Config:
    writer = WriterConfig()
    if claude is not None:
        writer = WriterConfig(
            mode="claude", api_url=claude.url, price_in_per_mtok=3.0, price_out_per_mtok=15.0
        )
    host = ollama.url if ollama else "http://127.0.0.1:1"
    return Config(ollama=OllamaConfig(host=host), writer=writer, stories=StoryConfig(**stories))


async def prepare(db, cfg: Config, today: str = TODAY):
    run = StoryRun()
    matcher = StoryMatcher.load(db, cfg)
    plan = await prepare_stories(db, cfg, matcher, load_sections(), today, run)
    return plan, run, matcher


async def write(db, cfg: Config, plan, story_run: StoryRun | None = None):
    run = WriterRun()
    story_run = story_run or StoryRun()
    await write_sections(db, cfg, ValidatorRun.from_config(cfg), run, plan, story_run)
    return db.get_briefing(TODAY)["segment_map"], run, story_run


def confirm_calls(stub: StubOllama) -> int:
    return sum(STORY_CONFIRM_MARKER in c["body"]["prompt"] for c in stub.generate_calls)


def story_requests(stub: StubClaude) -> list[dict]:
    return [r for r in stub.requests if r["body"]["messages"][0]["content"].startswith("Story: ")]


def section_requests(stub: StubClaude) -> list[dict]:
    return [r for r in stub.requests if r["body"]["messages"][0]["content"].startswith("Section:")]


def request_ids(request: dict) -> list[int]:
    return article_ids(request["body"]["messages"][0]["content"])


def strike_story(db) -> None:
    """Articles 1 and 2 (two sources) start the harbor-strike story."""
    add_article(db, 1, keys=STRIKE)
    add_article(db, 2, keys=STRIKE[:2])


# --- extraction fields ----------------------------------------------------------------


def _reply(**extra) -> str:
    base = {
        "what_happened": "A thing happened.",
        "details": [],
        "entities": [],
        "numbers": [],
        "event_date": None,
        "status": "happened",
        "is_roundup": False,
    }
    return json.dumps({**base, **extra})


def test_missing_story_fields_parse_as_false_and_empty():
    parsed = parse_extraction(_reply(), 120)
    assert parsed["topic_keys"] == []


@pytest.mark.parametrize(
    "hint, keys",
    [("yes", "harbor strike"), (1, {"a": 1}), (None, [1, None, ""]), ([], 7)],
)
def test_malformed_story_fields_never_fail_an_extraction(hint, keys):
    parsed = parse_extraction(_reply(topic_keys=keys), 120)
    assert parsed["topic_keys"] == []


def test_topic_keys_are_cleaned_and_capped():
    keys = ["  Harbor   strike ", "harbor STRIKE", "Port Vela", 3, *[f"key {i}" for i in range(9)]]
    parsed = parse_extraction(_reply(topic_keys=keys), 120)
    assert parsed["topic_keys"][:2] == ["Harbor strike", "Port Vela"]
    assert len(parsed["topic_keys"]) == 6


def test_request_requires_every_field_and_the_prompt_is_narrow():
    props = EXTRACTION_SCHEMA["properties"]
    assert props["topic_keys"]["maxItems"] == 6
    # The model skips optional fields: with topic_keys optional it dropped people, claims,
    # section and kind from every reply (2026-12-08). Only ticker_sentiment may be skipped.
    assert set(props) - set(EXTRACTION_SCHEMA["required"]) == {"ticker_sentiment"}
    assert "not its subject" in EXTRACTION_PROMPT and '"politics", "AI"' in EXTRACTION_PROMPT


def test_old_and_post_extractions_read_as_no_story_fields(db):
    add_article(db, 1)
    db.save_extraction(1, json.loads(_reply()) | {"what_happened": "x"}, "post")
    assert db.get_extraction_story_fields([1]) == {1: {"topic_keys": []}}


# --- storage --------------------------------------------------------------------------


def test_tables_exist_with_the_listed_columns(db):
    cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(stories)")}
    assert {"slug", "title", "section", "background", "started", "last_update"} <= cols
    assert {"status", "pinned"} <= cols
    item_cols = {r["name"] for r in db.conn.execute("PRAGMA table_info(story_items)")}
    assert {"story", "article", "date", "title", "url", "source"} <= item_cols


def test_existing_database_without_the_tables_upgrades_in_place(tmp_path):
    path = tmp_path / "old.db"
    database = Database(path)
    database.connect()
    add_article(database, 1)
    database.conn.executescript("DROP TABLE story_items; DROP TABLE stories;")
    database.close()

    with sqlite3.connect(path) as raw:
        tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master")}
    assert "stories" not in tables

    upgraded = Database(path)
    upgraded.connect()
    assert upgraded.get_todays_articles()[0]["id"] == 1  # existing data kept
    store.create_story(upgraded, title="Harbor strike", section="world-news", keys=[], today=TODAY)
    assert [s.slug for s in store.list_stories(upgraded)] == ["harbor-strike"]
    upgraded.close()


def test_story_outlives_article_retention(db):
    strike_story(db)
    story = store.create_story(
        db, title="Harbor strike", section="world-news", keys=STRIKE, today=TODAY
    )
    for n in (1, 2):
        article = db.get_todays_articles()[n - 1]
        store.add_item(db, story, article, TODAY)
    delete_articles(db)
    db.cleanup_old_articles()

    listed = store.list_stories(db)
    assert listed[0].items == 2
    titles = [i["title"] for i in store.items(db, story.id)]
    assert sorted(titles) == ["Harbor report 1", "Harbor report 2"]


def test_an_article_is_filed_once(db):
    strike_story(db)
    article = db.get_todays_articles()[0]
    a = store.create_story(db, title="A", section="world-news", keys=[], today=TODAY)
    b = store.create_story(db, title="B", section="world-news", keys=[], today=TODAY)
    assert store.add_item(db, a, article, TODAY) is True
    assert store.add_item(db, a, article, TODAY) is False
    assert store.add_item(db, b, article, TODAY) is False


# --- matching -------------------------------------------------------------------------


async def test_two_day_run_day_two_article_joins_day_one_story(db, ollama):
    cfg = config(ollama)
    day1, day2 = "2026-03-01", "2026-03-02"
    strike_story(db)
    add_article(db, 3, keys=["Glenmoor festival", "lantern parade"])  # unrelated
    plan, run, _ = await prepare(db, cfg, day1)
    assert run.new == 1
    [story] = store.list_stories(db)
    assert story.section == "world-news" and story.started == day1
    assert sorted(plan.stories[story.id].items_today) == [1, 2]
    assert confirm_calls(ollama) == 0  # creation asks about the group instead

    delete_articles(db)  # day-1 articles are gone by day 2 (retention)
    add_article(
        db, 4, keys=["harbor strike", "example bay  BRIDGE", "dock workers"], source="Source X"
    )
    plan, run, _ = await prepare(db, cfg, day2)

    assert run.new == 0
    assert plan.stories[story.id].items_today == [4]
    assert confirm_calls(ollama) == 1
    assert sorted(i["article"] for i in store.items(db, story.id)) == [1, 2, 4]
    assert store.get_story(db, story.slug).last_update == day2
    assert store.get_story(db, story.slug).day(day2) == 2


async def test_one_shared_word_does_not_match(db, ollama):
    cfg = config(ollama)
    add_article(db, 1, keys=["Vela", "harbor strike"])
    add_article(db, 2, keys=["Vela", "harbor strike"])
    await prepare(db, cfg, "2026-03-01")
    delete_articles(db)
    add_article(db, 5, keys=["Vela", "lantern parade"])
    plan, _, _ = await prepare(db, cfg, "2026-03-02")
    assert plan.stories == {}
    assert confirm_calls(ollama) == 0


def test_shortlist_is_case_and_space_insensitive():
    story = store.Story(1, "s", "S", "world-news", STRIKE, "", TODAY, TODAY, "active", False, TODAY)
    assert shortlist(["HARBOR", "politics"], [story]) == []
    assert shortlist(["HARBOR  strike", "port vela "], [story]) == [(story, 2)]


async def test_single_shared_generic_key_never_creates_a_story(db, ollama):
    add_article(db, 1, keys=["politics", "Corvin trial"])
    add_article(db, 2, keys=["politics", "lantern parade"])
    _, run, _ = await prepare(db, config(ollama))
    assert run.new == 0 and store.list_stories(db) == []


@pytest.mark.parametrize(
    "case",
    ["same source", "model says no", "one article", "section not configured"],
)
async def test_new_story_needs_two_sources_a_model_yes_and_a_story_section(db, ollama, case):
    first = {"keys": STRIKE}
    second = {"keys": STRIKE[:2]}
    if case == "model says no":
        ollama.set_story_group({"same_event": True, "more_coming": False})
    if case == "same source":
        first["source"] = second["source"] = "One Wire"
    if case == "section not configured":
        first["category"] = second["category"] = DEV
    add_article(db, 1, **first)
    if case != "one article":
        add_article(db, 2, **second)
    _, run, _ = await prepare(db, config(ollama))
    assert run.new == 0


async def test_new_story_keeps_every_outlets_keys_so_one_phrase_shortlists(db, ollama):
    add_article(db, 1, keys=["Harbor strike", "Port Vela", "dock union"])
    add_article(db, 2, keys=["Harbor strike", "Port Vela", "crane drivers"])
    await prepare(db, config(ollama))
    (story,) = store.list_stories(db)
    assert story.keys[:2] == ["Harbor strike", "Port Vela"]
    assert {"dock union", "crane drivers"} <= set(story.keys)
    assert shortlist(["crane drivers"], [story])  # one specific phrase: ask the model
    single = replace(story, keys=["Vela", "strike"])
    assert not shortlist(["Vela"], [single])  # one shared word: never


async def test_rejected_group_is_checked_once(db, ollama):
    for n in (1, 2, 3):
        add_article(db, n, keys=STRIKE)
    ollama.set_story_group({"same_event": False, "more_coming": True})
    _, run, matcher = await prepare(db, config(ollama))
    assert run.new == 0 and matcher.confirms == 1


async def test_new_stories_per_day_are_capped(db, ollama):
    for base, keys in ((1, STRIKE), (3, TRIAL), (5, BILL)):
        add_article(db, base, keys=keys)
        add_article(db, base + 1, keys=keys)
    _, run, _ = await prepare(db, config(ollama))
    assert run.new == 2
    assert len(store.list_stories(db)) == 2

    _, run, _ = await prepare(db, config(ollama, new_per_day=3))
    assert run.new == 1  # today's two count toward the cap of three


async def test_configured_sections_accept_the_world_alias(db, ollama):
    add_article(db, 1, keys=STRIKE)
    add_article(db, 2, keys=STRIKE)
    _, run, _ = await prepare(db, config(ollama, sections=("world",)))
    assert run.new == 1


async def test_confirm_no_leaves_the_article_unmatched(db, ollama):
    strike_story(db)
    await prepare(db, config(ollama), "2026-03-01")
    delete_articles(db)
    add_article(db, 4, keys=STRIKE)
    ollama.set_story_confirm(False)
    plan, _, _ = await prepare(db, config(ollama), "2026-03-02")
    assert plan.stories == {} and confirm_calls(ollama) == 1


async def test_ollama_down_means_no_match_and_no_crash(db, ollama, caplog):
    strike_story(db)
    await prepare(db, config(ollama), "2026-03-01")
    delete_articles(db)
    add_article(db, 4, keys=STRIKE)
    with caplog.at_level(logging.WARNING):
        plan, _, _ = await prepare(db, config(None), "2026-03-02")  # nothing listening
    assert plan.stories == {}
    assert "treating as no" in caplog.text


async def test_garbage_confirm_reply_is_no(db, ollama):
    strike_story(db)
    await prepare(db, config(ollama), "2026-03-01")
    delete_articles(db)
    add_article(db, 4, keys=STRIKE)
    ollama.set_story_confirm(lambda prompt: "not json")
    plan, _, _ = await prepare(db, config(ollama), "2026-03-02")
    assert plan.stories == {}


async def test_confirm_calls_are_capped_per_run(db, ollama):
    strike_story(db)
    await prepare(db, config(ollama), "2026-03-01")
    delete_articles(db)
    for n in (4, 5, 6):
        add_article(db, n, keys=STRIKE)
    plan, _, matcher = await prepare(db, config(ollama, max_confirms=2), "2026-03-02")
    assert confirm_calls(ollama) == 2 and matcher.confirms == 2
    assert len(next(iter(plan.stories.values())).items_today) == 2


async def test_first_update_names_a_new_story(db, ollama, claude, credentials):
    def titled(title: str) -> Reply:
        return Reply(json.dumps({**json.loads(story_text("[1] x\n[2] y")), "title": title}))

    strike_story(db)
    cfg = config(ollama, claude)
    plan, _, _ = await prepare(db, cfg)
    slug = next(iter(plan.stories.values())).slug
    claude.reply(slug, titled("Widgets shipped to Lisbon"))
    segments, _, _ = await write(db, cfg, plan)
    assert [s["title"] for s in segments if s.get("kind") == "story"] == [
        "Widgets shipped to Lisbon"
    ]
    assert store.get_story(db, slug).title == "Widgets shipped to Lisbon"


@pytest.mark.parametrize("title", ["", "Zorvia Holdings paid 987", "one two three " * 4])
def test_ungrounded_or_long_title_is_rejected(title):
    article = {"id": 1, "title": "Harbor strike", "summary": "Dockers stopped work.", "source": "X"}
    assert not check_title(title, [article], None)
    assert check_title("Harbor strike", [article], None)


def test_story_config_defaults_and_env(monkeypatch):
    assert load_config().stories == StoryConfig()
    cfg = StoryConfig()
    assert cfg.enabled and cfg.sections == ("world-news", "us-politics", "crypto")
    assert (cfg.new_per_day, cfg.max_calls, cfg.dormant_days) == (2, 5, 10)
    assert (cfg.close_days, cfg.max_confirms) == (60, 20)
    monkeypatch.setenv("STORY_THREADS_ENABLED", "false")
    monkeypatch.setenv("STORY_SECTIONS", "crypto, world-news")
    monkeypatch.setenv("STORY_MAX_CALLS", "1")
    monkeypatch.setenv("STORY_NEW_PER_DAY", "not a number")
    stories = load_config().stories
    assert stories.enabled is False and stories.sections == ("crypto", "world-news")
    assert stories.max_calls == 1 and stories.new_per_day == 2


# --- lifecycle ------------------------------------------------------------------------


def _story(db, title: str, today: str = "2026-01-01"):
    return store.create_story(db, title=title, section="world-news", keys=STRIKE, today=today)


def test_lifecycle_dormant_after_quiet_days_then_closed(db):
    _story(db, "Harbor strike")
    assert store.update_lifecycle(db, "2026-01-10", 10, 60) == {"dormant": 0, "closed": 0}
    assert store.update_lifecycle(db, "2026-01-11", 10, 60) == {"dormant": 1, "closed": 0}
    assert store.get_story(db, "harbor-strike").status == "dormant"
    # Idempotent: the same day again changes nothing.
    assert store.update_lifecycle(db, "2026-01-11", 10, 60) == {"dormant": 0, "closed": 0}
    assert store.update_lifecycle(db, "2026-03-11", 10, 60)["closed"] == 0  # 59 days dormant
    assert store.update_lifecycle(db, "2026-03-12", 10, 60)["closed"] == 1  # 60 days dormant
    assert store.get_story(db, "harbor-strike").status == "closed"


def test_pinned_story_never_goes_dormant_or_closes(db):
    _story(db, "Corvin trial")
    assert store.pin(db, "corvin-trial", "2026-01-01")
    store.update_lifecycle(db, "2027-06-01", 10, 60)
    assert store.get_story(db, "corvin-trial").status == "active"


def test_new_item_reactivates_dormant_but_closed_stays_closed(db):
    strike_story(db)
    articles = db.get_todays_articles()
    dormant, closed = _story(db, "Harbor strike"), _story(db, "Riverbank bill")
    store.update_lifecycle(db, "2026-01-20", 10, 60)
    store.close(db, "riverbank-bill", "2026-01-20")
    dormant, closed = store.get_story(db, dormant.slug), store.get_story(db, closed.slug)
    assert dormant.status == "dormant"

    assert store.add_item(db, dormant, articles[0], "2026-01-21") is True
    assert store.get_story(db, dormant.slug).status == "active"
    assert store.add_item(db, closed, articles[1], "2026-01-21") is False
    assert store.get_story(db, closed.slug).status == "closed"


async def test_match_reactivates_a_dormant_story(db, ollama):
    strike_story(db)
    await prepare(db, config(ollama), "2026-03-01")
    delete_articles(db)
    add_article(db, 4, keys=STRIKE)
    plan, run, _ = await prepare(db, config(ollama), "2026-03-20")  # dormant by then
    [story] = store.list_stories(db)
    assert story.status == "active" and story.last_update == "2026-03-20"
    assert plan.stories[story.id].items_today == [4] and run.active == 1


async def test_freshness_hook_keeps_stale_facts_of_active_stories_only(db, ollama):
    stale = {"event_date": "2025-01-01"}
    candidate = {"id": 9, "title": "t", "summary": "s", "topic_keys": STRIKE}

    # No active story: no model call, the stale fact is dropped as before.
    matcher = StoryMatcher.load(db, config(ollama))
    ids = await stale_story_matches(matcher, [{**candidate, "_section": "world-news"}])
    assert ids == set() and ollama.generate_calls == []
    assert not is_fresh(stale, candidate, freshness_days=4, active_story=lambda a: a["id"] in ids)

    _story(db, "Harbor strike", today=TODAY)
    matcher = StoryMatcher.load(db, config(ollama))
    ids = await stale_story_matches(matcher, [{**candidate, "_section": "world-news"}])
    assert ids == {9}
    assert is_fresh(stale, candidate, freshness_days=4, active_story=lambda a: a["id"] in ids)
    assert is_fresh({"event_date": TODAY}, candidate, freshness_days=4, active_story=pytest.fail)

    store.update_lifecycle(db, "2099-01-01", 10, 60)  # now dormant: not an active story
    matcher = StoryMatcher.load(db, config(ollama))
    assert await stale_story_matches(matcher, [{**candidate, "_section": "world-news"}]) == set()


# --- writer ---------------------------------------------------------------------------


def _ids_by_segment(segments: list[dict]) -> list[set[int]]:
    return [set(s["source_article_ids"]) for s in segments]


async def test_story_written_before_its_section_without_duplicates(db, ollama, claude, credentials):
    cfg = config(ollama, claude)
    strike_story(db)
    add_article(db, 3)  # world news, not in the story
    add_article(db, 4, category=POLITICS)
    plan, _, _ = await prepare(db, cfg)

    segments, run, story_run = await write(db, cfg, plan)

    # Sections keep their order; the story sits directly before its section's segment.
    assert [(s.get("kind"), s["topic"]) for s in segments] == [
        (None, POLITICS),
        ("story", "Example Bay bridge · harbor strike"),
        (None, WORLD),
    ]
    story = segments[1]
    assert story["slug"] == "example-bay-bridge-harbor-strike"
    assert story["title"] == "Example Bay bridge · harbor strike"
    assert story["category"] == WORLD and story["day"] == 1
    assert re.fullmatch(
        r"Orion Corp reported [12]00 widgets shipped to Lisbon\.", story["background"]
    )
    assert story["source_article_ids"] == [1, 2]
    assert segments[2]["source_article_ids"] == [3]

    [story_call] = story_requests(claude)
    assert sorted(request_ids(story_call)) == [1, 2]
    world_call = next(r for r in section_requests(claude) if "World News" in str(r["body"]))
    assert request_ids(world_call) == [3]  # story articles left the section input
    # No fact twice: each article is cited by exactly one segment.
    cited = [i for ids in _ids_by_segment(segments) for i in ids]
    assert sorted(cited) == [1, 2, 3, 4]
    assert story_run.metadata() == {"active": 0, "new": 0, "written": 1, "fallback": 0}
    assert run.claude == 2
    saved = store.get_story(db, story["slug"])
    assert saved.background == story["background"]


async def test_story_calls_are_capped_and_the_rest_fall_back(db, ollama, claude, credentials):
    cfg = config(ollama, claude, max_calls=1)
    strike_story(db)
    add_article(db, 3, keys=TRIAL)
    add_article(db, 4, keys=TRIAL)
    add_article(db, 5, keys=TRIAL[:2])  # the trial story has more items today: it goes first
    plan, _, _ = await prepare(db, cfg)

    segments, _, story_run = await write(db, cfg, plan)

    assert len(story_requests(claude)) == 1  # the stub records the call count
    [story] = [s for s in segments if s.get("kind") == "story"]
    assert story["source_article_ids"] == [3, 4, 5]
    assert story_run.written == 1 and story_run.fallback == 1
    world = next(s for s in segments if s.get("topic") == WORLD)
    assert world["source_article_ids"] == [1, 2]  # the capped story's articles


async def test_pinned_story_is_written_first(db, ollama, claude, credentials):
    cfg = config(ollama, claude, max_calls=1)
    strike_story(db)
    for n in (3, 4, 5):
        add_article(db, n, keys=TRIAL)
    await prepare(db, cfg, "2026-03-01")
    store.pin(db, "example-bay-bridge-harbor-strike", TODAY)
    db.conn.execute("DELETE FROM story_items")
    db.conn.commit()
    plan, _, _ = await prepare(db, cfg)

    await write(db, cfg, plan)
    [call] = story_requests(claude)
    assert call["body"]["messages"][0]["content"].startswith("Story: example-bay-bridge")


@pytest.mark.parametrize(
    "reply",
    [
        Reply(status=500),
        Reply("not json at all"),
        Reply(json.dumps({"today": "Uncited sentence with no marker.", "background": ""})),
    ],
    ids=["http-500", "not-json", "today-fails-validation"],
)
async def test_failed_story_returns_its_articles_to_the_section(
    db, ollama, claude, credentials, reply
):
    cfg = config(ollama, claude)
    strike_story(db)
    add_article(db, 3)
    plan, _, _ = await prepare(db, cfg)
    claude.reply("example-bay-bridge-harbor-strike", reply)

    segments, _, story_run = await write(db, cfg, plan)

    assert all(s.get("kind") != "story" for s in segments)
    assert story_run.fallback == 1 and story_run.written == 0
    world_call = next(r for r in section_requests(claude) if "World News" in str(r["body"]))
    assert sorted(request_ids(world_call)) == [1, 2, 3]  # nothing lost
    assert store.get_story(db, "example-bay-bridge-harbor-strike").background == ""


async def test_spend_cap_sends_the_story_back_to_the_section(db, ollama, claude, credentials):
    cfg = config(ollama, claude)
    strike_story(db)
    plan, _, _ = await prepare(db, cfg)
    db.record_api_usage("m", 1, 1, cfg.writer.monthly_cap_usd)

    segments, _, story_run = await write(db, cfg, plan)

    assert claude.requests == []
    assert story_run.fallback == 1
    assert segments[0].get("kind") is None and segments[0]["source_article_ids"] == [1, 2]


async def test_section_with_only_story_articles_makes_no_section_call(
    db, ollama, claude, credentials
):
    cfg = config(ollama, claude)
    strike_story(db)
    add_article(db, 4, category=POLITICS)
    plan, _, _ = await prepare(db, cfg)

    segments, run, _ = await write(db, cfg, plan)

    assert [s.get("kind") for s in segments] == [None, "story"]
    assert segments[0]["topic"] == POLITICS and segments[1]["category"] == WORLD
    assert not any("World News" in str(r["body"]) for r in section_requests(claude))
    assert run.sections == 1


async def test_drifting_background_is_rejected_and_the_previous_kept(
    db, ollama, claude, credentials
):
    cfg = config(ollama, claude)
    strike_story(db)
    plan, _, _ = await prepare(db, cfg)
    previous = "Orion Corp reported 200 widgets shipped to Lisbon."
    store.set_background(db, next(iter(plan.stories)), previous)
    plan, _, _ = await prepare(db, cfg)
    drift = f"{previous} Zorvia Holdings bought the harbor for $987 million."
    claude.reply(
        "example-bay-bridge-harbor-strike",
        Reply(story_text("[1] x\n[2] y", background=drift)),
    )

    segments, _, story_run = await write(db, cfg, plan)

    assert story_run.written == 1  # today's update is still written
    assert segments[-1]["kind"] == "story" and segments[-1]["background"] == previous
    assert store.get_story(db, "example-bay-bridge-harbor-strike").background == previous


def test_check_background_rules():
    article = {
        "id": 1,
        "title": "Harbor report 1",
        "source": "Source 1",
        "summary": "Orion Corp reported 100 widgets shipped to Lisbon.",
        "details": [],
    }
    previous = "Delta Labs opened the Port Vela depot."
    ok = "Delta Labs opened the Port Vela depot. Orion Corp reported 100 widgets shipped to Lisbon."
    assert check_background(ok, previous, [article], ValidatorRun()) == ok
    assert check_background(ok + " [[1]]", previous, [article], ValidatorRun()) == ok
    assert check_background("Zorvia Holdings paid $987 million.", previous, [article], None) is None
    long = " ".join(["Orion Corp reported 100 widgets shipped to Lisbon."] * 20)
    assert len(long.split()) > BACKGROUND_MAX_WORDS
    assert check_background(long, previous, [article], ValidatorRun()) is None
    assert check_background("", previous, [article], ValidatorRun()) is None


def test_parse_story_reply():
    assert parse_story_reply('```json\n{"today": "A [[1]]", "background": "B"}\n```') == (
        "A [[1]]",
        "B",
    )
    assert parse_story_reply('{"today": "A [[1]]"}') == ("A [[1]]", "")
    assert parse_story_reply('{"today": ""}') is None
    assert parse_story_reply("[1, 2]") is None
    assert parse_story_reply("nothing") is None


async def test_new_story_with_failed_background_stores_empty(db, ollama, claude, credentials):
    cfg = config(ollama, claude)
    strike_story(db)
    plan, _, _ = await prepare(db, cfg)
    claude.reply(
        "example-bay-bridge-harbor-strike",
        Reply(story_text("[1] x\n[2] y", background="Zorvia Holdings paid $987 million.")),
    )
    segments, _, _ = await write(db, cfg, plan)
    assert segments[0]["kind"] == "story" and segments[0]["background"] == ""
    assert store.get_story(db, "example-bay-bridge-harbor-strike").background == ""


async def test_local_writer_matches_but_writes_no_story_block(db, ollama, claude):
    cfg = config(ollama)  # SUMMARY_WRITER=local
    strike_story(db)
    plan, run, _ = await prepare(db, cfg)
    assert run.new == 1 and plan.stories  # matching and lifecycle still ran

    await write_sections(db, cfg, ValidatorRun.from_config(cfg), WriterRun(), plan)
    segments = (db.get_briefing(TODAY) or {}).get("segment_map") or []
    assert all(s.get("kind") != "story" for s in segments)
    assert claude.requests == []


async def test_exception_in_story_writing_yields_the_brief_without_stories(
    db, ollama, claude, credentials, monkeypatch, caplog
):
    cfg = config(ollama, claude)
    strike_story(db)
    plan, _, _ = await prepare(db, cfg)

    def boom(*args, **kwargs):
        raise RuntimeError("story bug")

    monkeypatch.setattr("src.stories.writer.check_background", boom)
    with caplog.at_level(logging.ERROR):
        segments, _, story_run = await write(db, cfg, plan)
    assert "Story writing failed" in caplog.text
    assert [s.get("kind") for s in segments] == [None]
    assert segments[0]["source_article_ids"] == [1, 2]
    assert story_run.written == 0


async def test_same_day_rerun_changes_nothing(db, ollama, claude, credentials):
    cfg = config(ollama, claude)
    strike_story(db)
    add_article(db, 3, keys=STRIKE)
    plan, run, _ = await prepare(db, cfg)
    segments, _, _ = await write(db, cfg, plan)

    def snapshot():
        stories = [tuple(r) for r in db.conn.execute("SELECT * FROM stories ORDER BY id")]
        items = [tuple(r) for r in db.conn.execute("SELECT * FROM story_items ORDER BY id")]
        return stories, items

    before, calls = snapshot(), len(claude.requests)
    plan2, run2, _ = await prepare(db, cfg)
    segments2, _, _ = await write(db, cfg, plan2)

    assert snapshot() == before
    assert plan2 is None and run2.new == 0 and run2.active == 1
    assert segments2 == segments and len(claude.requests) == calls


async def test_rerun_before_the_brief_was_saved_adds_nothing(db, ollama):
    strike_story(db)
    await prepare(db, config(ollama))
    before = db.conn.execute("SELECT COUNT(*) FROM story_items").fetchone()[0]
    plan, run, _ = await prepare(db, config(ollama))
    assert run.new == 0 and len(store.list_stories(db)) == 1
    assert db.conn.execute("SELECT COUNT(*) FROM story_items").fetchone()[0] == before
    assert sorted(next(iter(plan.stories.values())).items_today) == [1, 2]


# --- render ---------------------------------------------------------------------------


def _story_segment(**extra) -> dict:
    return {
        "kind": "story",
        "topic": "Harbor strike",
        "slug": "harbor-strike",
        "title": "Harbor strike",
        "category": WORLD,
        "day": 12,
        "background": "Dock workers walked out over pay.",
        "text": "Talks resumed.",
        "cited_text": "Talks resumed. [[7]]",
        "source_article_ids": [7],
        "writer": "claude",
        "sources": [
            {"id": 7, "title": "Talks resume", "source": "Vela Wire", "url": "https://v.test/7"}
        ],
        **extra,
    }


def _cited_json(html: str) -> list[dict]:
    raw = re.search(r'id="cited-data">(.*?)</script>', html, re.S).group(1)
    return json.loads(raw)


def test_story_renders_title_day_background_and_citations_after_retention():
    world = {"topic": WORLD, "cited_text": "Other news. [[8]]", "writer": "claude"}
    article = {"id": 8, "title": "Other", "source": "S", "url": "https://o.test", "category": WORLD}
    html = render_dashboard(
        articles=[article],  # article 7 was deleted by retention
        market_data=[],
        health_checks=[],
        briefing="Talks resumed.\n\nOther news.",
        briefing_segments=[_story_segment(), world],
    )
    story, section = _cited_json(html)
    assert story["kind"] == "story" and story["title"] == "Harbor strike"
    assert story["day"] == 12 and story["category"] == WORLD
    assert story["background"] == "Dock workers walked out over pay."
    assert story["paragraphs"] == [[{"text": "Talks resumed. "}, {"cite": [1]}]]
    assert story["sources"][0]["title"] == "Talks resume"  # from the story's own copy
    assert "kind" not in section
    assert "1 articles across 1 sections" in html  # a story is not a section
    # The page builds the block: Day badge and a collapsed <details> "The story so far".
    assert "'Day ' + String(sec.day)" in html
    assert "createElement('details')" in html and "'The story so far'" in html


def test_story_strings_are_escaped():
    evil = "<script>alert(1)</script>"
    segment = _story_segment(title=evil, topic=evil, background=evil, text=evil)
    segment["cited_text"] = f"{evil} [[7]]"
    html = render_dashboard(
        articles=[], market_data=[], health_checks=[], briefing=evil, briefing_segments=[segment]
    )
    assert "<script>alert" not in html
    assert _cited_json(html)[0]["title"] == evil  # intact as data, set via textContent
    story_fn = html[
        html.index("function buildStoryEl") : html.index("function buildCitedSegmentEl")
    ]
    assert "innerHTML" not in story_fn


def test_segments_without_kind_render_as_before():
    segments = [{"topic": WORLD, "cited_text": "Text. [[8]]", "writer": "claude"}]
    by_id = {"8": {"id": 8, "title": "T", "source": "S", "url": "https://o.test"}}
    [section] = build_cited_sections(segments, by_id)
    assert set(section) == {"index", "topic", "writer", "paragraphs", "sources"}


def test_terminal_and_email_publishers_accept_a_brief_with_stories():
    render_terminal(
        articles=[], market_data=[], health_checks=[], artworks=[], briefing="Talks resumed."
    )
    import src.publishers.email  # noqa: F401  (a stub module: nothing reads segments)


# --- CLI ------------------------------------------------------------------------------


@pytest.fixture
def cli_db(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "cli.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    database = Database(path)
    database.connect()
    store.create_story(database, title="Harbor strike", section="world-news", keys=[], today=TODAY)
    database.close()
    return path


def _cli(*args: str):
    from src.cli import cli

    return CliRunner().invoke(cli, ["stories", *args])


def test_cli_list_close_pin_rename(cli_db):
    result = _cli("list")
    assert result.exit_code == 0 and "harbor-strike" in result.output and "Day 1" in result.output

    assert _cli("pin", "harbor-strike").exit_code == 0
    assert _cli("rename", "harbor-strike", "Example Bay harbor strike").exit_code == 0
    listed = _cli("list").output
    assert any(line.startswith("* harbor-strike") for line in listed.splitlines())
    assert "Example Bay harbor strike" in listed

    assert _cli("close", "harbor-strike").exit_code == 0
    assert "harbor-strike" not in _cli("list").output
    assert "closed" in _cli("list", "--all").output


@pytest.mark.parametrize("args", [("close",), ("pin",), ("rename", "New title")])
def test_cli_unknown_slug_exits_non_zero(cli_db, args):
    result = _cli(args[0], "no-such-story", *args[1:])
    assert result.exit_code != 0
    assert "No story with slug 'no-such-story'" in result.output


def test_cli_rename_to_empty_title_fails(cli_db):
    result = _cli("rename", "harbor-strike", "   ")
    assert result.exit_code != 0 and "title must not be empty" in result.output


# --- pipeline -------------------------------------------------------------------------


@pytest.fixture
def _pipeline_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MORNING_BRIEF_INTERESTS", str(tmp_path / "none.toml"))
    monkeypatch.setenv("MORNING_BRIEF_FEEDS_OVERLAY", "")
    for name in ("SUMMARY_WRITER", "CREDENTIALS_DIRECTORY", "VALIDATOR_MODE"):
        monkeypatch.delenv(name, raising=False)


def _briefing(db_path: Path) -> str | None:
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT content FROM daily_briefings WHERE date = ?", (TODAY,)
        ).fetchone()
    return row[0] if row else None


def test_pipeline_reports_story_counts_and_makes_no_confirm_call(
    _pipeline_env, tmp_path, monkeypatch
):
    from tests.test_reader_coverage import _run

    stub, db_path, status = _run(tmp_path, monkeypatch)
    assert status["status"] == "ok"
    assert status["stories"] == {"active": 0, "new": 0, "written": 0, "fallback": 0}
    assert confirm_calls(stub) == 0  # no story exists: no model call
    assert _briefing(db_path)


def _run_with_story_fields(tmp_path: Path, monkeypatch, name: str):
    """The pipeline on the brief fixture; World articles come back as one ongoing story."""
    from tests.test_signals_golden import load_fixture_articles, run_pipeline_on

    def stub_factory() -> StubOllama:
        stub = StubOllama()
        stub.set_extraction_extra(
            lambda title: (
                {"section": "world-news", "topic_keys": STRIKE}
                if title.startswith("World")
                or any(a["title"] == title and a["category"] == "World" for a in fixture)
                else None
            )
        )
        return stub

    fixture = load_fixture_articles()
    monkeypatch.setattr("tests.test_signals_golden.StubOllama", stub_factory)
    _, stub = run_pipeline_on(fixture, tmp_path / name)
    data = tmp_path / name / "data"
    status = json.loads((data / "last_run.json").read_text(encoding="utf-8"))
    return stub, data / "morning_brief.db", status


def _segments(db_path: Path):
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT content, segment_map FROM daily_briefings WHERE date = ?", (TODAY,)
        ).fetchone()
    return row


def test_pipeline_local_writer_matches_stories_but_writes_no_story_block(
    _pipeline_env, tmp_path, monkeypatch
):
    # Every World article comes from one feed: one source, so no new story. An existing
    # story is seeded instead and today's World articles join it.
    seeded = Database(tmp_path / "on" / "data" / "morning_brief.db")
    seeded.connect()
    store.create_story(
        seeded, title="Harbor strike", section="world-news", keys=STRIKE, today=TODAY
    )
    seeded.close()

    stub, db_path, status = _run_with_story_fields(tmp_path, monkeypatch, "on")
    assert status["status"] == "ok"
    assert status["stories"] == {"active": 1, "new": 0, "written": 0, "fallback": 0}
    assert confirm_calls(stub) >= 1
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM story_items").fetchone()[0] >= 1
    content, segment_map = _segments(db_path)
    assert content and '"kind": "story"' not in segment_map


def test_exception_in_the_matcher_still_yields_a_full_brief(
    _pipeline_env, tmp_path, monkeypatch, caplog
):
    monkeypatch.setenv("STORY_THREADS_ENABLED", "false")
    _, off_db, _ = _run_with_story_fields(tmp_path, monkeypatch, "off")
    monkeypatch.setenv("STORY_THREADS_ENABLED", "true")

    def boom(*args, **kwargs):
        raise RuntimeError("matcher bug")

    monkeypatch.setattr("src.stories.match.StoryMatcher.match", boom)
    with caplog.at_level(logging.ERROR):
        _, db_path, status = _run_with_story_fields(tmp_path, monkeypatch, "boom")
    assert "Story matching failed" in caplog.text
    assert status["status"] == "ok"
    assert status["stories"]["new"] == 0
    assert _segments(db_path) == _segments(off_db)  # the brief as if the feature were off
    assert (tmp_path / "boom" / "data" / "output" / "dashboard.html").exists()


async def test_main_story_helpers_never_raise(db, ollama, monkeypatch):
    from src import main

    def boom(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr("src.stories.match.StoryMatcher.load", boom)
    assert main._load_story_matcher(config(ollama), db, TODAY) is None
    assert main._load_story_matcher(config(ollama, enabled=False), db, TODAY) is None

    matcher = StoryMatcher(OllamaConfig(host=ollama.url), [], 20)
    monkeypatch.setattr("src.stories.match.prepare_stories", boom)
    assert await main._prepare_stories(config(ollama), db, matcher, None, TODAY, StoryRun()) is None
