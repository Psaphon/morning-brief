"""stack-feeds: For the stack (GitHub releases, no model calls) and the stack blogs.

Atom fixtures are trimmed, made-up releases written in each repo's note style (no copied
release notes). HTTP is faked with ``httpx.MockTransport``; the pipeline tests reuse the
signals golden harness (local feed server, stub Ollama) with the release fetch stubbed.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from unittest import mock

import httpx
import pytest

from src.config import load_config
from src.db import Database
from src.fetchers import releases as rel
from src.fetchers.releases import (
    Release,
    ReleasesRun,
    RepoResult,
    RepoSpec,
    build,
    fetch_releases,
    highlight,
    is_prerelease,
    load_repos,
    load_state,
    parse_version,
    save_state,
    select,
)
from src.fetchers.rss import parse_feeds_md
from src.processors.lanes import DEFAULT_LANES_PATH, load_feed_lanes
from src.publishers.html import render_dashboard
from src.publishers.terminal import render_terminal
from tests.test_signals_golden import (
    GOLDEN_PATH,
    load_fixture_articles,
    run_pipeline_on,
    strip_ignored,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 8, 9, 15, tzinfo=timezone.utc)
TODAY = NOW.date().isoformat()


def ago(hours: float = 0, days: float = 0) -> datetime:
    return NOW - timedelta(hours=hours, days=days)


# --- fixtures: each repo's note style (made up, trimmed) ------------------------

OLLAMA_NOTES = (
    "<h2>What's Changed</h2><ul>"
    '<li>Ollama now loads vision models with less memory on multi-GPU systems by <a href="'
    'https://github.com/fixture-dev">@fixture-dev</a> in <a href="https://github.com/ollama/'
    'ollama/pull/90001">#90001</a></li>'
    "<li>Fixed a crash when a Modelfile had an empty <code>SYSTEM</code> line</li></ul>"
    "<h2>New Contributors</h2><ul><li>@fixture-new made their first contribution in "
    '<a href="https://github.com/ollama/ollama/pull/90002">#90002</a></li></ul>'
    "<p><strong>Full Changelog</strong>: "
    '<a href="https://github.com/ollama/ollama/compare/v0.30.0...v0.30.1">'
    "<tt>v0.30.0...v0.30.1</tt></a></p>"
)
CLAUDE_CODE_NOTES = (
    "<h2>2.4.0</h2><ul>"
    "<li>Added a <code>/fixture</code> command that lists background tasks</li>"
    "<li>Improved startup time in large repositories</li></ul>"
)
CLAUDE_CODE_PATCH_NOTES = "<h2>2.4.1</h2><ul><li>Fixed scrolling in long transcripts</li></ul>"
CLAUDE_CODE_SECURITY_NOTES = (
    "<h2>2.4.2</h2><ul><li>Improved error message for expired logins</li>"
    "<li>Security fix: permission prompts are no longer skipped for piped shell commands"
    "</li></ul>"
)
TAILSCALE_NOTES = (
    '<p>Please refer to the changelog available at <a href="https://tailscale.com/changelog">'
    "https://tailscale.com/changelog</a></p>"
)
TAILSCALE_SECURITY_NOTES = (
    '<p>Please refer to the changelog available at <a href="https://tailscale.com/changelog">'
    "https://tailscale.com/changelog</a></p>"
    "<p>This release fixes CVE-2026-99001, a local privilege escalation in the Windows "
    "service.</p>"
)
NTFY_NOTES = (
    "<p>This release adds per-topic message templates and fixes a few web app bugs. "
    "Thanks to everyone who tested the beta.</p>"
    "<p><strong>Features:</strong></p><ul><li>Message templates per topic "
    '(<a href="https://github.com/binwiederhier/ntfy/issues/9001">#9001</a>)</li></ul>'
    "<p><strong>Bug fixes + maintenance:</strong></p><ul><li>Bump Go to 1.27</li></ul>"
)
RUFF_NOTES = (
    "<h2>Release Notes</h2><h3>Preview features</h3><ul>"
    "<li>[<code>flake8-fixture</code>] Add a rule for unused loop variables in comprehensions "
    '(<a href="https://github.com/astral-sh/ruff/pull/30001">#30001</a>)</li></ul>'
    "<h3>Bug fixes</h3><ul><li>Fix a panic on empty f-strings "
    '(<a href="https://github.com/astral-sh/ruff/pull/30002">#30002</a>)</li></ul>'
    '<h2>Contributors</h2><ul><li><a href="https://github.com/fixture-a">@fixture-a</a></li>'
    "</ul>"
)
COMFYUI_NOTES = (
    "<h2>What's Changed</h2><ul>"
    "<li>Bump comfyui-frontend-package to 1.40.2 by @fixture-bot in "
    "https://github.com/comfyanonymous/ComfyUI/pull/20001</li>"
    "<li>Add support for the fixture video model with tiled VAE decoding by @fixture-c in "
    "https://github.com/comfyanonymous/ComfyUI/pull/20002</li></ul>"
    "<p><strong>Full Changelog</strong>: "
    "https://github.com/comfyanonymous/ComfyUI/compare/v0.9.0...v0.9.1</p>"
)
HOSTILE_NOTES = (
    "<script>alert('pwned')</script><style>body{display:none}</style>"
    "<h2>What's Changed</h2>"
    '<ul><li><img src=x onerror="alert(1)">Adds <b>bold</b> &lt;tag&gt; support '
    "&amp; more</li></ul>"
)


def entry(repo: str, tag: str, when: datetime, notes: str, title: str | None = None) -> str:
    stamp = when.strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        "<entry>"
        f"<id>tag:github.com,2008:Repository/1/{escape(tag)}</id>"
        f"<updated>{stamp}</updated>"
        f'<link rel="alternate" type="text/html" '
        f'href="https://github.com/{repo}/releases/tag/{escape(tag)}"/>'
        f"<title>{escape(title or tag)}</title>"
        f'<content type="html">{escape(notes)}</content>'
        "<author><name>fixture-maintainer</name></author>"
        '<media:thumbnail height="30" width="30" '
        'url="https://avatars.githubusercontent.com/u/1?s=60&amp;v=4"/>'
        "</entry>"
    )


def atom(repo: str, entries: list[str]) -> bytes:
    owner = repo.split("/")[0]
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/" '
        'xml:lang="en-US">'
        f"<id>tag:github.com,2008:https://github.com/{repo}/releases</id>"
        f'<link type="text/html" rel="alternate" href="https://github.com/{repo}/releases"/>'
        f'<link type="application/atom+xml" rel="self" '
        f'href="https://github.com/{repo}/releases.atom"/>'
        f"<title>Release notes from {owner}</title>"
        f"<updated>{NOW.strftime('%Y-%m-%dT%H:%M:%SZ')}</updated>"
        f"{''.join(entries)}</feed>"
    ).encode()


SPECS = {
    "ollama/ollama": RepoSpec("ollama/ollama", "Ollama"),
    "anthropics/claude-code": RepoSpec("anthropics/claude-code", "Claude Code", True),
    "tailscale/tailscale": RepoSpec("tailscale/tailscale", "Tailscale"),
    "binwiederhier/ntfy": RepoSpec("binwiederhier/ntfy", "ntfy"),
    "astral-sh/ruff": RepoSpec("astral-sh/ruff", "Ruff"),
    "comfyanonymous/ComfyUI": RepoSpec("comfyanonymous/ComfyUI", "ComfyUI"),
}


def stack_feeds() -> dict[str, bytes]:
    """One realistic feed per seed repo, keyed by feed URL."""
    feeds = {
        "ollama/ollama": [
            entry("ollama/ollama", "v0.30.1", ago(hours=5), OLLAMA_NOTES),
            entry("ollama/ollama", "v0.30.1-rc1", ago(hours=20), OLLAMA_NOTES),
            entry("ollama/ollama", "v0.30.0", ago(days=9), OLLAMA_NOTES),
        ],
        "anthropics/claude-code": [
            entry("anthropics/claude-code", "v2.4.1", ago(hours=2), CLAUDE_CODE_PATCH_NOTES),
            entry("anthropics/claude-code", "v2.4.0", ago(hours=10), CLAUDE_CODE_NOTES),
        ],
        "tailscale/tailscale": [
            entry("tailscale/tailscale", "v1.96.2", ago(hours=7), TAILSCALE_NOTES),
        ],
        "binwiederhier/ntfy": [
            entry("binwiederhier/ntfy", "v2.20.0", ago(hours=12), NTFY_NOTES),
        ],
        "astral-sh/ruff": [
            entry("astral-sh/ruff", "0.16.5", ago(hours=3), RUFF_NOTES),
        ],
        "comfyanonymous/ComfyUI": [
            entry("comfyanonymous/ComfyUI", "v0.9.1", ago(hours=1, days=1), COMFYUI_NOTES),
        ],
    }
    return {SPECS[r].feed_url: atom(r, e) for r, e in feeds.items()}


def transport(routes: dict[str, httpx.Response | bytes], seen: list[str] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if seen is not None:
            seen.append(url)
        found = routes.get(url)
        if found is None:
            return httpx.Response(404)
        return found if isinstance(found, httpx.Response) else httpx.Response(200, content=found)

    return httpx.MockTransport(handler)


def fetch(specs: list[RepoSpec], routes, seen=None) -> list[RepoResult]:
    async def go():
        async with httpx.AsyncClient(transport=transport(routes, seen)) as client:
            return await fetch_releases(specs, client)

    return asyncio.run(go())


def results_for(feeds: dict[str, bytes] | None = None) -> list[RepoResult]:
    return fetch(list(SPECS.values()), feeds or stack_feeds())


def release(repo, tag, when, notes="<ul><li>Improves the fixture pipeline</li></ul>"):
    return Release(repo, tag, f"https://github.com/{repo}/releases/tag/{tag}", when, notes)


def result(repo, *releases, major_minor_only=False) -> RepoResult:
    return RepoResult(RepoSpec(repo, repo.split("/")[1], major_minor_only), list(releases))


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "t.db")
    database.connect()
    yield database
    database.close()


# --- config -------------------------------------------------------------------


def test_seed_file_lists_the_six_repos():
    specs = load_repos(REPO_ROOT / "config" / "stack-releases.toml")
    assert [s.repo for s in specs] == list(SPECS)
    assert not any(s.major_minor_only for s in specs)
    assert all(s.feed_url.startswith("https://github.com/") for s in specs)


def test_load_repos_skips_bad_entries_and_defaults_name(tmp_path, caplog):
    path = tmp_path / "r.toml"
    path.write_text(
        '[[repo]]\nrepo = "a/b"\n'
        '[[repo]]\nrepo = "evil.example/x/y"\n'
        '[[repo]]\nrepo = "../etc"\n'
        '[[repo]]\nrepo = "c/d"\nname = "Dee"\nmajor_minor_only = "yes"\n'
        '[[repo]]\nrepo = "A/B"\n'
        "[[repo]]\nname = 'no repo'\n",
        encoding="utf-8",
    )
    specs = load_repos(path)
    assert specs == [RepoSpec("a/b", "a/b"), RepoSpec("c/d", "Dee", False)]
    assert "invalid repo" in caplog.text
    assert load_repos(tmp_path / "missing.toml") == []
    (tmp_path / "bad.toml").write_text("[[repo]\n", encoding="utf-8")
    assert load_repos(tmp_path / "bad.toml") == []


def test_settings_from_env(monkeypatch, tmp_path):
    monkeypatch.delenv("STACK_RELEASES_FILE", raising=False)
    monkeypatch.delenv("STACK_RELEASES_MAX", raising=False)
    config = load_config()
    assert config.stack_releases_file == Path("config/stack-releases.toml")
    assert config.stack_releases_max == 8
    monkeypatch.setenv("STACK_RELEASES_FILE", str(tmp_path / "mine.toml"))
    monkeypatch.setenv("STACK_RELEASES_MAX", "0")
    config = load_config()
    assert config.stack_releases_file == tmp_path / "mine.toml"
    assert config.stack_releases_max == 0


# --- tags ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "tag, version",
    [
        ("v1.2.3", (1, 2, 3)),
        ("1.2.3", (1, 2, 3)),
        ("ntfy-v2.20.0", (2, 20, 0)),
        ("v0.9", (0, 9, None)),
        ("latest", None),
    ],
)
def test_parse_version(tag, version):
    assert parse_version(tag) == version


@pytest.mark.parametrize(
    "tag, pre",
    [
        ("v0.30.1-rc1", True),
        ("v1.0.0-beta.2", True),
        ("2.0.0-alpha", True),
        ("v1.2.3.dev4", True),
        ("v3.0.0-preview", True),
        ("nightly", True),
        ("v1.2.3-nightly.20261208", True),
        ("v1.2.3", False),
        ("devtools-v1.2.3", False),  # the name prefix is not the version
        ("prefect-v2.0.0", False),
    ],
)
def test_prerelease_tags(tag, pre):
    assert is_prerelease(tag) is pre


# --- highlights ---------------------------------------------------------------


@pytest.mark.parametrize(
    "notes, expected",
    [
        (OLLAMA_NOTES, "Ollama now loads vision models with less memory on multi-GPU systems"),
        (CLAUDE_CODE_NOTES, "Added a /fixture command that lists background tasks"),
        (TAILSCALE_NOTES, ""),
        (NTFY_NOTES, "This release adds per-topic message templates and fixes a few web app bugs."),
        (RUFF_NOTES, "[flake8-fixture] Add a rule for unused loop variables in comprehensions"),
        (COMFYUI_NOTES, "Add support for the fixture video model with tiled VAE decoding"),
        ("", ""),
        ("<h2>What's Changed</h2><p>https://example.test/x</p>", ""),
        ("<ul><li>Bump version to 1.2.4</li><li>Release v1.2.4</li></ul>", ""),
    ],
)
def test_highlight_in_each_note_style(notes, expected):
    assert highlight(notes) == expected


def test_highlight_is_plain_text_without_script_and_cut_to_20_words():
    text = highlight(HOSTILE_NOTES)
    assert text == "Adds bold <tag> support & more"
    assert "alert" not in text and "display" not in text
    long = "<p>" + " ".join(f"word{i}" for i in range(40)) + "</p>"
    cut = highlight(long)
    assert len(cut.split()) == 20 and cut.endswith("…")


def test_security_highlight_is_the_matching_line():
    assert highlight(CLAUDE_CODE_SECURITY_NOTES, security=True).startswith("Security fix:")
    assert highlight(TAILSCALE_SECURITY_NOTES, security=True).startswith(
        "This release fixes CVE-2026-99001"
    )


@pytest.mark.parametrize(
    "notes, security",
    [
        ("<p>Fixes CVE-2026-12345 in the parser</p>", True),
        ("<p>See GHSA-abcd-1234-wxyz for details</p>", True),
        ("<p>This is a security release.</p>", True),
        ("<p>Includes security fixes for the web app</p>", True),
        ("<p>Patches a vulnerability in token checks</p>", True),
        ("<p>Several vulnerabilities fixed</p>", True),
        ("<h3>Security fix</h3><p>Details below</p>", True),  # a heading still counts
        ("<p>Improves the security docs</p>", False),
        ("<script>/* CVE-2026-12345 */</script><p>Nothing here</p>", False),
    ],
)
def test_security_detection(notes, security):
    assert release("a/b", "v1.0.0", NOW, notes).security is security


# --- fetch --------------------------------------------------------------------


def test_fetches_every_seed_repo_and_one_failure_does_not_spread():
    feeds = stack_feeds()
    feeds[SPECS["tailscale/tailscale"].feed_url] = httpx.Response(500)
    results = results_for(feeds)
    by_repo = {r.spec.repo: r for r in results}
    assert [r.spec.repo for r in results] == list(SPECS)
    assert not by_repo["tailscale/tailscale"].ok
    assert all(r.ok for r in results if r.spec.repo != "tailscale/tailscale")
    tags = [x.tag for x in by_repo["ollama/ollama"].releases]
    assert tags == ["v0.30.1", "v0.30.1-rc1", "v0.30.0"]
    first = by_repo["ollama/ollama"].releases[0]
    assert first.url == "https://github.com/ollama/ollama/releases/tag/v0.30.1"
    assert first.published == ago(hours=5)


def test_three_megabyte_feed_fails(monkeypatch):
    spec = SPECS["ollama/ollama"]
    padding = "<p>" + "x" * (3 * 1024 * 1024) + "</p>"
    big = atom(spec.repo, [entry(spec.repo, "v1.0.0", ago(hours=1), padding)])
    # With and without a Content-Length header (a streamed body is capped too).
    assert not fetch([spec], {spec.feed_url: big})[0].ok

    def chunks():
        for i in range(0, len(big), 65536):
            yield big[i : i + 65536]

    streamed = httpx.Response(200, content=chunks())
    assert "content-length" not in streamed.headers
    assert not fetch([spec], {spec.feed_url: streamed})[0].ok


def test_invalid_xml_fails_but_empty_feed_is_fine():
    spec = SPECS["ollama/ollama"]
    whole = atom(spec.repo, [entry(spec.repo, "v1.0.0", ago(hours=1), OLLAMA_NOTES)] * 2)
    assert not fetch([spec], {spec.feed_url: whole[: len(whole) // 2]})[0].ok
    assert not fetch([spec], {spec.feed_url: b"<html>not a feed"})[0].ok
    empty = fetch([spec], {spec.feed_url: atom(spec.repo, [])})[0]
    assert empty.ok and empty.releases == []


def test_redirect_to_another_host_is_refused():
    spec = SPECS["ollama/ollama"]
    seen: list[str] = []
    routes = {
        spec.feed_url: httpx.Response(
            302, headers={"Location": "https://evil.example/ollama.atom"}
        ),
        "https://evil.example/ollama.atom": stack_feeds()[spec.feed_url],
    }
    assert not fetch([spec], routes, seen)[0].ok
    assert seen == [spec.feed_url]  # the other host is never contacted
    # Nor plain http on github.com.
    routes = {
        spec.feed_url: httpx.Response(
            301, headers={"Location": "http://github.com/ollama/ollama/releases.atom"}
        )
    }
    seen.clear()
    assert not fetch([spec], routes, seen)[0].ok
    assert seen == [spec.feed_url]


def test_renamed_repo_redirect_within_github_is_followed():
    spec = RepoSpec("fixture-old/tool", "Tool")
    new = "https://github.com/fixture-new/tool/releases.atom"
    routes = {
        spec.feed_url: httpx.Response(301, headers={"Location": "/fixture-new/tool/releases.atom"}),
        new: atom("fixture-new/tool", [entry("fixture-new/tool", "v3.1.0", ago(hours=2), "")]),
    }
    seen: list[str] = []
    [res] = fetch([spec], routes, seen)
    assert res.ok and seen == [spec.feed_url, new]
    assert res.releases[0].url == "https://github.com/fixture-new/tool/releases/tag/v3.1.0"


def test_redirect_loop_fails():
    spec = SPECS["ollama/ollama"]
    routes = {spec.feed_url: httpx.Response(302, headers={"Location": spec.feed_url})}
    assert not fetch([spec], routes)[0].ok


def test_slow_repo_times_out_alone(monkeypatch):
    monkeypatch.setattr(rel, "FETCH_TIMEOUT", 0.2)
    feeds = stack_feeds()
    slow_url = SPECS["astral-sh/ruff"].feed_url

    async def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == slow_url:
            await asyncio.sleep(5)
        return httpx.Response(200, content=feeds[str(request.url)])

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await fetch_releases(list(SPECS.values()), client)

    results = asyncio.run(go())
    assert [r.spec.repo for r in results if not r.ok] == ["astral-sh/ruff"]


def test_entry_link_off_github_gives_no_url():
    spec = SPECS["ollama/ollama"]
    body = atom(spec.repo, [entry(spec.repo, "v1.0.0", ago(hours=1), "")]).replace(
        b"https://github.com/ollama/ollama/releases/tag/v1.0.0", b"javascript:alert(1)"
    )
    [res] = fetch([spec], {spec.feed_url: body})
    assert res.releases[0].tag == "v1.0.0" and res.releases[0].url == ""


# --- selection ------------------------------------------------------------------


def test_seed_feeds_first_run():
    lines = select(results_for(), {}, NOW, 8)
    assert [(line["name"], line["version"], line["more"]) for line in lines] == [
        ("Ruff", "0.16.5", 0),
        ("Ollama", "v0.30.1", 0),
        ("Tailscale", "v1.96.2", 0),
        ("Claude Code", "v2.4.0", 0),
        ("ntfy", "v2.20.0", 0),
    ]
    by_name = {line["name"]: line for line in lines}
    # First run: only the last 24 h (ComfyUI's release is 25 h old).
    assert "ComfyUI" not in by_name
    # Prerelease skipped, so Ollama is one release; patch skipped for claude-code.
    assert by_name["Claude Code"]["highlight"].startswith("Added a /fixture command")
    assert by_name["Claude Code"]["age"] == "10h"
    assert by_name["Tailscale"]["highlight"] == ""
    assert not any(line["security"] for line in lines)


def test_new_since_last_shown_and_at_most_three_days():
    repo = "fixture/tool"
    res = result(
        repo,
        release(repo, "v1.4.0", ago(hours=6)),
        release(repo, "v1.3.0", ago(days=1)),
        release(repo, "v1.2.0", ago(days=2)),
        release(repo, "v1.1.0", ago(days=4)),  # over 3 days: never new
    )
    state = {repo: {"first_seen": "2026-11-01", "last_shown": None, "shown_on": None}}
    [line] = select([res], state, NOW, 8)
    assert (line["version"], line["more"], line["age"]) == ("v1.4.0", 2, "6h")
    shown_v13 = ago(days=1).isoformat()
    state[repo] = {"first_seen": "2026-11-01", "last_shown": shown_v13, "shown_on": "2026-12-07"}
    [line] = select([res], state, NOW, 8)
    assert (line["version"], line["more"]) == ("v1.4.0", 0)
    state[repo]["last_shown"] = ago(hours=6).isoformat()
    assert select([res], state, NOW, 8) == []


def test_several_releases_are_one_line_with_more():
    repo = "fixture/tool"
    res = result(
        repo,
        release(repo, "v1.2.0", ago(hours=20), "<p>Old highlight here</p>"),
        release(repo, "v1.4.0", ago(hours=2), "<p>Newest highlight here</p>"),
        release(repo, "v1.3.0", ago(hours=9), "<p>Middle highlight here</p>"),
    )
    [line] = select([res], {}, NOW, 8)
    assert line["version"] == "v1.4.0" and line["more"] == 2
    assert line["highlight"] == "Newest highlight here"
    assert line["url"].endswith("/releases/tag/v1.4.0")


def test_major_minor_only_skips_patches_but_not_security_patches():
    repo = "anthropics/claude-code"
    res = result(
        repo,
        release(repo, "v2.4.1", ago(hours=2), CLAUDE_CODE_PATCH_NOTES),
        release(repo, "v2.4.2", ago(hours=1), CLAUDE_CODE_SECURITY_NOTES),
        release(repo, "v2.5.0-rc1", ago(hours=1)),
        major_minor_only=True,
    )
    [line] = select([res], {}, NOW, 8)
    assert (line["version"], line["security"], line["more"]) == ("v2.4.2", True, 0)
    assert line["highlight"].startswith("Security fix: permission prompts")
    without = result(repo, res.releases[0], major_minor_only=True)
    assert select([without], {}, NOW, 8) == []
    assert select([result(repo, res.releases[0])], {}, NOW, 8)[0]["version"] == "v2.4.1"


def test_security_mark_uses_matching_release_and_sorts_first():
    a = result("fixture/a", release("fixture/a", "v1.0.0", ago(hours=1)))
    b = result(
        "fixture/b",
        release("fixture/b", "v2.1.0", ago(hours=3)),
        release("fixture/b", "v2.0.9", ago(hours=5), TAILSCALE_SECURITY_NOTES),
    )
    lines = select([a, b], {}, NOW, 8)
    assert [line["repo"] for line in lines] == ["fixture/b", "fixture/a"]
    assert lines[0]["security"] and lines[0]["version"] == "v2.1.0" and lines[0]["more"] == 1
    assert "CVE-2026-99001" in lines[0]["highlight"]


def test_cap_never_cuts_security():
    results = []
    for i in range(10):
        repo = f"fixture/tool{i}"
        notes = "<p>Fixes CVE-2026-1000%d in auth</p>" % i if i in (6, 8) else "<p>Adds things</p>"
        results.append(result(repo, release(repo, f"v1.{i}.0", ago(hours=i + 1), notes)))
    lines = select(results, {}, NOW, 3)
    assert [line["repo"] for line in lines] == ["fixture/tool6", "fixture/tool8", "fixture/tool0"]
    assert [line["security"] for line in lines] == [True, True, False]
    # More security lines than the cap: all of them, nothing else.
    for i in (1, 2, 3):
        results[i].releases[0] = release(
            f"fixture/tool{i}", f"v1.{i}.0", ago(hours=i + 1), "<p>A security release.</p>"
        )
    lines = select(results, {}, NOW, 3)
    assert len(lines) == 5 and all(line["security"] for line in lines)


def test_failed_repo_gives_no_line():
    res = result("fixture/a", release("fixture/a", "v1.0.0", ago(hours=1)))
    res.ok = False
    assert select([res], {}, NOW, 8) == []


# --- state ----------------------------------------------------------------------


def test_first_run_then_same_day_rerun_then_next_day(db):
    results = results_for()
    run = ReleasesRun()
    first = build(db, results, NOW, 8, run)
    assert load_state(db) == {}  # build never writes
    save_state(db, results, first, NOW)
    state = load_state(db)
    assert set(state) == set(SPECS)  # every fetched repo, shown or not
    assert state["comfyanonymous/ComfyUI"]["last_shown"] is None
    # Same-day re-run (later that morning): the same list.
    again = build(db, results, NOW + timedelta(hours=1), 8, ReleasesRun())
    assert [line["repo"] for line in again] == [line["repo"] for line in first]
    save_state(db, results, again, NOW + timedelta(hours=1))
    assert load_state(db) == state
    # Next day, same feeds: everything shown is gone; ComfyUI's release (not shown, under
    # 3 days old) appears now that the repo is past its first run.
    tomorrow = NOW + timedelta(days=1)
    lines = build(db, results, tomorrow, 8, ReleasesRun())
    assert [line["name"] for line in lines] == ["ComfyUI"]
    save_state(db, results, lines, tomorrow)
    # A re-run that next day still shows ComfyUI, and the day after nothing.
    assert [x["name"] for x in build(db, results, tomorrow, 8, ReleasesRun())] == ["ComfyUI"]
    assert build(db, results, tomorrow + timedelta(days=1), 8, ReleasesRun()) == []


def test_new_release_same_day_after_a_rerun(db):
    repo = "fixture/tool"
    base = result(repo, release(repo, "v1.0.0", ago(days=1)))
    save_state(db, [base], [], NOW - timedelta(days=5))  # first seen long ago
    v11 = release(repo, "v1.1.0", ago(hours=3))
    lines = build(db, [result(repo, v11, *base.releases)], NOW, 8, ReleasesRun())
    assert [(x["version"], x["more"]) for x in lines] == [("v1.1.0", 1)]
    save_state(db, [result(repo, v11, *base.releases)], lines, NOW)
    v12 = release(repo, "v1.2.0", NOW + timedelta(minutes=30))
    later = NOW + timedelta(hours=1)
    lines = build(db, [result(repo, v12, v11, *base.releases)], later, 8, ReleasesRun())
    assert [(x["version"], x["more"]) for x in lines] == [("v1.2.0", 2)]
    save_state(db, [result(repo, v12, v11)], lines, later)
    row = load_state(db)[repo]
    assert row["last_shown"] == v12.published.isoformat() and row["prev_shown"] is None


def test_failed_repo_state_is_untouched(db):
    results = results_for()
    save_state(db, results, select(results, {}, NOW, 8), NOW)
    before = load_state(db)
    failed = [RepoResult(r.spec, ok=False) for r in results]
    save_state(db, failed, [], NOW + timedelta(days=1))
    assert load_state(db) == before


def test_cut_line_is_not_recorded_as_shown(db):
    results = []
    for i in range(3):
        repo = f"fixture/tool{i}"
        results.append(result(repo, release(repo, "v1.0.0", ago(hours=i + 1))))
    lines = build(db, results, NOW, 1, ReleasesRun())
    save_state(db, results, lines, NOW)
    tomorrow = NOW + timedelta(days=1)
    nxt = build(db, results, tomorrow, 1, ReleasesRun())
    assert [x["repo"] for x in nxt] == ["fixture/tool1"]


def test_old_database_gains_the_table(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE articles (id INTEGER PRIMARY KEY, url TEXT UNIQUE NOT NULL, "
        "url_hash TEXT UNIQUE NOT NULL, title TEXT NOT NULL, source TEXT NOT NULL, "
        "category TEXT NOT NULL, author TEXT, published_at TEXT, fetched_at TEXT NOT NULL, "
        "full_text TEXT, summary TEXT, summary_model TEXT, content_hash TEXT);"
        "INSERT INTO articles (url, url_hash, title, source, category, fetched_at) "
        "VALUES ('https://example.test/1', 'h1', 'Old', 'Feed', 'News', '2026-11-01');"
    )
    conn.commit()
    conn.close()
    database = Database(path)
    database.connect()
    try:
        results = results_for()
        lines = build(database, results, NOW, 8, ReleasesRun())
        assert len(lines) == 5
        save_state(database, results, lines, NOW)
        assert len(load_state(database)) == 6
        assert database.conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 1
    finally:
        database.close()


def test_off_and_metadata(db):
    run = ReleasesRun(repos=6, failed=1)
    assert build(db, results_for(), NOW, 0, run) == []
    lines = build(db, results_for(), NOW, 8, run)
    assert run.metadata() == {"repos": 6, "failed": 1, "shown": len(lines), "security": 0}


# --- render ---------------------------------------------------------------------

HOSTILE_LINE = {
    "repo": "fixture/x",
    "name": "<script>alert('n')</script>",
    "version": "v1<b>",
    "url": "javascript:alert(1)",
    "security": True,
    "highlight": "<img src=x onerror=alert(1)> [bold red]markup[/bold red]",
    "age": "3h",
    "more": 2,
}


def _page(**kwargs) -> str:
    return render_dashboard(
        articles=[],
        market_data=[],
        health_checks=[],
        template_dir=REPO_ROOT / "templates",
        section_titles={},
        **kwargs,
    )


def test_page_block_after_dates_ahead_and_escaped():
    lines = select(results_for(), {}, NOW, 8)
    dates = [{"date": "2026-12-12", "text": "A vote on Dec 12", "url": "https://e.test/v"}]
    page = _page(stack=lines, dates_ahead=dates, reading=[{"title": "R", "url": "https://r"}])
    order = ("<h2>Dates ahead</h2>", "<h2>For the stack</h2>", "<h2>Reading</h2>")
    assert page.index(order[0]) < page.index(order[1]) < page.index(order[2])
    assert (
        '<a href="https://github.com/ollama/ollama/releases/tag/v0.30.1" rel="noopener">'
        "v0.30.1</a>" in page
    )
    assert "Ollama now loads vision models" in page and "10h" in page

    hostile = _page(stack=[HOSTILE_LINE])
    assert "<script>alert('n')" not in hostile and "&lt;script&gt;" in hostile
    assert 'href="javascript:' not in hostile and "v1&lt;b&gt;" in hostile
    assert "<img src=x" not in hostile
    assert '<span class="security">security</span>' in hostile and "+2 more" in hostile


def test_page_and_terminal_hide_empty_block(capsys):
    assert "For the stack" not in _page(stack=[])
    assert "For the stack" not in _page()
    render_terminal([], [], [], section_titles={}, stack=[])
    assert "For the stack" not in capsys.readouterr().out


def test_terminal_block_escapes_markup(capsys):
    render_terminal([], [], [], section_titles={}, stack=[HOSTILE_LINE])
    out = capsys.readouterr().out
    assert "For the stack" in out
    assert "[bold red]markup[/bold red]" in out  # printed literally, not interpreted
    assert "security" in out and "+2 more" in out and "3h" in out


# --- blogs ----------------------------------------------------------------------


def test_stack_blogs_are_software_feeds_in_the_reader_lane_only():
    feeds = {f["source"]: f for f in parse_feeds_md(REPO_ROOT / "docs" / "FEEDS.md")}
    lanes = load_feed_lanes(DEFAULT_LANES_PATH)
    for source, url in (
        ("Cloudflare Blog", "https://blog.cloudflare.com/rss/"),
        ("Ollama Blog", "https://ollama.com/blog/rss.xml"),
    ):
        assert feeds[source]["url"] == url
        assert feeds[source]["category"] == "Software Dev / DevOps / AI / ML"
        assert lanes.lanes_for(source) == {"reader"}
    # Release feeds are not article feeds.
    assert not any("releases.atom" in f["url"] for f in feeds.values())


# --- pipeline -------------------------------------------------------------------


def _stack_article(lanes_line: str) -> tuple[list[dict], str]:
    """The golden fixture plus one Nvidia article on its own feed, and that feed's overlay."""
    articles = copy.deepcopy(load_fixture_articles())
    articles.append(
        {
            "id": "stack-nvda",
            "category": "Stack",
            "source": "Fixture Stack",
            "published_at": "2026-01-11T08:00:00Z",
            "title": "Ollama adds support for Nvidia Blackwell GPUs in local inference",
            "text": (
                "Ollama said its runtime now supports Nvidia Blackwell graphics cards, "
                "letting local models use the newer chips without extra configuration."
            ),
        }
    )
    return articles, f'[feeds."Fixture Stack"]\nlanes = {lanes_line}\n'


