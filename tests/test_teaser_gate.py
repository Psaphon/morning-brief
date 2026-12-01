"""teaser-gate: a page that didn't fetch, or came back as a teaser, is never written from."""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner

from src.cli import cli
from src.db import Database
from src.fetchers.rss import RawArticle
from src.processors.extractor import extract_single
from src.processors.freshness import exclude_teasers
from src.publishers.html import render_dashboard

# Reuse the writer fixtures: six summarized articles, two per section, plus the stubs.
from tests.test_claude_writer import (  # noqa: F401
    _config,
    _write,
    claude,
    credentials,
    db,
    ollama,
)

LONG = " ".join(f"word{i}" for i in range(300))
SHORT = " ".join(f"tease{i}" for i in range(40))


def _page(text: str) -> str:
    return f"<html><body><article><p>{text}</p></article></body></html>"


def _raw(**kw) -> RawArticle:
    base = {"url": "https://x.test/a", "title": "T", "source": "S", "category": "World"}
    return RawArticle(**{**base, **kw})


async def _extract(handler, article: RawArticle) -> dict | None:
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await extract_single(client, article)


# --- marking -----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _real_threshold(monkeypatch):
    monkeypatch.setenv("MIN_BODY_WORDS", "150")


async def test_long_body_is_not_teaser():
    result = await _extract(lambda r: httpx.Response(200, text=_page(LONG)), _raw())
    assert result["teaser_only"] is False and result["fetch_failed"] is False


async def test_short_body_is_teaser():
    result = await _extract(lambda r: httpx.Response(200, text=_page(SHORT)), _raw())
    assert result["teaser_only"] is True and result["fetch_failed"] is False


async def test_failed_fetch_is_teaser_even_with_a_long_feed_summary():
    result = await _extract(lambda r: httpx.Response(500), _raw(summary=LONG))
    assert result["teaser_only"] is True and result["fetch_failed"] is True


async def test_min_body_words_is_configurable(monkeypatch):
    monkeypatch.setenv("MIN_BODY_WORDS", "20")
    result = await _extract(lambda r: httpx.Response(200, text=_page(SHORT)), _raw())
    assert result["teaser_only"] is False


async def test_post_feeds_are_never_teaser():
    result = await _extract(lambda r: httpx.Response(500), _raw(kind="post", summary="short post"))
    assert result["teaser_only"] is False


def test_default_threshold_is_150(monkeypatch):
    from src.config import load_config

    monkeypatch.delenv("MIN_BODY_WORDS", raising=False)
    assert load_config().min_body_words == 150


def test_flags_are_stored_and_teasers_are_not_summarized(tmp_path):
    database = Database(tmp_path / "t.db")
    database.connect()
    for n, (teaser, failed) in enumerate([(False, False), (True, False), (True, True)]):
        database.insert_article(
            f"https://x.test/{n}", f"h{n}", f"T{n}", "S", "World", full_text="body",
            teaser_only=teaser, fetch_failed=failed,
        )  # fmt: skip
    rows = {
        r["title"]: (r["teaser_only"], r["extraction_failed"])
        for r in database.conn.execute("SELECT * FROM articles")
    }
    assert rows == {"T0": (0, 0), "T1": (1, 0), "T2": (1, 1)}
    assert [a["title"] for a in database.get_unsummarized_articles()] == ["T0"]
    database.close()


# --- excluded from writing ---------------------------------------------------------


def test_exclude_teasers_filters():
    kept = exclude_teasers([{"id": 1}, {"id": 2, "teaser_only": 1}, {"id": 3, "teaser_only": 0}])
    assert [a["id"] for a in kept] == [1, 3]


async def test_teaser_never_reaches_claude_or_a_citation(db, credentials, claude, ollama):  # noqa: F811
    db.conn.execute("UPDATE articles SET teaser_only = 1 WHERE id = 2")
    db.conn.commit()

    _, segments = await _write(db, _config(claude, ollama))

    assert claude.requests, "the writer must still run for the other articles"
    sent = json.dumps([r["body"] for r in claude.requests])
    assert "Widget report 2" not in sent and "FULLTEXT-MARKER-2" not in sent
    assert "200 widgets" not in sent  # its summary
    assert "[[2]]" not in sent and "Widget report 1" in sent
    for segment in segments.values():
        assert 2 not in segment["source_article_ids"]
        assert "[[2]]" not in segment["cited_text"] and "200 widgets" not in segment["text"]


async def test_local_writer_never_sees_the_teaser(db, ollama):  # noqa: F811
    from src.config import Config, OllamaConfig
    from src.summarizers.writer import write_sections

    db.conn.execute("UPDATE articles SET teaser_only = 1 WHERE id = 2")
    db.conn.commit()
    await write_sections(db, Config(ollama=OllamaConfig(host=ollama.url)))
    assert "Widget report 2" not in json.dumps(ollama.generate_calls)


