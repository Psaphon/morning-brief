"""HTML dashboard publisher — Jinja2 rendering.

Loads today's data from the database and renders a mobile-friendly
HTML dashboard using the Jinja2 template.
"""

from __future__ import annotations

import hashlib
import hmac as _hmac
import json
import logging
import re
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup

from ..processors.interest import Interests, interest_labels
from ..processors.lanes import section_titles as load_section_titles
from . import page

logger = logging.getLogger(__name__)

# Category display order
CATEGORY_ORDER = [
    "US Politics",
    "Florida Politics",
    "World News",
    "Crypto / Web3 / ReFi",
    "Software Dev / DevOps / AI / ML",
    "Science / Space",
    "Sports",
    "Reading",
]


def compute_brief_token(hmac_key: str, brief_id: str) -> str:
    """Compute a dashboard authentication token for the given brief.

    Token format: "{timestamp_s}:{hmac_hex}"
    HMAC input:   "{brief_id}:{timestamp_s}"

    The token embeds a Unix timestamp so the Worker can enforce a 48-hour
    expiry window and reject replays of old briefs.
    """
    timestamp_s = int(time.time())
    message = f"{brief_id}:{timestamp_s}"
    sig = _hmac.new(bytes.fromhex(hmac_key), message.encode(), hashlib.sha256).hexdigest()
    return f"{timestamp_s}:{sig}"


def compute_article_sig(
    hmac_key: str, article_id: int, title: str, source: str, summary: str
) -> str:
    """Compute a per-article HMAC signature.

    HMAC input: canonical JSON (no spaces) of {id, title, source, summary}
    in that exact key order, matching JSON.stringify({id, title, source, summary})
    in the Worker's auth.js.
    """
    canonical = json.dumps(
        {"id": article_id, "title": title, "source": source, "summary": summary},
        separators=(",", ":"),
    )
    return _hmac.new(bytes.fromhex(hmac_key), canonical.encode(), hashlib.sha256).hexdigest()


_MARKER_RE = re.compile(r"\[\[([^\[\]]*)\]\]")


def _script_json(obj: Any) -> str:
    """JSON safe to embed inside a ``<script>`` element.

    ``<``, ``>`` and ``&`` become unicode escapes, so article text such as
    ``</script>`` cannot close the element. ``JSON.parse`` decodes them back.
    """
    return json.dumps(obj).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _http_url(value: Any) -> str:
    """The URL if it is http(s), else "" (no javascript:, data: or other schemes)."""
    url = str(value or "").strip()
    return url if urlsplit(url).scheme.lower() in ("http", "https") else ""


