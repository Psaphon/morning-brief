"""visual-v2: an editorial page for phones, self-contained, readable without scripts.

Every check runs on a full fixture edition and on an empty one. All content is fictional.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import re
import shutil
import subprocess
from datetime import date
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import html5lib
import pytest
from PIL import Image

from src.publishers import page
from src.publishers.html import render_dashboard

REPO = Path(__file__).resolve().parent.parent
TEMPLATES = REPO / "templates"
HOSTILE = "\"'><script>alert(1)</script><img src=x onerror=alert(2)>&amp;`"
EVIL_URL = "javascript:alert(3)"

WORLD = "World News"
US = "US Politics"
CRYPTO = "Crypto / Web3 / ReFi"
DEV = "Software Dev / DevOps / AI / ML"
SPORTS = "Sports"
TITLES = {CRYPTO: "Crypto", DEV: "Tech and AI"}
ART_FILE = "art-0123456789ab.jpg"
LONG_URL = "https://a-very-long-subdomain.example.test/" + "path-segment/" * 8 + "end"


# --- fixture editions ---------------------------------------------------------------


def _article(i: int, cat: str, title: str, source: str, summary: str, **extra) -> dict:
    return {
        "id": i,
        "category": cat,
        "title": title,
        "source": source,
        "url": f"https://news{i}.example.test/story-{i}",
        "summary": summary,
        "score": 10 - i % 5,
        **extra,
    }


def _articles() -> list[dict]:
    return [
        _article(1, WORLD, "Port Vela dock talks resume", "Vela Wire", "Talks resumed Monday."),
        _article(2, WORLD, "Fictland ministers meet on water", "Northbay Herald", "They met."),
        _article(3, WORLD, "Harbor pilots join the strike", "Coastline Daily", "Pilots joined."),
        _article(
            4, WORLD, "Ministers meet on water", "Bay Gazette", "Same meeting.", duplicate_of=2
        ),
        _article(5, US, "Committee advances rail safety bill", "Capitol Ledger", "It advanced."),
        _article(6, US, "Governor signs budget extension", "Statehouse Report", "Signed."),
        _article(7, CRYPTO, "Stablecoin issuer posts audit", "Ledger Times", "Audit posted."),
        _article(8, CRYPTO, "Validator outage slows Quarrel", "Block Courier", "Blocks slowed."),
        _article(9, DEV, "Quillon 3.0 ships build cache", "Dev Dispatch", "Builds are faster."),
        _article(10, DEV, "Database adds vector index", "Kernel Weekly", "New index type."),
        _article(11, SPORTS, "Mariners win season opener", "Vela Sports", "Won 3-1."),
        _article(12, SPORTS, "Coach extends contract", "Vela Sports", "", teaser_only=True),
        _article(13, WORLD, "Ferry timetable changes", "Port Notices", "", teaser_only=True),
    ]


def _segments() -> list[dict]:
    world_text = (
        "Dock workers in Port Vela returned to the table on Monday after twelve days. "
        "Both sides said the talks were serious.[[1]] Harbor pilots joined the strike "
        "on Sunday, which stopped the last ferries.[[3,1]]\n\n"
        "Fictland's ministers met on the water treaty, which runs out on December 12.[[2]] "
        f"The draft is posted at {LONG_URL} and names "
        "Llanfairpwllgwyngyllgogerychwyndrobwllllantysiliogogogoch as the venue.[[2,99]]"
    )
    return [
        {
            "kind": "story",
            "slug": "harbor-strike",
            "title": "Harbor strike",
            "category": WORLD,
            "day": 12,
            "background": "Dock workers walked out over pay on November 27.",
            "text": "Talks resumed.",
            "cited_text": "Talks resumed on Monday with a mediator in the room.[[1]]",
            "source_article_ids": [1],
            "writer": "claude",
            "sources": [{"id": 1, "title": "Port Vela dock talks resume", "source": "Vela Wire"}],
        },
        {
            "topic": WORLD,
            "text": "World text.",
            "cited_text": world_text,
            "source_article_ids": [1, 3, 2],
            "writer": "claude",
        },
        {
            "topic": US,
            "text": "US text.",
            "cited_text": "A committee advanced the rail safety bill by a vote of 14 to 9.[[5]] "
            "The governor signed a budget extension through March.[[6]]",
            "source_article_ids": [5, 6],
            "writer": "claude",
        },
        {
            "topic": CRYPTO,
            "text": "Crypto text.",
            "cited_text": "A stablecoin issuer posted its reserve audit.[[7]] "
            "A validator outage slowed blocks on Quarrel for two hours.[[8]]",
            "source_article_ids": [7, 8],
            "writer": "local fallback",
        },
        {
            "topic": DEV,
            "text": "Dev text.",
            "cited_text": "Quillon 3.0 ships a build cache.[[9]] A database added a vector "
            "index type.[[10]]",
            "source_article_ids": [9, 10],
            "writer": "claude",
        },
        {
            "topic": SPORTS,
            "text": "Sports text.",
            "cited_text": "The Mariners won their season opener 3-1.[[11]]",
            "source_article_ids": [11],
            "writer": "claude",
        },
    ]


def _economy() -> dict:
    from src.economy.glance import build_glance
    from tests.test_economy import CFG, TODAY, daily_points, monthly_rows, rows, stored_all

    stored = stored_all(
        treasury_10y=rows(daily_points(TODAY, 5.01, 4.89)),
        LNS14000000=monthly_rows(date(2026, 11, 1), 4.0, 4.1, new_today=True),
    )
    return build_glance(stored, CFG, TODAY)


def full_edition() -> dict[str, Any]:
    """render_dashboard keyword arguments for a full, fictional edition."""
    return {
        "articles": _articles(),
        "market_data": [
            {"symbol": "BTC", "value": 67432.5, "change_pct": 2.35, "data_type": "crypto_price"},
            {"symbol": "ETH", "value": 3120.0, "change_pct": -1.2, "data_type": "crypto_price"},
            {"value": 12.0, "data_type": "gas_price"},
        ],
        "health_checks": [
            {"name": "Ollama", "is_up": True, "response_ms": 42.0},
            {"name": "Museum API", "is_up": False, "response_ms": None},
        ],
        "art": {
            "image_file": ART_FILE,
            "width": 1200,
            "height": 900,
            "title": "Boats at Dusk",
            "artist": "Dora Madeup",
            "date": "1891",
            "medium": "Oil on canvas",
            "credit": "The Metropolitan Museum of Art",
            "source_url": "https://www.metmuseum.org/art/collection/search/1",
            "theme": "Harbors, for a week of dock news",
            "note": "Small boats wait for the tide under a low evening sky.",
            "alt": "Small boats in a harbor at dusk",
        },
        "briefing": "Plain briefing text.",
        "briefing_segments": _segments(),
        "hmac_key": "00" * 32,
        "brief_id": "2026-12-09",
        "contact_email": "operator@example.test",
        "reading": [
            {
                "title": "How harbors set pilot rotas",
                "domain": "longreads.example.test",
                "why": "Explains the pilots' role in the strike.",
                "url": "https://longreads.example.test/pilots",
            }
        ],
        "section_titles": TITLES,
        "dates_ahead": [
            {
                "date": "2026-12-12",
                "text": "The Fictland water treaty runs out.",
                "url": "https://news2.example.test/story-2",
                "source": "Northbay Herald",
                "also": [{"url": "https://b.example.test/2", "source": "Bay Gazette"}],
            }
        ],
        "stack": [
            {
                "name": "Quillon",
                "version": "v3.0.0",
                "url": "https://releases.example.test/quillon/v3.0.0",
                "security": True,
                "highlight": "Adds a build cache",
                "age": "2 days ago",
                "more": 1,
            }
        ],
        "economy": _economy(),
        "template_dir": TEMPLATES,
    }


def empty_edition() -> dict[str, Any]:
    return {
        "articles": [],
        "market_data": [],
        "health_checks": [],
        "section_titles": {},
        "template_dir": TEMPLATES,
    }


def _hostile(value: Any, key: str = "") -> Any:
    """Every text field replaced by hostile markup; URLs by a javascript: URL."""
    keep = {"date", "image_file", "data_type", "frequency", "kind", "points", "category"}
    if isinstance(value, dict):
        return {k: _hostile(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_hostile(v, key) for v in value]
    if not isinstance(value, str) or key in keep:
        return value
    if key in ("url", "source_url"):
        return EVIL_URL
    if key == "cited_text":
        return f"{HOSTILE} [[1]]\n\n{HOSTILE}"
    return HOSTILE


def hostile_edition() -> dict[str, Any]:
    ed = full_edition()
    out = {k: _hostile(copy.deepcopy(v)) for k, v in ed.items() if k not in ("template_dir",)}
    econ = ed["economy"]
    econ["read"] = [HOSTILE]
    econ["source"] = HOSTILE
    for ind in econ["indicators"]:
        ind["label"] = ind["date_label"] = ind["value_label"] = HOSTILE
    out.update(
        economy=econ,
        hmac_key=ed["hmac_key"],
        brief_id=ed["brief_id"],
        section_titles={WORLD: HOSTILE},
        template_dir=TEMPLATES,
    )
    out["art"]["image_file"] = ART_FILE
    return out


EDITIONS = {"full": full_edition, "empty": empty_edition}


@pytest.fixture(params=sorted(EDITIONS))
def edition(request) -> tuple[str, dict[str, Any]]:
    return request.param, EDITIONS[request.param]()


# --- parsing helpers ----------------------------------------------------------------


class Parsed(HTMLParser):
    """Elements, inline scripts and styles, and the text a reader sees without scripts."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.elements: list[tuple[str, dict[str, str | None]]] = []
        self.scripts: list[tuple[dict[str, str | None], str]] = []
        self.styles: list[str] = []
        self._text: list[str] = []
        self._raw: tuple[str, dict, list[str]] | None = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        self.elements.append((tag, a))
        if tag in ("script", "style"):
            self._raw = (tag, a, [])

    def handle_endtag(self, tag):
        if self._raw and tag == self._raw[0]:
            kind, attrs, buf = self._raw
            if kind == "script":
                self.scripts.append((attrs, "".join(buf)))
            else:
                self.styles.append("".join(buf))
            self._raw = None

    def handle_data(self, data):
        if self._raw:
            self._raw[2].append(data)
        else:
            self._text.append(data)

    @property
    def text(self) -> str:
        return " ".join(" ".join(self._text).split())

    def all(self, tag: str, **attrs: str) -> list[dict]:
        out = []
        for t, a in self.elements:
            if t != tag:
                continue
            if all(
                (v is True and k in a) or (v is not True and k in a and v in (a[k] or "").split())
                for k, v in attrs.items()
            ):
                out.append(a)
        return out

    def ids(self) -> list[str]:
        return [a["id"] for _, a in self.elements if a.get("id")]