def _golden() -> dict:
    return strip_ignored(json.loads(GOLDEN_PATH.read_text(encoding="utf-8")))


def test_liveness_reader_only_article_leaves_signals_identical(tmp_path, monkeypatch):
    articles, overlay = _stack_article('["reader"]')
    (tmp_path / "overlay.toml").write_text(overlay, encoding="utf-8")
    monkeypatch.setenv("MORNING_BRIEF_FEEDS_OVERLAY", str(tmp_path / "overlay.toml"))
    artifact, _ = run_pipeline_on(articles, tmp_path / "run")
    assert strip_ignored(artifact) == _golden()
    page = (tmp_path / "run" / "data" / "output" / "dashboard.html").read_text(encoding="utf-8")
    assert "Blackwell" in page  # the reader-only article is shown


def test_liveness_same_article_in_signals_lane_changes_them(tmp_path, monkeypatch):
    articles, overlay = _stack_article('["reader", "signals"]')
    (tmp_path / "overlay.toml").write_text(overlay, encoding="utf-8")
    monkeypatch.setenv("MORNING_BRIEF_FEEDS_OVERLAY", str(tmp_path / "overlay.toml"))
    artifact, _ = run_pipeline_on(articles, tmp_path / "run")
    assert strip_ignored(artifact) != _golden()
    nvda = next(s for s in artifact["signals"] if s["ticker"] == "NVDA")
    assert "fixture stack" in {p["source"] for p in nvda["provenance"]}