def dates_ahead_view(entries: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Dates-ahead entries ready to render: ``label`` (``Dec 12``), ``text``, http(s) links.

    Never raises: on any error the list is left out (logged) and the page still renders.
    """
    from ..processors.dates_ahead import label

    try:
        out = []
        for e in entries or []:
            also = [
                {"url": u, "source": str(a.get("source") or "")}
                for a in e.get("also") or []
                if (u := _http_url(a.get("url")))
            ]
            out.append(
                {
                    "label": label(e["date"]),
                    "text": str(e.get("text") or e.get("title") or ""),
                    "url": _http_url(e.get("url")),
                    "source": str(e.get("source") or ""),
                    "also": also,
                }
            )
        return out
    except Exception:
        logger.exception("Dates ahead could not be rendered; the page is built without it")
        return []


def stack_view(lines: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """For the stack lines ready to render: plain strings, an http(s) release link or "".

    Text is escaped by the template (and by Rich's ``escape`` in the terminal). Never
    raises: on any error the block is left out (logged) and the page still renders.
    """
    try:
        out = []
        for line in lines or []:
            more = line.get("more")
            out.append(
                {
                    "name": str(line.get("name") or line.get("repo") or ""),
                    "version": str(line.get("version") or ""),
                    "url": _http_url(line.get("url")),
                    "security": bool(line.get("security")),
                    "highlight": str(line.get("highlight") or ""),
                    "age": str(line.get("age") or ""),
                    "more": more if isinstance(more, int) and more > 0 else 0,
                }
            )
        return out
    except Exception:
        logger.exception("For the stack could not be rendered; the page is built without it")
        return []


# Art of the day: the image is a hosted file next to the page, never a museum URL; the
# credit links only to the two museums' object pages.
ART_FILE_RE = re.compile(r"^art-[0-9a-f]{12}\.jpg$")
ART_PAGE_HOSTS = frozenset({"www.metmuseum.org", "www.artic.edu"})


def art_block(art: dict[str, Any] | None) -> dict[str, Any] | None:
    """The art block to render, or None when it has no hosted image file.

    ``src`` is the hosted file name only; the credit link is kept only when it is an
    https object page of one of the two museums. Text is escaped by the template.
    """
    if not art or not ART_FILE_RE.match(str(art.get("image_file") or "")):
        return None
    try:
        width, height = int(art.get("width") or 0), int(art.get("height") or 0)
    except (TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    url = str(art.get("source_url") or "").strip()
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ART_PAGE_HOSTS:
        url = ""
    title = str(art.get("title") or "Untitled")
    artist = str(art.get("artist") or "")
    alt = str(art.get("alt") or "") or (f"{title}, by {artist}" if artist else title)
    return {
        "src": art["image_file"],
        "width": width,
        "height": height,
        "alt": alt,
        "title": title,
        "artist": artist,
        "date": str(art.get("date") or ""),
        "medium": str(art.get("medium") or ""),
        "credit": str(art.get("credit") or ""),
        "url": url,
        "theme": str(art.get("theme") or ""),
        "note": str(art.get("note") or ""),
    }


def duplicate_groups(articles: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Article id (as a string) -> the other articles linked to it by ``duplicate_of``.

    Chains are followed both ways (a duplicate of a duplicate, two duplicates of one
    article), among *articles* only. Articles with no duplicates are absent.
    """
    by_id = {a["id"]: a for a in articles if a.get("id") is not None}
    parent: dict[Any, Any] = {i: i for i in by_id}

    def find(i: Any) -> Any:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in by_id.items():
        dup_of = a.get("duplicate_of")
        if dup_of in by_id:
            parent[find(i)] = find(dup_of)
    groups: dict[Any, list[dict[str, Any]]] = {}
    for i, a in by_id.items():
        groups.setdefault(find(i), []).append(a)
    return {
        str(i): [a for a in groups[find(i)] if a["id"] != i]
        for i in by_id
        if len(groups[find(i)]) > 1
    }


def _also_covered(
    source: dict[str, Any], duplicates: list[dict[str, Any]], cited: set[str]
) -> list[dict[str, str]]:
    """``[{source, url}]`` links for a cited source's duplicates.

    Skips a duplicate with the source's own URL, one cited in the same list, one whose
    URL is not http(s), and repeats of a URL.
    """
    seen = {source.get("url") or ""}
    links: list[dict[str, str]] = []
    for dup in duplicates:
        url = _http_url(dup.get("url"))
        if not url or url in seen or str(dup.get("id")) in cited:
            continue
        seen.add(url)
        name = str(dup.get("source") or urlsplit(url).hostname or url)
        links.append({"source": name, "url": url})
    return links


def build_cited_sections(
    segments: list[dict[str, Any]] | None,
    articles_by_id: dict[str, dict[str, Any]],
    titles: dict[str, str] | None = None,
    duplicates: dict[str, list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Turn segments carrying ``cited_text`` into render-ready sections.

    Segments without ``cited_text`` (old shape) are skipped; ``index`` is the
    position in ``segments`` so the page can pair the two. Citation numbers are
    1-based in first-cited order within the section. Ids missing from
    ``articles_by_id`` produce no cite entry and no source.

    A ``kind: "story"`` segment also carries ``kind``, ``title``, ``day`` and
    ``background``; its own ``sources`` (copies kept by the story store) resolve ids
    that are no longer among the page's articles. All of it is plain text: the page
    sets it with ``textContent``.

    *titles* (section name -> title) add ``heading`` to a section whose ``topic`` has a
    title, and ``category_heading`` to a story whose section has one; ``topic`` and
    ``category`` keep the name. *duplicates* (see :func:`duplicate_groups`) add ``also``
    (``[{source, url}]``) to a cited source that has duplicates not cited in the same
    list. Without either, the output is unchanged.
    """
    titles = titles or {}
    duplicates = duplicates or {}
    sections: list[dict[str, Any]] = []
    for index, seg in enumerate(segments or []):
        cited_text = seg.get("cited_text")
        if not cited_text:
            continue
        is_story = seg.get("kind") == "story"
        lookup = articles_by_id
        if is_story:
            own = {
                str(src.get("id")): src
                for src in seg.get("sources") or []
                if isinstance(src, dict) and src.get("id") is not None
            }
            lookup = {**own, **articles_by_id}
        numbers: dict[str, int] = {}
        sources: list[dict[str, Any]] = []
        paragraphs: list[list[dict[str, Any]]] = []
        for para in re.split(r"\n\n+", cited_text):
            if not para.strip():
                continue
            parts: list[dict[str, Any]] = []
            pos = 0

            def add_text(text: str, parts: list[dict[str, Any]] = parts) -> None:
                if text:
                    parts.append({"text": text})

            for m in _MARKER_RE.finditer(para):
                add_text(para[pos : m.start()])
                pos = m.end()
                cite: list[int] = []
                for raw in m.group(1).split(","):
                    key = raw.strip()
                    art = lookup.get(key)
                    if art is None:
                        continue
                    if key not in numbers:
                        numbers[key] = len(numbers) + 1
                        sources.append(
                            {
                                "n": numbers[key],
                                "id": art.get("id"),
                                "title": art.get("title", ""),
                                "source": art.get("source", ""),
                                "url": _http_url(art.get("url")),
                                "what_happened": art.get("summary", ""),
                            }
                        )
                    if numbers[key] not in cite:
                        cite.append(numbers[key])
                if cite:
                    parts.append({"cite": cite})
            add_text(para[pos:])
            # Stray unmatched brackets must never leak a raw marker.
            for part in parts:
                if "text" in part:
                    part["text"] = part["text"].replace("[[", "").replace("]]", "")
            paragraphs.append(parts)
        cited = {str(src["id"]) for src in sources}
        for src in sources:
            also = _also_covered(src, duplicates.get(str(src["id"]), []), cited)
            if also:
                src["also"] = also
        section: dict[str, Any] = {
            "index": index,
            "topic": seg.get("topic", ""),
            "writer": seg.get("writer"),
            "paragraphs": paragraphs,
            "sources": sources,
        }
        if is_story:
            day = seg.get("day")
            section.update(
                kind="story",
                title=str(seg.get("title") or seg.get("topic") or ""),
                category=str(seg.get("category") or ""),
                day=day if isinstance(day, int) and day > 0 else None,
                background=str(seg.get("background") or ""),
            )
            if section["category"] in titles:
                section["category_heading"] = titles[section["category"]]
        elif section["topic"] in titles:
            section["heading"] = titles[section["topic"]]
        sections.append(section)
    return sections


def _group_articles_by_category(articles: list[dict[str, Any]]) -> OrderedDict:
    """Group articles by category in display order.

    Within each category, summarized articles appear first (sorted by score
    descending), followed by unsummarized articles as title-only links.
    """
    grouped: dict[str, list] = {}
    for article in articles:
        cat = article.get("category", "Other")
        grouped.setdefault(cat, []).append(article)

    # Within each category: summarized first (by score), then unsummarized
    for cat, cat_articles in grouped.items():
        summarized = [a for a in cat_articles if a.get("summary")]
        unsummarized = [a for a in cat_articles if not a.get("summary")]
        summarized.sort(key=lambda a: a.get("score") or 0, reverse=True)
        grouped[cat] = summarized + unsummarized

    # Sort by defined order, then alphabetically for any extras
    ordered = OrderedDict()
    for cat in CATEGORY_ORDER:
        # Match partial category names (e.g., "US Politics" matches full name)
        for key in list(grouped.keys()):
            if key.startswith(cat):
                ordered[key] = grouped.pop(key)
    # Append any remaining categories
    for key in sorted(grouped.keys()):
        ordered[key] = grouped[key]

    return ordered


CRYPTO_TYPES = ("crypto_price", "gas_price")


def crypto_view(market_data: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """CoinGecko prices and Etherscan gas for the small "Crypto" list; nothing else.

    Each entry has ``symbol``, ``value_label`` and, for a price with a 24-hour change,
    ``change_label`` with an arrow and a word (never colour alone).
    """
    out = []
    for item in market_data:
        if item.get("data_type") not in CRYPTO_TYPES or item.get("value") is None:
            continue
        value = float(item["value"])
        if item["data_type"] == "gas_price":
            symbol, value_label = "ETH gas", f"{value:,.0f} gwei"
        else:
            symbol = str(item.get("symbol", ""))
            value_label = f"${value:,.0f}" if value >= 1000 else f"${value:,.2f}"
        change = item.get("change_pct")
        change_label = ""
        if change is not None and item["data_type"] == "crypto_price":
            word = "up" if change > 0 else "down" if change < 0 else "flat"
            arrow = {"up": "▲", "down": "▼", "flat": "→"}[word]
            change_label = f"{arrow} {word} {abs(change):.1f}% in 24 h"
        out.append({"symbol": symbol, "value_label": value_label, "change_label": change_label})
    return out


def _collapse_duplicates(articles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Hide articles flagged ``duplicate_of``; list their URLs under the kept one."""
    also: dict[Any, list[str]] = {}
    for a in articles:
        if a.get("duplicate_of") is not None and a.get("url"):
            also.setdefault(a["duplicate_of"], []).append(a["url"])
    kept_ids = {a.get("id") for a in articles if a.get("duplicate_of") is None}
    visible = []
    for a in articles:
        if a.get("duplicate_of") is None:
            visible.append({**a, "also_covered_by": also.get(a.get("id"), [])})
        elif a["duplicate_of"] not in kept_ids:
            visible.append(a)  # kept article missing: don't lose the story
    return visible


def _segment_json(seg: dict[str, Any], titles: dict[str, str]) -> dict[str, Any]:
    """A segment for the page without ``cited_text``; ``heading`` when its topic has a title."""
    out = {k: v for k, v in seg.items() if k != "cited_text"}
    if seg.get("kind") != "story" and seg.get("topic") in titles:
        out["heading"] = titles[seg["topic"]]
    return out


def render_dashboard(
    articles: list[dict[str, Any]],
    market_data: list[dict[str, Any]],
    health_checks: list[dict[str, Any]],
    art: dict[str, Any] | None = None,
    briefing: str | None = None,
    briefing_segments: list[dict[str, Any]] | None = None,
    template_dir: Path = Path("templates"),
    output_path: Path | None = None,
    hmac_key: str = "",
    brief_id: str = "",
    interests: Interests | None = None,
    contact_email: str = "",
    reading: list[dict[str, Any]] | None = None,
    show_headlines: bool = True,
    section_titles: dict[str, str] | None = None,
    dates_ahead: list[dict[str, Any]] | None = None,
    stack: list[dict[str, Any]] | None = None,
    economy: dict[str, Any] | None = None,
    page_max_kb: int = 1024,
    research_url: str = "",
) -> str:
    """Render the HTML dashboard.

    Returns the rendered HTML string and optionally writes it to a file. Every section
    is rendered here, so the whole brief reads without scripts; the page script adds
    the follow-up actions, inline citations, remembered open/closed state and the
    viewer's local time. With *output_path*, the font files are copied beside the page
    (``fonts/``, only those that changed) and a page over *page_max_kb* (page, fonts
    and art together) logs a warning.

    Args:
        art: Today's art block (``src/art/daily.py``), or None for no art block.
        briefing_segments: Parsed segment list from the structured briefing, or
            None if unavailable. Rendered as the news sections (stories first in each);
            also embedded as JSON, which the follow-up actions read.
        hmac_key: Pipeline HMAC key (DASHBOARD_HMAC_KEY env var). When set,
            a dashboard authentication token is embedded in the HTML and each
            article receives a per-article signature so the Worker can verify
            that article content was generated by the pipeline.
        brief_id: Identifier for this brief (today's UTC date, YYYY-MM-DD).
            Used as input to the dashboard token HMAC.
        interests: Operator interests; bullets matching a labelled file's keywords
            carry its label (``interest_labels`` in the template, ``labels`` in
            the articles JSON). None or empty adds nothing.
        contact_email: Operator contact (CONTACT_EMAIL), injected at build time into a
            footer line. Empty leaves the line out.
        reading: Reading-list items (``title``, ``domain``, ``why``, ``url``) from
            ``processors.reading.build_reading``; None or empty adds no Reading list.
        show_headlines: List teaser-only articles (title, source, link; no text) under
            "Also in the headlines" at the end of their section. False leaves them out.
            Either way they are never cited and carry no generated text.
        section_titles: Section name -> reader title (``config/sections.toml``). Applied
            only here, to headings: segments and articles keep the name. None loads
            them from the section file.
        dates_ahead: Dates-ahead entries (``processors.dates_ahead.load``), shown as a
            compact list after the written sections. None or empty hides the list.
        stack: For the stack release lines (``fetchers.releases.build``), shown after
            Dates ahead. None or empty hides the block.
        economy: The economy block (``economy.glance.build_glance``); None hides it.
        market_data: Stored market rows; only crypto prices and gas are shown, as a
            small "Crypto prices" list, and none hides it.
        page_max_kb: Page-weight budget (PAGE_MAX_KB), checked when the page is written.
        research_url: Where the follow-up actions POST (RESEARCH_URL); empty is the
            same-origin ``/api/research``. An absolute URL's origin joins ``connect-src``.
    """
    titles = load_section_titles() if section_titles is None else section_titles
    env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        autoescape=True,
    )
    env.filters["http_url"] = _http_url
    template = env.get_template("dashboard.html")

    now = datetime.now(timezone.utc)
    duplicates = duplicate_groups(articles)
    teasers = [a for a in articles if a.get("teaser_only")]
    articles = [a for a in articles if not a.get("teaser_only")]
    headline_items = (
        [
            {
                "title": a.get("title"),
                "source": a.get("source"),
                "url": a.get("url"),
                "category": a.get("category", "Other"),
                "teaser_only": True,
            }
            for a in _collapse_duplicates(teasers)
        ]
        if show_headlines
        else []
    )
    labels_by_id: dict[Any, list[str]] = {}
    if interests is not None and interests.labelled:  # flag files label with no keywords
        labels_by_id = {a.get("id"): interest_labels(a, interests) for a in articles}
    collapsed = _collapse_duplicates(articles)
    if labels_by_id:
        collapsed = [{**a, "interest_labels": labels_by_id.get(a.get("id"), [])} for a in collapsed]
    categories = _group_articles_by_category(collapsed + headline_items)
    crypto = crypto_view(market_data)

    # Build articles_by_id — include per-article HMAC sigs when key is present
    articles_by_id: dict[str, dict[str, Any]] = {}
    for a in articles:
        if a.get("id") is None:
            continue
        art_id = a["id"]
        title = a.get("title") or ""
        source = a.get("source") or ""
        summary = a.get("summary") or ""

        entry: dict[str, Any] = {
            "id": art_id,
            "title": title,
            "url": a.get("url") or "",
            "source": source,
            "summary": summary,
        }

        if hmac_key:
            entry["sig"] = compute_article_sig(hmac_key, art_id, title, source, summary)

        if labels_by_id.get(art_id):
            entry["labels"] = labels_by_id[art_id]

        articles_by_id[str(art_id)] = entry

    # Compute per-brief dashboard token when key is present
    dashboard_token = ""
    if hmac_key and brief_id:
        dashboard_token = compute_brief_token(hmac_key, brief_id)

    cited_sections = build_cited_sections(briefing_segments, articles_by_id, titles, duplicates)
    # The footer counts the sections the page renders: the brief's, else the categories.
    # Story blocks sit inside their section and are not counted as sections.
    written = [s for s in cited_sections if s.get("kind") != "story"]
    section_count = len(written) if written else len(categories)

    ids = page.Ids()
    groups = page.news_groups(
        briefing_segments if isinstance(briefing_segments, list) else None,
        cited_sections,
        articles_by_id,
        titles,
        briefing,
        ids,
    )
    blocks = _page_blocks(
        env,
        ids,
        groups,
        economy=economy if economy and economy.get("indicators") else None,
        dates=dates_ahead_view(dates_ahead),
        stack=stack_view(stack),
        reading=[{**r, "url": _http_url(r.get("url"))} for r in reading or [] if r.get("title")],
        art=art_block(art),
        categories=categories,
        titles=titles,
    )
    script = (template_dir / "page.js").read_text(encoding="utf-8")
    style = page.inline_css((template_dir / "page.css").read_text(encoding="utf-8"))
    research = research_url.strip() or page.DEFAULT_RESEARCH_URL

    html = template.render(
        date=now.strftime("%A, %B %-d, %Y"),
        date_iso=now.strftime("%Y-%m-%d"),
        generated_at=now.strftime("%Y-%m-%d %H:%M UTC"),
        generated_iso=now.strftime("%Y-%m-%dT%H:%MZ"),
        generated_short=now.strftime("%H:%M UTC"),
        summary=page.masthead_summary(groups),
        blocks=blocks,
        total_articles=len(articles),
        section_count=section_count,
        crypto=crypto,
        health_checks=health_checks,
        # cited_text (with its [[id]] markers) is rendered from cited_sections_json.
        briefing_segments_json=_script_json(
            [_segment_json(seg, titles) for seg in briefing_segments or []]
        ),
        articles_by_id_json=_script_json(articles_by_id),
        cited_sections_json=_script_json(cited_sections),
        dashboard_token=dashboard_token,
        research_url=research,
        csp=page.content_security_policy([script], [style], research),
        page_script=Markup(script),
        page_style=Markup(style),
        contact_email=contact_email.strip(),
    )

    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(html)
        page.sync_fonts(template_dir / page.FONT_DIR, output_path.parent / page.FONT_DIR)
        logger.info("Dashboard written to %s", output_path)
        weight = page.page_weight(html, output_path.parent, template_dir / page.FONT_DIR)
        page.check_page_weight(weight, page_max_kb)

    return html


def _page_blocks(
    env: Environment,
    ids: page.Ids,
    groups: list[dict[str, Any]],
    *,
    economy: dict[str, Any] | None,
    dates: list[dict[str, Any]],
    stack: list[dict[str, Any]],
    reading: list[dict[str, Any]],
    art: dict[str, Any] | None,
    categories: OrderedDict,
    titles: dict[str, str],
) -> list[dict[str, Any]]:
    """The page's blocks in reading order, each rendered by its partial.

    Economy → news sections → Dates ahead → For the stack → Reading → Art of the day →
    Sports (collapsed) → Headlines (collapsed). An empty block is left out, and so is its entry in
    the section bar. Each block carries ``html`` and ``minutes`` (reading time).
    """
    news = [g for g in groups if not g["name"].startswith("Sports")]
    sports = [g for g in groups if g["name"].startswith("Sports")]
    headlines = [
        {"heading": titles.get(cat, cat), "articles": arts}
        for cat, arts in categories.items()
        if arts
    ]
    specs: list[tuple[str, str, str, str, bool, dict[str, Any]]] = []
    if economy:
        specs.append(("economy", "economy", "Economy at a glance", "Economy", True, economy))
    for g in news:
        specs.append(("news", g["name"], g["heading"], g["heading"], True, g))
    if dates:
        specs.append(("dates", "dates-ahead", "Dates ahead", "Dates", True, {"entries": dates}))
    if stack:
        specs.append(("stack", "stack", "For the stack", "Stack", True, {"entries": stack}))
    if reading:
        specs.append(("reading", "reading", "Reading", "Reading", True, {"entries": reading}))
    if art:
        specs.append(("art", "art", "Art of the day", "Art", True, art))
    for g in sports:
        specs.append(("news", g["name"], g["heading"], g["heading"], False, g))
    if headlines:
        # A long list: closed under a written brief, open when it is all there is.
        data = {"categories": headlines}
        specs.append(("headlines", "headlines", "Headlines", "Headlines", not news, data))

    partial = env.get_template("partials/block.html")
    blocks = []
    for kind, name, heading, label, is_open, data in specs:
        block_id = data["id"] if kind == "news" else ids.take(name)
        block = {
            "kind": kind,
            "id": block_id,
            "name": name,
            "heading": heading,
            "label": label,
            "open": is_open,
            "data": data,
        }
        block["html"] = Markup(partial.render(b=block))
        block["minutes"] = page.reading_minutes(block["html"])
        blocks.append(block)
    return blocks