def _norm(text: str) -> str:
    return " ".join(text.split())


def render(ed: dict[str, Any], **kw) -> str:
    return render_dashboard(**{**ed, **kw})


def _css() -> str:
    return (TEMPLATES / "page.css").read_text()


def _vars(block: str) -> dict[str, str]:
    return dict(re.findall(r"--([a-z-]+):\s*(#[0-9a-fA-F]{6})\s*;", block))


def _themes() -> dict[str, dict[str, str]]:
    css = _css()
    light = _vars(css[css.index(":root {") : css.index("}", css.index(":root {"))])
    dark_at = css.index("@media (prefers-color-scheme: dark)")
    dark = _vars(css[dark_at : css.index("}", dark_at)])
    print_at = css.index("@media print")
    printed = _vars(css[print_at : css.index("}", print_at)])
    return {"light": light, "dark": {**light, **dark}, "print": {**light, **printed}}


def _luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


TEXT_VARS = ("text", "muted", "accent")
BG_VARS = ("bg", "bg-soft")


# --- 1. self-contained ----------------------------------------------------------------


def _is_local(url: str) -> bool:
    return not re.match(r"^(?:[a-z][a-z0-9+.-]*:|//)", url.strip(), re.I)


def test_no_external_src_stylesheet_font_or_script(edition):
    _, ed = edition
    doc = Parsed(render(ed))
    for tag, attrs in doc.elements:
        for name in ("src", "srcset", "poster", "data", "action", "formaction", "background"):
            if attrs.get(name):
                assert _is_local(attrs[name]), (tag, name, attrs[name])
        if tag == "link":
            assert _is_local(attrs.get("href") or ""), attrs
        if tag == "image" or tag == "use":
            assert _is_local(attrs.get("href") or attrs.get("xlink:href") or "")
    for css in doc.styles:
        assert "@import" not in css
        for url in re.findall(r"url\(\s*['\"]?([^'\")]*)", css):
            assert _is_local(url) and url.startswith("fonts/"), url
    assert len([s for a, s in doc.scripts if a.get("type") != "application/json"]) == 1
    assert all(not a.get("src") for a, _ in doc.scripts)
    assert not [a for _, a in doc.elements if "style" in a]  # no inline style attributes