def _fixture_releases() -> list[RepoResult]:
    """The seed feeds, dated relative to the real clock (the pipeline uses it)."""
    now = datetime.now(timezone.utc)
    out = []
    for r in results_for():
        shifted = [
            Release(x.repo, x.tag, x.url, now - (NOW - x.published), x.notes_html)
            for x in r.releases
        ]
        out.append(RepoResult(r.spec, shifted, r.ok))
    out[2] = RepoResult(out[2].spec, ok=False)  # tailscale fails this run
    return out


def _run_with_releases(tmp_path, monkeypatch, name: str, **patches):
    """``cli run`` on the golden fixture with the release fetch stubbed; returns the workdir."""
    from src.fetchers import releases as module

    fixture = _fixture_releases()
    calls: list[list[str]] = []

    async def fake_fetch(specs, client=None):
        calls.append([s.repo for s in specs])
        return fixture

    repos_file = tmp_path / "stack.toml"
    repos_file.write_text("".join(f'[[repo]]\nrepo = "{r}"\n' for r in SPECS), encoding="utf-8")
    monkeypatch.setenv("STACK_RELEASES_FILE", str(repos_file))
    monkeypatch.setenv("STACK_RELEASES_MAX", "8")
    workdir = tmp_path / name
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(module, "fetch_releases", fake_fetch))
        for target, value in patches.items():
            stack.enter_context(mock.patch(target, value))
        try:
            artifact, stub = run_pipeline_on(load_fixture_articles(), workdir)
        except RuntimeError:
            artifact, stub = None, None
    assert calls == [list(SPECS)]
    return workdir, artifact, stub


