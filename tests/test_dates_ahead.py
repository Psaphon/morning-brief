"""Dates ahead: selection, confirmation in the article text, storage and rendering.

All names, places and events are fictional.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.db import Database
from src.processors import dates_ahead as da
from src.processors.lanes import FeedLanes, load_sections
from src.publishers.html import render_dashboard
from src.publishers.terminal import render_terminal

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = REPO_ROOT / "templates"
TODAY = date(2026, 12, 8)
SECTIONS = load_sections()
LANES = FeedLanes()
TREATY = (
    "A 30-year water-sharing treaty between Fictland and Examplia is set to expire on December 12."
)


def cand(
    event_date: str | None = "2026-12-12",
    text: str = TREATY,
    *,
    status: str = "scheduled",
    kind: str | None = "news",
    section: str | None = "world-news",
    title: str = "Fictland treaty nears its end",
    url: str = "https://news.example.test/treaty",
    source: str = "Outlet A",
    category: str = "World News",
    roundup: bool = False,
    what: str | None = None,
    details: list[str] | None = None,
    keys: list[str] | None = None,
    article_id: int = 1,
) -> dict:
    extraction = {
        "what_happened": what if what is not None else text,
        "details": details or [],
        "event_date": event_date,
        "status": status,
        "is_roundup": roundup,
        "topic_keys": keys or [],
    }
    if kind is not None:
        extraction["kind"] = kind
    if section is not None:
        extraction["section"] = section
    article = {
        "id": article_id,
        "title": title,
        "url": url,
        "source": source,
        "category": category,
        "full_text": text,
    }
    return {"article": article, "extraction": extraction}


def select(candidates, today=TODAY, days=30, lanes=LANES):
    return da.select(candidates, today, days, SECTIONS, lanes)


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "brief.db")
    database.connect()
    yield database
    database.close()


def entry(day: str, url: str, keys=(), source="Outlet A", text=None) -> da.Entry:
    return da.Entry(
        date=day,
        text=text or f"Event at {url}",
        title=f"Title {url}",
        url=url,
        source=source,
        section="World News",
        topic_keys=list(keys),
    )


def dump(db) -> list[tuple]:
    return [tuple(r) for r in db.conn.execute("SELECT * FROM dates_ahead ORDER BY id")]


# --- selection -------------------------------------------------------------------------


def test_ongoing_treaty_expiry_is_included():
    [e] = select([cand(status="ongoing", what=TREATY)])
    assert e.date == "2026-12-12"
    assert e.text == TREATY
    assert e.section == "World News"


def test_scheduled_event_five_days_ahead_is_included():
    assert len(select([cand("2026-12-13", "The vote is set for Dec. 13 in Port Vela.")])) == 1


@pytest.mark.parametrize("status", ["happened", "", None])
def test_other_statuses_are_excluded(status):
    assert select([cand(status=status)]) == []


def test_date_named_nowhere_in_the_text_is_excluded():
    # event_date invented from the publication date: the text names no day.
    assert select([cand("2026-12-09", "The council met and adjourned without a vote.")]) == []
    # The text names another day than event_date.
    assert select([cand("2026-12-14", TREATY)]) == []


def test_weekday_alone_does_not_confirm():
    text = "The Fictland treaty is set to expire on Friday, the council said."
    assert select([cand("2026-12-11", text)]) == []


@pytest.mark.parametrize(
    "text",
    [
        "The treaty expires Dec. 12.",
        "The treaty expires Dec 12th, 2026.",
        "The treaty expires on 12 December.",
        "The treaty expires on the 12th of December 2026.",
        "The treaty expires 12/12/2026.",
        "The treaty expires 2026-12-12.",
    ],
)
def test_date_forms_that_confirm(text):
    assert len(select([cand(text=text)])) == 1


@pytest.mark.parametrize(
    "text",
    [
        "The treaty expires 12/12.",  # numeric without a year
        "The treaty expires December 12, 2025.",  # another year
        "The treaty expires 12/12/2025.",
        "The treaty expires 2025-12-12.",
        "The treaty covers December 120 hectares.",
        "The treaty expires Dec 1.",
    ],
)
def test_date_forms_that_do_not_confirm(text):
    assert select([cand(text=text)]) == []


def test_march_2_with_another_year_is_excluded():
    today = date(2027, 2, 20)
    other = cand("2027-03-02", "The Examplia summit opened on March 2, 2026, and ran a week.")
    same = cand("2027-03-02", "The Examplia summit opens on March 2.", url="https://x.test/b")
    assert [e.url for e in select([other, same], today=today)] == ["https://x.test/b"]


def test_window_excludes_today_and_includes_its_last_day():
    def at(day: date) -> dict:
        label = f"{day:%B} {day.day}"
        return cand(day.isoformat(), f"The hearing is on {label}.", url=f"https://x.test/{day}")

    last = TODAY + timedelta(days=30)
    picked = select([at(TODAY), at(TODAY + timedelta(days=1)), at(last), at(last + timedelta(1))])
    assert [e.date for e in picked] == [(TODAY + timedelta(days=1)).isoformat(), last.isoformat()]


def test_past_date_is_excluded():
    assert select([cand("2026-12-01", "The hearing was on December 1.")]) == []


@pytest.mark.parametrize("bad", ["next Friday", "2026-13-40", "20261212", "12/12/2026", 20261212])
def test_malformed_date_is_skipped_with_a_warning(bad, caplog):
    with caplog.at_level(logging.WARNING, logger="src.processors.dates_ahead"):
        assert select([cand(bad)]) == []
    assert any("malformed event_date" in r.getMessage() for r in caplog.records)


def test_missing_date_is_skipped_quietly(caplog):
    with caplog.at_level(logging.WARNING, logger="src.processors.dates_ahead"):
        assert select([cand(None)]) == []
    assert not caplog.records


def test_year_boundary_december_to_january():
    today = date(2026, 12, 20)
    jan = cand("2027-01-05", "The Fictland vote is set for January 5.", url="https://x.test/jan")
    dec = cand("2026-12-28", "The Examplia fair opens December 28.", url="https://x.test/dec")
    picked = select([jan, dec], today=today)
    assert {e.date for e in picked} == {"2027-01-05", "2026-12-28"}
    assert da.label("2027-01-05") == "Jan 5"
    # A January date in the text with this year's number is another day.
    assert select([cand("2027-01-05", "Voting was on January 5, 2026.")], today=today) == []


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "opinion"},
        {"kind": "promo"},
        {"kind": "essay"},
        {"roundup": True},
        {"section": "drop"},
        {"section": "reading"},
        {"section": "art"},  # joins Reading
    ],
)
def test_non_news_roundups_and_non_reader_sections_are_excluded(change):
    assert select([cand(**change)]) == []


def test_missing_kind_counts_as_news():
    assert len(select([cand(kind=None)])) == 1


def test_signals_only_and_reading_lane_feeds_are_excluded():
    lanes = FeedLanes(
        feeds={"Signals Wire": frozenset({"signals"}), "Long Reads": frozenset({"reading"})}
    )
    assert select([cand(source="Signals Wire")], lanes=lanes) == []
    assert select([cand(source="Long Reads")], lanes=lanes) == []
    assert len(select([cand(source="Outlet A")], lanes=lanes)) == 1


def test_section_falls_back_to_the_feed_category():
    [e] = select([cand(section=None, category="US Politics")])
    assert e.section == "US Politics"


def test_zero_days_turns_the_feature_off(db):
    assert select([cand()], days=0) == []
    run = da.DatesAheadRun()
    da.record(db, [entry("2026-12-12", "https://x.test/a")], TODAY)
    got = da.update_and_load(
        db, [cand()], TODAY, days=0, limit=10, sections=SECTIONS, lanes=LANES, run=run
    )
    assert got == [] and run.metadata() == {"new": 0, "shown": 0}


# --- entry text --------------------------------------------------------------------------


def test_text_is_the_first_sentence_naming_the_date():
    what = "Fictland officials met on Monday. The treaty is set to expire on December 12."
    [e] = select([cand(what=what, details=["It was signed on Dec. 12, 1996 in Port Vela."])])
    assert e.text == "The treaty is set to expire on December 12."


def test_abbreviated_month_keeps_its_sentence_whole():
    [e] = select([cand(what="Officials met. The treaty expires Dec. 12 at noon. Talks go on.")])
    assert e.text == "The treaty expires Dec. 12 at noon."


def test_text_can_come_from_details():
    detail = "Talks resume before the December 12 deadline."
    [e] = select([cand(what="Fictland officials met.", details=["Nothing else.", detail])])
    assert e.text == detail


def test_title_is_used_only_when_it_names_the_date():
    what = "Fictland officials met."
    [e] = select([cand(what=what, title="Treaty  expires   Dec. 12")])
    assert e.text == "Treaty expires Dec. 12"
    # A headline alone does not say what happens on the day.
    assert select([cand(what=what, title="Treaty deadline nears")]) == []


def test_text_excludes_validator_dropped_sentences():
    # The extraction passed to select is the one saved after the validator: a dropped
    # sentence is not in it, so the entry cannot use it (see the pipeline test too).
    from src.validators.grounding import ValidatorRun

    validator = ValidatorRun(mode="enforce")
    ungrounded = "The treaty, worth $987 million, expires December 12."
    kept = validator.apply(f"Fictland officials met. {ungrounded}", TREATY, "test")
    assert ungrounded not in kept
    assert select([cand(what=kept)]) == []


def test_text_is_cut_at_30_words():
    long = "On December 12 " + " ".join(f"word{i}" for i in range(40)) + "."
    [e] = select([cand(what=long)])
    assert len(e.text.split()) == 30
    assert e.text.endswith("…")
    assert e.text.startswith("On December 12 word0")


# --- storage -----------------------------------------------------------------------------


def test_entry_outlives_article_retention(db):
    old = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat()
    db.conn.execute(
        "INSERT INTO articles (url, url_hash, title, source, category, fetched_at, full_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("https://news.example.test/treaty", "h1", "T", "Outlet A", "World News", old, TREATY),
    )
    db.conn.commit()
    da.record(db, select([cand()]), TODAY)
    assert db.cleanup_old_articles() == 1
    assert db.conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0
    [shown] = da.load(db, TODAY, 30, 10)
    assert shown["url"] == "https://news.example.test/treaty"
    assert shown["text"] == TREATY


def test_same_url_moves_its_row(db):
    assert da.record(db, [entry("2026-12-12", "https://x.test/a")], TODAY) == 1
    moved = entry("2026-12-15", "https://x.test/a", text="Now on December 15.")
    assert da.record(db, [moved], TODAY + timedelta(days=1)) == 0
    rows = da.load(db, TODAY, 30, 10)
    assert [(r["date"], r["text"]) for r in rows] == [("2026-12-15", "Now on December 15.")]
    first_seen = db.conn.execute("SELECT first_seen FROM dates_ahead").fetchone()[0]
    assert first_seen == TODAY.isoformat()


def test_same_event_from_two_sources_is_one_entry(db):
    keys = ["Fictland treaty", "water sharing", "Examplia"]
    first = entry("2026-12-12", "https://a.test/1", keys, source="Outlet A")
    second = entry("2026-12-12", "https://b.test/2", ["water sharing", "fictland  TREATY"], "B")
    assert da.record(db, [first, second], TODAY) == 1
    [row] = da.load(db, TODAY, 30, 10)
    assert row["url"] == "https://a.test/1"
    assert row["also"] == [{"url": "https://b.test/2", "source": "B"}]
    # Seen again: nothing changes.
    before = dump(db)
    assert da.record(db, [first, second], TODAY) == 0
    assert dump(db) == before


def test_one_shared_key_or_another_date_is_two_entries(db):
    a = entry("2026-12-12", "https://a.test/1", ["Fictland treaty", "water sharing"])
    b = entry("2026-12-12", "https://b.test/2", ["Fictland treaty", "port strike"])
    c = entry("2026-12-13", "https://c.test/3", ["Fictland treaty", "water sharing"])
    assert da.record(db, [a, b, c], TODAY) == 3


def test_also_link_that_moves_date_becomes_its_own_entry(db):
    keys = ["Fictland treaty", "water sharing"]
    da.record(db, [entry("2026-12-12", "https://a.test/1", keys)], TODAY)
    da.record(db, [entry("2026-12-12", "https://b.test/2", keys)], TODAY)
    assert da.record(db, [entry("2026-12-14", "https://b.test/2", keys)], TODAY) == 1
    rows = da.load(db, TODAY, 30, 10)
    assert [(r["url"], r["also"]) for r in rows] == [
        ("https://a.test/1", []),
        ("https://b.test/2", []),
    ]


def test_same_day_rerun_changes_nothing(db):
    run = da.DatesAheadRun()
    kwargs = dict(days=30, limit=10, sections=SECTIONS, lanes=LANES)
    da.update_and_load(db, [cand()], TODAY, run=run, **kwargs)
    assert run.metadata() == {"new": 1, "shown": 1}
    before = dump(db)
    da.update_and_load(db, [cand()], TODAY, run=run, **kwargs)
    assert run.metadata() == {"new": 0, "shown": 1}
    assert dump(db) == before


def test_rows_whose_date_has_passed_are_deleted(db):
    past, ahead = entry("2026-12-09", "https://a.test/1"), entry("2026-12-20", "https://b")
    da.record(db, [past, ahead], TODAY)
    assert da.prune(db, date(2026, 12, 10)) == 1
    assert [r["url"] for r in da.load(db, date(2026, 12, 10), 30, 10)] == ["https://b"]


def test_twelve_entries_show_ten_nearest_first(db):
    entries = [entry(f"2026-12-{10 + i:02d}", f"https://x.test/{i}") for i in reversed(range(12))]
    da.record(db, entries, TODAY)
    shown = da.load(db, TODAY, 30, 10)
    assert [r["date"] for r in shown] == [f"2026-12-{10 + i:02d}" for i in range(10)]


def test_ties_sort_by_first_seen(db):
    da.record(db, [entry("2026-12-20", "https://late.test")], TODAY + timedelta(days=1))
    da.record(db, [entry("2026-12-20", "https://early.test")], TODAY)
    urls = [r["url"] for r in da.load(db, TODAY + timedelta(days=1), 30, 10)]
    assert urls == ["https://early.test", "https://late.test"]


def test_old_database_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.db"
    database = Database(path)
    database.connect()
    database.conn.execute("DROP TABLE dates_ahead")
    database.conn.execute(
        "INSERT INTO articles (url, url_hash, title, source, category, fetched_at) "
        "VALUES ('u', 'h', 't', 's', 'c', 'now')"
    )
    database.conn.commit()
    database.close()
    tables = {r[0] for r in sqlite3.connect(path).execute("SELECT name FROM sqlite_master")}
    assert "dates_ahead" not in tables

    database.connect()
    try:
        assert da.record(database, [entry("2026-12-12", "https://a.test/1")], TODAY) == 1
        assert database.conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 1
    finally:
        database.close()


# --- rendering ---------------------------------------------------------------------------


def render(entries) -> str:
    return render_dashboard(
        articles=[],
        market_data=[],
        health_checks=[],
        template_dir=TEMPLATES,
        section_titles={},
        dates_ahead=entries,
    )


def shown(**over) -> dict:
    row = {
        "date": "2026-12-12",
        "text": "The treaty expires December 12.",
        "title": "Treaty",
        "url": "https://news.example.test/treaty",
        "source": "Outlet A",
        "section": "World News",
        "also": [],
    }
    return {**row, **over}


def test_page_lists_entries_after_the_written_sections():
    html = render([shown(also=[{"url": "https://b.test/2", "source": "Outlet B"}])])
    assert "Dates ahead" in html
    assert (
        'Dec 12</span> — <a href="https://news.example.test/treaty" rel="noopener">'
        "The treaty expires December 12.</a>"
    ) in html
    assert 'href="https://b.test/2"' in html and "Outlet B" in html
    assert html.index("Dates ahead") < html.index('id="segment-data"')


def test_list_is_hidden_when_empty():
    assert "Dates ahead" not in render([])
    assert "Dates ahead" not in render(None)


def test_script_in_title_is_escaped():
    html = render([shown(text="<script>alert(1)</script>", source="<b>X</b>")])
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<b>X</b>" not in html


def test_javascript_url_is_not_linked():
    html = render(
        [
            shown(
                url="javascript:alert(1)",
                also=[{"url": "javascript:alert(2)", "source": "Evil"}],
            )
        ]
    )
    assert "javascript:alert" not in html
    assert "The treaty expires December 12." in html


def test_bad_entry_costs_the_list_not_the_page(caplog):
    html = render([shown(date="not-a-date")])
    assert "Dates ahead" not in html
    assert "Morning Brief" in html
    assert any("Dates ahead could not be rendered" in r.getMessage() for r in caplog.records)


def test_terminal_lists_entries_escaped(capsys):
    render_terminal(
        articles=[],
        market_data=[],
        health_checks=[],
        section_titles={},
        dates_ahead=[shown(text="[bold]Vote[/bold] on December 12")],
    )
    out = capsys.readouterr().out
    assert "Dates ahead" in out
    assert "Dec 12 — [bold]Vote[/bold] on December 12" in out


def test_terminal_hides_empty_list(capsys):
    render_terminal(articles=[], market_data=[], health_checks=[], section_titles={})
    assert "Dates ahead" not in capsys.readouterr().out


# --- never fatal ---------------------------------------------------------------------------


def test_failure_logs_and_returns_no_list(monkeypatch, caplog, db):
    from src import main
    from src.config import Config

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(main, "update_and_load", boom)
    run = da.DatesAheadRun()
    got = main._dates_ahead(Config(), db, [cand()], SECTIONS, LANES, "2026-12-08", run)
    assert got == [] and run.metadata() == {"new": 0, "shown": 0}
    assert any("Dates ahead failed" in r.getMessage() for r in caplog.records)


# --- the real pipeline -----------------------------------------------------------------------


def _pipeline_articles(today: date) -> tuple[list[dict], date]:
    event = today + timedelta(days=5)
    when = f"{event:%B} {event.day}"
    published = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
    filler = " The council published the agenda and minutes for residents of the valley."
    return [
        {
            "id": "treaty",
            "category": "World",
            "source": "Fixture Wire",
            "published_at": published,
            "title": "Fictland treaty nears expiry",
            "text": f"The Fictland water treaty is set to expire on {when}, the council said."
            + filler,
        },
        {
            "id": "undated",
            "category": "World",
            "source": "Fixture Wire",
            "published_at": published,
            "title": "Examplia council meets",
            "text": "The Examplia council met and will vote again soon." + filler,
        },
        {
            "id": "ungrounded",
            "category": "World",
            "source": "Fixture Wire",
            "published_at": published,
            "title": "Port Vela ferry vote",
            "text": f"The Port Vela ferry vote is on {when}." + filler,
        },
    ], event


def _run_pipeline(tmp_path, monkeypatch, days: str):
    from tests.stub_ollama import StubOllama
    from tests.test_signals_golden import run_pipeline_on

    today = datetime.now(timezone.utc).date()
    articles, event = _pipeline_articles(today)
    when = f"{event:%B} {event.day}"

    def extra(title: str) -> dict | None:
        base = {
            "event_date": event.isoformat(),
            "status": "scheduled",
            "kind": "news",
            "section": "world-news",
        }
        if title == "Fictland treaty nears expiry":
            return {**base, "what_happened": f"The Fictland water treaty expires on {when}."}
        if title == "Examplia council meets":
            return {**base, "what_happened": "The Examplia council met."}
        if title == "Port Vela ferry vote":
            # The date sentence carries a figure the article does not have: the validator
            # drops it, so there is no entry.
            return {
                **base,
                "what_happened": f"The Port Vela council met. The $987 million vote is {when}.",
            }
        return None

    stubs: list[StubOllama] = []

    def make_stub() -> StubOllama:
        stub = StubOllama()
        stub.set_extraction_extra(extra)
        stubs.append(stub)
        return stub

    monkeypatch.setattr("tests.test_signals_golden.StubOllama", make_stub)
    monkeypatch.setenv("DATES_AHEAD_DAYS", days)
    workdir = tmp_path / f"run-{days}"
    run_pipeline_on(articles, workdir)
    data = workdir / "data"
    html = (data / "output" / "dashboard.html").read_text(encoding="utf-8")
    status = json.loads((data / "last_run.json").read_text(encoding="utf-8"))
    return html, status, stubs[0], event


def test_pipeline_builds_the_list_with_no_generate_calls(tmp_path, monkeypatch):
    html, status, stub, event = _run_pipeline(tmp_path, monkeypatch, "30")
    when = f"{event:%B} {event.day}"
    assert status["status"] == "ok"
    assert status["dates_ahead"] == {"new": 1, "shown": 1}
    assert "Dates ahead" in html
    assert f"{event:%b} {event.day}</span> — " in html
    assert f"The Fictland water treaty expires on {when}." in html
    assert "Port Vela ferry" not in html.split("Dates ahead")[1].split("</ul>")[0]
    assert "$987 million" not in html.split("Dates ahead")[1].split("</ul>")[0]
    assert "Examplia council met" not in html.split("Dates ahead")[1].split("</ul>")[0]

    off_html, off_status, off_stub, _ = _run_pipeline(tmp_path, monkeypatch, "0")
    assert "Dates ahead" not in off_html
    assert off_status["dates_ahead"] == {"new": 0, "shown": 0}
    assert len(stub.generate_calls) == len(off_stub.generate_calls)


# --- sentence scan ---------------------------------------------------------------------

THURSDAY = date(2026, 12, 10)


def scanned(
    sentence: str,
    *,
    published: str | None = "2026-12-10T12:00:00Z",
    text: str | None = None,
    event_date: str | None = "2026-12-10",  # the model's habit: the publication day
    today: date = THURSDAY,
    **over,
) -> list[da.Entry]:
    candidate = cand(event_date, text if text is not None else sentence, what=sentence, **over)
    candidate["article"]["published_at"] = published
    return select([candidate], today=today)


@pytest.mark.parametrize(
    "sentence",
    [
        "The Fictland vote is on Dec. 11.",
        "The Fictland vote is on December 11.",
        "The Fictland vote is on 11 December.",
        "The Fictland vote is on 11th of December 2026.",
    ],
)
def test_scan_finds_explicit_dates(sentence):
    [e] = scanned(sentence)
    assert (e.date, e.text) == ("2026-12-11", sentence)


@pytest.mark.parametrize(
    "sentence",
    [
        "Port Vela will hold the draw on Friday.",
        "The council faces a vote by Friday's deadline.",
        "Funding lapses unless a bill passes by Friday.",
        "The ban is set to start this Friday.",
        "The draw is scheduled for the ceremony next Friday.",
        "Friday's hearing is expected to settle it.",
        "The ferries are set to stop on Friday.",
        "Fares rise on Friday due to a new levy.",
    ],
)
def test_future_weekday_resolves_forward(sentence):
    [e] = scanned(sentence)
    assert (e.date, e.text) == ("2026-12-11", sentence)


@pytest.mark.parametrize(
    "sentence",
    [
        "The council will review what failed last Friday.",
        "The mayor said on Friday that the port will close.",
        "The mayor will resign, a spokesperson said Friday's papers show.",
        "The mayor on Friday said the port will close.",
        "The draw that will set the groups was held on Friday.",
        "Talks that will continue were held on Friday.",
        "The council met on Friday.",  # no future marker
        "Willow Hall opened on Friday.",  # "will" is a whole word
        "The council will meet on Fridays.",
    ],
)
def test_past_or_undated_weekday_is_excluded(sentence):
    assert da.scan_sentences({"what_happened": sentence}, THURSDAY) == []
    assert scanned(sentence) == []


@pytest.mark.parametrize(
    "sentence",
    [
        # Shapes seen on live data, 2026-12-10: a past verb beside the weekday wins over a
        # later "will".
        "The senator announced on Tuesday that she will run for the open seat.",
        "House leaders stated on Tuesday they will seek a short funding extension.",
        "On Friday, the chipmaker delayed filing its quarterly report due to weak controls.",
        "On Sunday, the opposition leader notified the president that he will form a government.",
    ],
)
def test_past_verb_beside_the_weekday_is_excluded(sentence):
    assert scanned(sentence) == []


@pytest.mark.parametrize(
    "sentence",
    [
        "The league will host the draw on Friday at the city museum.",
        "Hemp products are set to become illegal on Friday unless lawmakers act.",
        "The minister said the visitor will be in the capital on Monday to attend a summit.",
        "The committee is expected to vote on Friday after it reviewed the bill.",
    ],
)
def test_future_weekday_survives_nearby_past_words(sentence):
    assert len(scanned(sentence)) == 1


def test_was_held_without_a_preposition_is_excluded():
    assert scanned("The draw was held Friday and play will begin in June.") == []


@pytest.mark.parametrize(
    ("sentence", "expected"),
    [
        # The published day's own weekday is that day (news names the day it reports),
        # so it never lands ahead of a run on that day; only "next" moves it a week.
        ("The vote will be on Thursday.", THURSDAY),
        ("The vote will be next Thursday.", date(2026, 12, 17)),
        ("The vote will be this Thursday.", THURSDAY),
        ("The vote will be today, on Thursday.", THURSDAY),
        ("The vote will be on Wednesday.", date(2026, 12, 16)),
    ],
)
def test_weekday_resolution_from_the_published_day(sentence, expected):
    assert da.scan_sentences({"what_happened": sentence}, THURSDAY) == [(expected, sentence, True)]


def test_weekday_followed_by_a_date_uses_the_date():
    sentence = "The vote will be on Friday, Dec. 18."
    assert da.scan_sentences({"what_happened": sentence}, THURSDAY) == [
        (date(2026, 12, 18), sentence, False)
    ]


def test_lower_case_may_and_march_are_not_months():
    what = "Prices may 10 times rise as crowds march 12 miles."
    assert da.scan_sentences({"what_happened": what}, THURSDAY) == []


def test_scan_reads_details_and_ignores_non_strings():
    extraction = {"what_happened": "Officials met.", "details": [7, "Voting is on Dec. 11."]}
    assert da.scan_sentences(extraction, THURSDAY) == [
        (date(2026, 12, 11), "Voting is on Dec. 11.", False)
    ]


def test_weekday_absent_from_the_article_text_is_excluded():
    assert scanned("The vote will be on Friday.", text="The vote is coming soon.") == []


def test_explicit_date_absent_from_the_article_text_is_excluded():
    assert scanned("The vote is on Dec. 11.", text="The vote is coming soon.") == []


def test_scan_respects_the_window_and_the_run_date():
    assert scanned("The vote is on January 30.") == []  # more than 30 days ahead
    assert scanned("The vote was on December 1.") == []  # rolls to next year
    assert scanned("The vote was on December 1, 2026.") == []
    assert scanned("The vote is on December 10.") == []  # the run date itself
    # An old article's "Friday" is already past on the run date.
    assert scanned("The vote will be on Friday.", published="2026-12-01T12:00:00Z") == []


def test_scan_year_rolls_from_december_to_january():
    sentence = "The Examplia summit opens on January 5."
    [e] = scanned(sentence, published="2026-12-28T12:00:00Z", today=date(2026, 12, 28))
    assert e.date == "2027-01-05"


def test_published_day_falls_back_to_fetched_at_and_else_nothing_is_scanned():
    candidate = cand(None, "The vote will be on Friday.", what="The vote will be on Friday.")
    assert select([candidate], today=THURSDAY) == []
    candidate["article"]["fetched_at"] = "2026-12-10T09:00:00+00:00"
    assert [e.date for e in select([candidate], today=THURSDAY)] == ["2026-12-11"]


def test_scan_works_without_an_event_date_or_with_a_malformed_one():
    for event_date in (None, "next Friday"):
        assert len(scanned("The vote is on Dec. 11.", event_date=event_date)) == 1


def test_event_date_path_still_works_beside_the_scan():
    [e] = scanned("The treaty expires 2026-12-12.", event_date="2026-12-12")
    assert e.date == "2026-12-12"


@pytest.mark.parametrize(
    ("event_date", "what", "expected"),
    [
        ("2026-12-20", "Talks end December 20. The vote is on December 14.", "2026-12-14"),
        ("2026-12-12", "Talks end 2026-12-12. The vote is on December 14.", "2026-12-12"),
    ],
)
def test_both_sources_use_the_earliest_date(event_date, what, expected):
    [e] = scanned(what, event_date=event_date)
    assert e.date == expected
    assert expected[-2:] in e.text


@pytest.mark.parametrize(
    "change",
    [{"status": "happened"}, {"kind": "opinion"}, {"roundup": True}, {"section": "reading"}],
)
def test_scan_keeps_the_qualification_rules(change):
    assert scanned("The vote is on Dec. 11.", **change) == []


# --- the debug helper ------------------------------------------------------------------


def test_debug_helper_lists_stored_extractions_without_writing(db, tmp_path, capsys):
    sentence = "The Port Vela draw will be on Friday."
    article_id = db.conn.execute(
        "INSERT INTO articles (url, url_hash, title, source, category, published_at, "
        "fetched_at, full_text) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "https://x.test/draw",
            "h",
            "Draw",
            "Outlet A",
            "World News",
            "2026-12-10T12:00:00Z",
            "2026-12-10T13:00:00+00:00",
            sentence,
        ),
    ).lastrowid
    extraction = cand("2026-12-10", what=sentence)["extraction"]
    db.save_extraction(article_id, extraction, "stub")
    db.close()
    path = tmp_path / "brief.db"
    before = path.read_bytes()

    da.main(["--db", str(path), "--today", "2026-12-10"])

    assert capsys.readouterr().out == f"2026-12-11 | Outlet A | {sentence}\n"
    assert path.read_bytes() == before


def test_debug_helper_does_not_create_a_missing_database(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        da.stored_candidates(path)
    assert not path.exists()