# --- 2. contrast and colour -------------------------------------------------------------


@pytest.mark.parametrize("theme", ["light", "dark", "print"])
def test_contrast_of_every_text_and_background_pair(theme):
    colours = _themes()[theme]
    for fg in TEXT_VARS:
        for bg in BG_VARS:
            ratio = _contrast(colours[fg], colours[bg])
            assert ratio >= 4.5, (theme, fg, bg, round(ratio, 2))


def test_every_colour_is_a_variable_and_text_uses_text_variables():
    css = _css()
    body = re.sub(r"--[a-z-]+:\s*#[0-9a-fA-F]{6};", "", css)
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", body)
    for value in re.findall(r"(?<![-\w])color:\s*([^;}]+)", body):
        assert value.strip() in {f"var(--{v})" for v in TEXT_VARS} | {"inherit"}, value
    for value in re.findall(r"(?<![-\w])background(?:-color)?:\s*([^;}]+)", body):
        assert value.strip() in {f"var(--{v})" for v in BG_VARS}, value
    assert "@media (prefers-color-scheme: dark)" in css


# --- 3. weight ----------------------------------------------------------------------------


def _art_jpeg(path: Path) -> None:
    img = Image.effect_noise((1200, 900), 40).convert("RGB")
    img.save(path, "JPEG", quality=70)