def _open_db(workdir: Path) -> Database:
    database = Database(workdir / "data" / "morning_brief.db")
    database.connect()
    return database


def test_pipeline_shows_releases_outside_everything_else(tmp_path, monkeypatch):
    workdir, artifact, stub = _run_with_releases(tmp_path, monkeypatch, "run")
    # Signals unchanged (the golden file), no generate calls for releases.
    assert strip_ignored(artifact) == _golden()
    assert len(stub.generate_calls) == len(load_fixture_articles())
    prompts = json.dumps(stub.generate_calls)
    assert "vision models" not in prompts and "v0.30.1" not in prompts

    page = (workdir / "data" / "output" / "dashboard.html").read_text(encoding="utf-8")
    assert page.index("For the stack") > 0
    assert "releases/tag/v0.30.1" in page and "Ollama now loads vision models" in page

    status = json.loads((workdir / "data" / "last_run.json").read_text(encoding="utf-8"))
    assert status["status"] == "ok"
    assert status["releases"] == {"repos": 6, "failed": 1, "shown": 4, "security": 0}

    database = _open_db(workdir)
    try:
        urls = [a["url"] for a in database.get_todays_articles()]
        assert urls and not any("/releases/tag/" in u for u in urls)
        state = load_state(database)
        assert set(state) == set(SPECS) - {"tailscale/tailscale"}
    finally:
        database.close()