async def test_reading_pool_excludes_teasers(monkeypatch):
    import src.main as main

    seen: dict = {}

    class FakeDB:
        def route(self, articles, include_reading=False):
            return articles

        def get_extraction_details(self, ids):
            return {}

    def fake_pool(reader, reading, interests):
        seen["ids"] = [a["id"] for a in reader + reading]
        return []

    async def fake_build(*a, **k):
        return []

    monkeypatch.setattr(main, "build_pool", fake_pool)
    monkeypatch.setattr(main, "build_reading", fake_build)
    monkeypatch.setattr(main, "filter_lane", lambda arts, lane, lanes: arts)
    todays = [{"id": 1, "teaser_only": 0}, {"id": 2, "teaser_only": 1}]
    config = SimpleNamespace(reading_count=3, ollama=None)
    await main._build_reading(config, FakeDB(), todays, None, None)
    assert 2 not in seen["ids"] and 1 in seen["ids"]


# --- headline list -----------------------------------------------------------------

ARTICLES = [
    {"id": 1, "title": "Full story", "source": "Good Wire", "category": "World News",
     "url": "https://good.test/1", "summary": "A real summary."},
    {"id": 2, "title": "Teaser story", "source": "Gated Daily", "category": "World News",
     "url": "https://gated.test/2", "summary": "SECRET TEASER TEXT", "teaser_only": 1},
]  # fmt: skip


def _render(show: bool) -> str:
    return render_dashboard(ARTICLES, [], [], show_headlines=show)


def test_headlines_list_shows_title_source_link_only():
    html = _render(True)
    assert "Also in the headlines" in html
    assert 'href="https://gated.test/2"' in html and "Teaser story" in html
    assert "Gated Daily" in html
    assert "SECRET TEASER TEXT" not in html
    assert html.index("A real summary.") < html.index("Also in the headlines")


def test_headlines_list_can_be_turned_off():
    html = _render(False)
    assert "Also in the headlines" not in html
    assert "Teaser story" not in html and "SECRET TEASER TEXT" not in html
    assert "Full story" in html


def test_teaser_is_not_citable_in_the_page_data():
    for show in (True, False):
        html = _render(show)
        raw = html.split('id="articles-data">')[1].split("</script>")[0]
        assert sorted(json.loads(raw)) == ["1"]


def test_headlines_flag_default_and_env(monkeypatch):
    from src.config import load_config

    monkeypatch.delenv("HEADLINES_LIST", raising=False)
    assert load_config().headlines_list is True
    monkeypatch.setenv("HEADLINES_LIST", "false")
    assert load_config().headlines_list is False


# --- audit-sources -----------------------------------------------------------------


def test_audit_sources_reports_teaser_share(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config").mkdir()
    feeds_md = tmp_path / "FEEDS.md"
    feeds_md.write_text(
        "### Test\n\n| Source | Feed URL | Status | Notes |\n|---|---|---|---|\n"
        "| Gated | `https://gated.test/feed` | active | |\n"
        "| Open | `https://open.test/feed` | active | |\n"
    )
    db_path = tmp_path / "mb.db"
    database = Database(db_path)
    database.connect()
    for n, (source, teaser) in enumerate(
        [("Gated", 1), ("Gated", 1), ("Gated", 1), ("Gated", 0), ("Open", 0), ("Open", 0)]
    ):
        database.insert_article(
            f"https://x.test/{n}", f"h{n}", f"T{n}", source, "World",
            full_text="body", teaser_only=bool(teaser),
        )  # fmt: skip
    old = "2020-01-01T00:00:00+00:00"  # outside the window: must not count
    database.conn.execute(
        "INSERT INTO articles (url, url_hash, title, source, category, fetched_at, teaser_only) "
        "VALUES ('https://x.test/old', 'hold', 'Old', 'Open', 'World', ?, 1)",
        (old,),
    )
    database.conn.commit()
    database.close()

    from src.config import load_config

    def load():
        cfg = load_config()
        cfg.feeds_path, cfg.database_path = feeds_md, db_path
        return cfg

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/feed":
            return httpx.Response(
                200,
                text='<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>'
                f"<item><title>A</title><link>https://{request.url.host}/a</link></item>"
                "</channel></rss>",
            )
        return httpx.Response(200, text=_page(LONG))

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(handler)}),
    )
    monkeypatch.setattr("src.cli.load_config", load)

    result = CliRunner().invoke(cli, ["audit-sources", "--days", "7"])
    assert result.exit_code == 0, result.output
    header = next(ln for ln in result.output.splitlines() if ln.startswith("Feed"))
    assert "Teaser%" in header
    col = header.index("Teaser%") + len("Teaser%")
    gated = next(ln for ln in result.output.splitlines() if ln.startswith("Gated"))
    open_ = next(ln for ln in result.output.splitlines() if ln.startswith("Open"))
    assert gated[:col].rstrip().endswith("75%")
    assert open_[:col].rstrip().endswith("0%")

    (report,) = (tmp_path / "data").glob("source-audit-*.json")
    feeds = {f["source"]: f for f in json.loads(report.read_text())["feeds"]}
    assert feeds["Gated"]["teaser_share"] == 0.75
    assert feeds["Open"]["teaser_share"] == 0.0