def test_page_fonts_and_art_within_budget(edition, tmp_path):
    name, ed = edition
    out = tmp_path / "out" / "dashboard.html"
    out.parent.mkdir()
    _art_jpeg(out.parent / ART_FILE)
    html = render(ed, output_path=out)
    weight = page.page_weight(html, out.parent)
    assert weight["total"] <= 1024 * 1024, weight
    assert weight["fonts"] <= 150 * 1024
    if name == "full":
        assert weight["fonts"] > 0 and weight["art"] > 0
    assert (out.parent / "fonts" / "OFL.txt").is_file()


def test_over_budget_logs_a_warning(tmp_path, caplog):
    out = tmp_path / "dashboard.html"
    with caplog.at_level(logging.WARNING, logger="src.publishers.page"):
        render(full_edition(), output_path=out, page_max_kb=1)
    assert any("PAGE_MAX_KB=1" in r.getMessage() for r in caplog.records)


def test_fonts_are_small_licensed_and_renamed():
    fonts = sorted((TEMPLATES / "fonts").glob("*.woff2"))
    assert [f.name for f in fonts] == [
        "brief-serif-italic.woff2",
        "brief-serif-regular.woff2",
        "brief-serif-semibold.woff2",
    ]
    assert sum(f.stat().st_size for f in fonts) <= 150 * 1024
    assert all(f.read_bytes()[:4] == b"wOF2" for f in fonts)
    licence = (TEMPLATES / "fonts" / "OFL.txt").read_text()
    assert "SIL OPEN FONT LICENSE Version 1.1" in licence and "Reserved Font Name" in licence
    css = _css()
    assert css.count('font-family: "Brief Serif"') == 3
    for weight, style in (("400", "normal"), ("600", "normal"), ("400", "italic")):
        assert f"font-style: {style}; font-weight: {weight};" in css


def test_sync_fonts_copies_only_changes(tmp_path):
    dest = tmp_path / "fonts"
    assert len(page.sync_fonts(TEMPLATES / "fonts", dest)) >= 4
    assert page.sync_fonts(TEMPLATES / "fonts", dest) == []
    (dest / "OFL.txt").write_text("changed")
    assert page.sync_fonts(TEMPLATES / "fonts", dest) == ["OFL.txt"]


# --- 4. order -----------------------------------------------------------------------------


FULL_ORDER = [
    "economy",
    "sec-world-news",
    "sec-us-politics",
    "sec-crypto-web3-refi",
    "sec-software-dev-devops-ai-ml",
    "dates-ahead",
    "stack",
    "reading",
    "art",
    "sec-sports",
    "headlines",
]