def test_failed_page_build_keeps_the_state(tmp_path, monkeypatch):
    def broken(**kwargs):
        raise RuntimeError("template exploded")

    workdir, artifact, _ = _run_with_releases(
        tmp_path, monkeypatch, "run", **{"src.main.render_dashboard": broken}
    )
    assert artifact is None  # the run failed
    status = json.loads((workdir / "data" / "last_run.json").read_text(encoding="utf-8"))
    assert status["status"] == "error"
    database = _open_db(workdir)
    try:
        assert load_state(database) == {}
        # The next run would show the same releases.
        lines = build(database, _fixture_releases(), datetime.now(timezone.utc), 8, ReleasesRun())
        assert len(lines) == 4
    finally:
        database.close()


def test_pipeline_with_releases_off_never_fetches(tmp_path, monkeypatch):
    from src.fetchers import releases as module

    async def boom(*args, **kwargs):
        raise AssertionError("fetched while off")

    monkeypatch.setenv("STACK_RELEASES_MAX", "0")
    monkeypatch.setattr(module, "fetch_releases", boom)
    run_pipeline_on(load_fixture_articles(), tmp_path / "run")
    status = json.loads((tmp_path / "run" / "data" / "last_run.json").read_text(encoding="utf-8"))
    assert status["releases"] == {"repos": 0, "failed": 0, "shown": 0, "security": 0}
    page = (tmp_path / "run" / "data" / "output" / "dashboard.html").read_text(encoding="utf-8")
    assert "For the stack" not in page