def test_order_of_blocks_and_section_bar(edition):
    name, ed = edition
    html = render(ed)
    doc = Parsed(html)
    blocks = [a["id"] for a in doc.all("section", **{"class": "block"})]
    assert blocks == (FULL_ORDER if name == "full" else [])
    bar = [a["href"][1:] for a in doc.all("a") if a.get("href", "").startswith("#sec")]
    nav = re.search(r'<nav class="bar".*?</nav>', html, re.S)
    if name == "full":
        hrefs = re.findall(r'href="#([^"]+)"', nav.group(0))
        assert hrefs == FULL_ORDER
        # Stories come first in their section; masthead before everything.
        assert html.index('id="story-harbor-strike"') < html.index('id="sec-world-news-text"')
        assert html.index('class="masthead"') < html.index('class="bar"')
        tail = [html.index(s) for s in ('id="headlines"', "Crypto prices", "Service health")]
        assert tail == sorted(tail) and tail[-1] < html.index("<footer")
    else:
        assert nav is None and bar == []  # empty blocks vanish, also from the bar
        assert "Nothing in this edition yet." in html


def test_sports_and_headlines_start_collapsed_and_every_other_block_open():
    doc = Parsed(render(full_edition()))
    details = [a for a in doc.all("details") if a.get("data-name") is not None]
    assert len(details) == len(FULL_ORDER)
    closed = [a["data-name"] for a in details if "open" not in a]
    assert closed == [SPORTS, "headlines"]


def test_bar_shows_reading_times_and_44px_targets():
    html = render(full_edition())
    nav = re.search(r'<nav class="bar".*?</nav>', html, re.S).group(0)
    labels = re.findall(r'<a href="#[^"]+">([^<]+)<span class="mins"> · (\d+) min</span>', nav)
    assert ("Crypto", "1") in labels and ("Economy", "1") in labels
    assert len(labels) == len(FULL_ORDER)
    css = _css()
    assert "min-height: 44px" in css[css.index(".bar a {") :].split("}")[0]
    assert "position: sticky" in css and "overflow-x: auto" in css
    assert "scroll-margin-top: 1rem" in css
    assert "scroll-padding-top: var(--bar-space)" in css


def test_reading_minutes_counts_words_not_markup():
    words = " ".join(["word"] * 231)
    assert page.reading_minutes(f"<p>{words}</p>") == 2
    hidden = f"<p>one</p><details data-noread><summary>x</summary><p>{words}</p></details>"
    assert page.reading_minutes(hidden) == 1
    assert page.reading_minutes("<svg><title>" + words + "</title></svg>") == 1


# --- 5. masthead --------------------------------------------------------------------------


def test_masthead_title_date_summary_and_utc_time():
    html = render(full_edition())
    head = html[html.index('<header class="masthead">') : html.index("</header>")]
    assert "<h1>Morning Brief</h1>" in head
    assert re.search(r'<time datetime="\d{4}-\d\d-\d\d">\w+day, \w+ \d+, \d{4}</time>', head)
    assert (
        '<p class="dek">Dock workers in Port Vela returned to the table on Monday after '
        "twelve days.</p>" in head
    )
    assert re.search(r'<time class="local-time" datetime="\d{4}-\d\d-\d\dT\d\d:\d\dZ">', head)
    empty = render(empty_edition())
    assert 'class="dek"' not in empty


@pytest.mark.parametrize(
    "text, expected",
    [
        ("One. Two.", "One."),
        ("The U.S. Senate met. Then left.", "The U.S. Senate met."),
        ("Mr. Okafor spoke on Dec. 4 at noon. Later, rain.", "Mr. Okafor spoke on Dec. 4 at noon."),
        ('He said "stop." Then he left.', 'He said "stop."'),
        ("No ending here", "No ending here"),
        ("Prices rose 2.5 percent. Rents too.", "Prices rose 2.5 percent."),
        (" ".join(["word"] * 26) + ".", ""),
        (" ".join(["word"] * 25) + ".", " ".join(["word"] * 25) + "."),
        ("", ""),
    ],
)
def test_first_sentence(text, expected):
    assert page.first_sentence(text) == expected


def test_first_sentence_is_linear_on_hostile_input():
    import time

    start = time.perf_counter()
    page.first_sentence(". " * 50_000 + "a" * 50_000 + "." * 50_000)
    assert time.perf_counter() - start < 1.0


# --- 6. text without scripts, citations, ids ------------------------------------------------


def _paragraph_texts(ed: dict) -> list[str]:
    from src.publishers.html import build_cited_sections

    by_id = {str(a["id"]): a for a in ed["articles"]}
    out = []
    for sec in build_cited_sections(ed.get("briefing_segments"), by_id):
        for para in sec["paragraphs"]:
            out.append(_norm("".join(p.get("text", "") for p in para)))
    return out


def test_full_text_of_every_section_without_scripts(edition):
    name, ed = edition
    html = render(ed)
    text = Parsed(re.sub(r'<sup class="cites">.*?</sup>', "", html)).text
    paragraphs = _paragraph_texts(ed)
    assert len(paragraphs) == (7 if name == "full" else 0)
    for para in paragraphs:
        assert para in text
    if name == "full":
        for phrase in (
            "Dock workers walked out over pay on November 27.",  # the story so far
            "Day 12",
            "The Fictland water treaty runs out.",
            "Adds a build cache",
            "Explains the pilots' role in the strike.",
            "Small boats wait for the tide under a low evening sky.",
            "Committee advances rail safety bill",
            "Also in the headlines",
            "Coach extends contract",
            "Local draft: not checked by the section writer",
            "Port Vela dock talks resume Vela Wire · news1.example.test",
        ):
            assert phrase in text, phrase
        for ind in ed["economy"]["indicators"]:
            assert ind["label"] in text
        assert " ".join(ed["economy"]["read"]) in text


def test_every_citation_links_to_its_source_and_ids_are_unique(edition):
    name, ed = edition
    doc = Parsed(render(ed))
    ids = doc.ids()
    assert len(ids) == len(set(ids))
    cites = doc.all("a", **{"class": "cite"})
    assert len(cites) == (13 if name == "full" else 0)
    for a in cites:
        target = a["href"][1:]
        assert target in ids
        li = next(x for t, x in doc.elements if t == "li" and x.get("id") == target)
        assert li.get("data-title") and li.get("value") == a["aria-label"].split()[-1]
    # Superscripts keep the line height; the tap area is a pseudo-element.
    css = _css()
    assert "font: 600 0.7em/0 var(--sans)" in css and "height: 24px" in css


def test_citation_number_matches_source_list_order():
    html = render(full_edition())
    world = html[html.index('id="sec-world-news-text"') :]
    world = world[: world.index("</details>")]
    assert re.findall(r'class="cite" href="#sec-world-news-text-src-(\d+)"', world) == [
        "1",
        "2",
        "1",
        "3",
        "3",
    ]
    pattern = r'<li id="sec-world-news-text-src-\d+" value="\d+" data-title="([^"]+)"'
    order = re.findall(pattern, world)
    assert order == [
        "Port Vela dock talks resume",
        "Harbor pilots join the strike",
        "Fictland ministers meet on water",
    ]
    assert "Also covered by:" in world and "Bay Gazette" in world


# --- 7. hostile text ------------------------------------------------------------------------


def test_hostile_text_in_every_field_stays_text():
    ed = hostile_edition()
    html = render(ed)
    doc = Parsed(html)
    assert [a for a, _ in doc.scripts if a.get("type") != "application/json"] == [{}]
    assert len(doc.scripts) == 4
    imgs = doc.all("img")
    assert [i["src"] for i in imgs] == [ART_FILE]
    for tag, attrs in doc.elements:
        assert not any(k.startswith("on") for k in attrs), (tag, attrs)
        for k in ("href", "src"):
            assert not (attrs.get(k) or "").lower().startswith("javascript"), (tag, attrs)
    assert HOSTILE in doc.text  # shown as text
    assert doc.text.count(HOSTILE) > 20
    assert "<script>alert(1)" not in html
    ids = doc.ids()
    assert len(ids) == len(set(ids)) and all(re.fullmatch(r"[a-z0-9-]+", i) for i in ids)
    parser = html5lib.HTMLParser(strict=True)
    parser.parse(html)
    assert not parser.errors


def test_page_is_valid_html5(edition):
    _, ed = edition
    parser = html5lib.HTMLParser(strict=True)
    parser.parse(render(ed))
    assert not parser.errors


# --- 8. old briefings ---------------------------------------------------------------------