# --- per-feed age limit and highlight details ---------------------------------------------


def test_security_highlight_says_what_is_fixed():
    notes = "<p>This is a security release. Revoked readers stop getting alerts.</p>"
    assert highlight(notes, security=True) == "Revoked readers stop getting alerts."
    assert highlight("<p>This is a security release.</p>", security=True) == ""


async def test_max_age_days_leaves_out_old_and_undated_entries():
    import httpx

    from src.fetchers.rss import fetch_feed

    def item(n: int, date: str) -> str:
        return f"<item><title>Post {n}</title><link>https://blog.test/{n}</link>{date}</item>"

    def dated(days: int) -> str:
        when = datetime.now(timezone.utc) - timedelta(days=days)
        return f"<pubDate>{when:%a, %d %b %Y %H:%M:%S} +0000</pubDate>"

    items = item(1, dated(1)) + item(2, dated(400)) + item(3, "")
    xml = f'<rss version="2.0"><channel><title>B</title>{items}</channel></rss>'
    feed = {"source": "Blog", "url": "https://blog.test/rss", "category": "Dev"}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=xml))
    async with httpx.AsyncClient(transport=transport) as client:
        assert len(await fetch_feed(client, feed)) == 3
        limited = await fetch_feed(client, {**feed, "max_age_days": 3})
    assert [a.title for a in limited] == ["Post 1"]


def test_only_the_stack_blogs_have_an_age_limit():
    from src.processors.lanes import load_feed_lanes

    assert load_feed_lanes().max_age_days == {"Cloudflare Blog": 3, "Ollama Blog": 3}


def test_hostile_notes_are_handled_quickly():
    import time

    start = time.monotonic()
    for text in ("(#0" + " #0" * 5000, "(#1" + ",#1" * 5000 + "x", "fix it" + " " * 40000 + "x"):
        highlight(f"<p>Fix the parser {text}</p>")
    assert time.monotonic() - start < 2