def test_old_stored_briefings_still_render():
    old = [{"topic": WORLD, "text": "Old para one.\n\nOld para two.", "source_article_ids": [1]}]
    html = render(full_edition(), briefing_segments=old)
    doc = Parsed(html)
    assert "Old para one." in doc.text and "Old para two." in doc.text
    assert "Source articles (1)" in doc.text
    assert doc.all("div", **{"class": "actions"})[0]["data-seg"] == "0"

    plain = render(full_edition(), briefing_segments=None, briefing="First.\n\nSecond part.")
    doc = Parsed(plain)
    assert "Today's briefing" in doc.text and "Second part." in doc.text
    assert 'class="dek">First.</p>' in plain


# --- 9. follow-up actions -------------------------------------------------------------------

# The request the page sent before visual-v2 (callWorker in the old dashboard.html),
# reduced to the request it built: kept here so a change to the request fails this test.
OLD_REQUEST_JS = r"""
function oldRequest(action, articleIds, articlesById, question, token) {
    var minimalArticlesById = {};
    articleIds.forEach(function (id) {
        var key = String(id);
        if (articlesById[key]) {
            minimalArticlesById[key] = articlesById[key];
        }
    });
    var body = { action: action, article_ids: articleIds, articles_by_id: minimalArticlesById };
    if (question) { body.question = question; }
    return { url: '/api/research', init: {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Dashboard-Token': token },
        body: JSON.stringify(body),
    } };
}
"""


def _page_script(html: str) -> str:
    return next(s for a, s in Parsed(html).scripts if a.get("type") != "application/json")


def test_every_section_and_story_has_follow_up_actions_for_its_segment():
    ed = full_edition()
    html = render(ed)
    doc = Parsed(html)
    segs = json.loads(re.search(r'id="segment-data">(.*?)</script>', html, re.S).group(1))
    actions = doc.all("div", **{"class": "actions"})
    assert sorted(int(a["data-seg"]) for a in actions) == list(range(len(ed["briefing_segments"])))
    for a in actions:
        assert "hidden" in a  # shown by the script, which builds the buttons
        assert segs[int(a["data-seg"])]["source_article_ids"]
    script = _page_script(html)
    assert "fetch(req.url, req.init)" in script
    assert "var WORKER_URL = getMeta('research-url') || '/api/research';" in script
    assert '<meta name="research-url" content="/api/research">' in html
    token = re.search(r'name="dashboard-token" content="([^"]+)"', html).group(1)
    assert re.fullmatch(r"\d+:[0-9a-f]{64}", token)
    for label in ("'Elaborate'", "'Research\u2026'", "'Further reading'"):
        assert label in script
    assert "innerHTML" not in script


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node")
def test_follow_up_requests_are_the_same_as_before():
    html = render(full_edition())
    script = _page_script(html)
    start, end = script.index("function researchRequest"), script.index("// end researchRequest")
    new_fn = script[start:end]
    articles = json.loads(re.search(r'id="articles-data">(.*?)</script>', html, re.S).group(1))
    cases = [
        ["elaborate", [1, 3, 2], None],
        ["sources", [7, 8], None],
        ["research", [5, 6], 'Why now? "quoted" </script>'],
        ["elaborate", [999], None],
    ]
    program = (
        OLD_REQUEST_JS
        + new_fn
        + f"var A = {json.dumps(articles)}; var cases = {json.dumps(cases)};"
        + "var out = cases.map(function (c) { return ["
        + "oldRequest(c[0], c[1], A, c[2], 'tok'),"
        + "researchRequest(c[0], c[1], A, c[2], '/api/research', 'tok')]; });"
        + "process.stdout.write(JSON.stringify(out));"
    )
    result = subprocess.run(["node", "-e", program], capture_output=True, text=True, check=True)
    pairs = json.loads(result.stdout)
    for old, new in pairs:
        assert new == old
    assert json.loads(pairs[0][1]["init"]["body"])["articles_by_id"]["1"]["sig"]


def test_absolute_research_url_joins_connect_src():
    html = render(full_edition(), research_url="https://research.example.test/api/research")
    csp = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html).group(1)
    assert "connect-src &#39;self&#39; https://research.example.test;" in csp
    assert 'name="research-url" content="https://research.example.test/api/research"' in html


# --- 10. content security policy -------------------------------------------------------------


def _csp(html: str) -> dict[str, list[str]]:
    raw = re.search(r'http-equiv="Content-Security-Policy" content="([^"]+)"', html).group(1)
    raw = raw.replace("&#39;", "'")
    return {d.split()[0]: d.split()[1:] for d in raw.split("; ")}


def test_csp_hashes_match_the_inline_script_and_style(edition):
    _, ed = edition
    html = render(ed)
    doc = Parsed(html)
    csp = _csp(html)
    scripts = [s for a, s in doc.scripts if a.get("type") != "application/json"]
    assert csp["script-src"] == [page.sha256_source(s) for s in scripts]
    assert csp["style-src"] == [page.sha256_source(s) for s in doc.styles]
    assert csp["default-src"] == ["'none'"]
    assert csp["connect-src"] == ["'self'"]
    assert csp["img-src"] == ["'self'"] and csp["font-src"] == ["'self'"]
    assert html.index("Content-Security-Policy") < html.index("<style>")


# --- 11. robustness in CSS and script ---------------------------------------------------------


def test_wrapping_motion_focus_print_and_storage():
    css = _css()
    assert "overflow-wrap: anywhere" in css
    assert "@media (prefers-reduced-motion: no-preference)" in css
    assert ":focus-visible" in css
    assert "@media print" in css and "details::details-content" in css
    script = (TEMPLATES / "page.js").read_text()
    assert "beforeprint" in script and "afterprint" in script
    for call in ("localStorage.getItem", "localStorage.setItem"):
        line = next(x for x in script.splitlines() if call in x)
        before = script[: script.index(line)]
        assert before.rstrip().endswith("try {") or "try {" in line, call
    assert "Escape" in script and "aria-expanded" in script
    # No rem/px font size below 0.6875rem (11 px) in the stylesheet.
    for size in re.findall(r"font-size:\s*([\d.]+)rem", css):
        assert float(size) >= 0.6875


# --- 12. deploy -------------------------------------------------------------------------------


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.test",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.test",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    )


def _deploy(work: Path, dashboard: Path) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.test",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.test",
    }
    return subprocess.run(
        ["bash", str(REPO / "scripts" / "deploy-dashboard.sh"), str(dashboard)],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_deploy_twice_to_a_local_bare_repo(tmp_path):
    bare = tmp_path / "remote.git"
    _git("init", "--bare", "-q", str(bare), cwd=tmp_path)
    work = tmp_path / "work"
    (work / "functions" / "api").mkdir(parents=True)
    (work / "functions" / "api" / "research.js").write_text("export default {};\n")
    _git("init", "-q", cwd=work)
    _git("remote", "add", "origin", str(bare), cwd=work)
    out = tmp_path / "output"
    out.mkdir()
    _art_jpeg(out / ART_FILE)
    dash = out / "dashboard.html"
    render(full_edition(), output_path=dash)

    first = _deploy(work, dash)
    assert first.returncode == 0, first.stderr + first.stdout
    files = set(_git("ls-tree", "-r", "--name-only", "gh-pages", cwd=bare).stdout.split())
    assert files == {
        "index.html",
        "robots.txt",
        ART_FILE,
        "functions/api/research.js",
        "fonts/OFL.txt",
        "fonts/README.md",
        "fonts/brief-serif-regular.woff2",
        "fonts/brief-serif-semibold.woff2",
        "fonts/brief-serif-italic.woff2",
    }
    shown = _git("show", "gh-pages:fonts/OFL.txt", cwd=bare).stdout
    assert shown == (TEMPLATES / "fonts" / "OFL.txt").read_text()

    # Second run, same page: nothing new to commit, nothing nested.
    second = _deploy(work, dash)
    assert second.returncode == 0, second.stderr + second.stdout
    assert "No changes to deploy" in second.stdout
    assert "Updated" not in second.stdout
    log = _git("log", "--oneline", "gh-pages", cwd=bare).stdout.splitlines()
    assert len(log) == 1

    # A new page with the same fonts: the commit touches the page only.
    dash.write_text(dash.read_text().replace("Morning Brief —", "Morning Brief  —"))
    third = _deploy(work, dash)
    assert third.returncode == 0, third.stderr + third.stdout
    changed = _git("show", "--name-only", "--format=", "gh-pages", cwd=bare).stdout.split()
    assert changed == ["index.html"]


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="needs shellcheck")
def test_deploy_script_passes_shellcheck():
    subprocess.run(["shellcheck", str(REPO / "scripts" / "deploy-dashboard.sh")], check=True)
