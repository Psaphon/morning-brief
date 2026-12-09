"""The V2 page: the brief's blocks in reading order, ready for the Jinja partials.

Everything a reader needs is rendered on the server; the page script only adds the
follow-up actions, inline citations, remembered open/closed state and the viewer's
local time. This module holds the pieces that are plain Python: grouping segments
into news sections, ids, the masthead line, reading times, the Content-Security-Policy
and the page weight.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import math
import re
import shutil
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

WORDS_PER_MINUTE = 230
SUMMARY_MAX_WORDS = 25
FONT_DIR = "fonts"
DEFAULT_RESEARCH_URL = "/api/research"

# A sentence ends at . ! or ? (and any closing quotes or brackets), then one space and
# an upper-case letter or digit, optionally behind an opening quote. Run on text whose
# whitespace is already collapsed to single spaces, so it is linear.
_SENTENCE_END = re.compile("[.!?][\"'”’)\\]]* (?=[\"'“‘(\\[]?[A-Z0-9])")
_ABBREVIATIONS = frozenset(
    "mr mrs ms dr st jr sr gov sen rep gen lt col sgt capt prof inc corp co ltd no vs "
    "jan feb mar apr jun jul aug sep sept oct nov dec u.s u.k e.g i.e".split()
)
_SLUG_JUNK = re.compile(r"[^a-z0-9]+")
_FONT_REF = re.compile(r"fonts/([A-Za-z0-9_-]{1,80}\.woff2)")
_ART_REF = re.compile(r"art-[0-9a-f]{12}\.jpg")


def slug(text: str) -> str:
    """Lower-case ASCII letters, digits and single hyphens; "" when nothing is left."""
    return _SLUG_JUNK.sub("-", str(text or "").lower()).strip("-")[:48].strip("-")


class Ids:
    """Unique element ids for one page: a repeat gets ``-2``, ``-3``..."""

    def __init__(self) -> None:
        self.used: set[str] = set()

    def take(self, prefix: str, text: str = "") -> str:
        base = f"{prefix}-{slug(text)}" if slug(text) else prefix
        out, n = base, 1
        while out in self.used:
            n += 1
            out = f"{base}-{n}"
        self.used.add(out)
        return out


def first_sentence(text: str, max_words: int = SUMMARY_MAX_WORDS) -> str:
    """The first sentence of *text*, or "" when it is empty or longer than *max_words*.

    A period after a single letter, an initialism ("U.S.") or a common abbreviation
    ("Mr.", "Dec.") does not end the sentence.
    """
    flat = " ".join(str(text or "").split())
    end = len(flat)
    for m in _SENTENCE_END.finditer(flat):
        word_start = flat.rfind(" ", 0, m.start()) + 1
        word = flat[word_start : m.start()].strip("\"'“‘(").lower()
        if flat[m.start()] == "." and (len(word) <= 1 or word in _ABBREVIATIONS):
            continue
        end = m.end()
        break
    sentence = flat[:end].strip()
    words = sentence.split()
    return sentence if words and len(words) <= max_words else ""


def _paragraph_text(parts: list[dict[str, Any]]) -> str:
    return " ".join("".join(str(p.get("text") or "") for p in parts).split())


def _domain(url: str) -> str:
    host = (urlsplit(url).hostname or "") if url else ""
    return host[4:] if host.startswith("www.") else host


def _source_entry(src: dict[str, Any]) -> dict[str, Any]:
    url = str(src.get("url") or "")
    return {**src, "domain": _domain(url)}


def _body(
    ids: Ids, prefix: str, text_id: str, sec: dict[str, Any], segment_index: int | None
) -> dict[str, Any]:
    body_id = ids.take(prefix, text_id)
    sources = [_source_entry(s) for s in sec.get("sources") or []]
    for s in sources:
        s["anchor"] = f"{body_id}-src-{s['n']}"
    return {
        "id": body_id,
        "index": segment_index,
        "paragraphs": sec.get("paragraphs") or [],
        "sources": sources,
        "local": sec.get("writer") == "local fallback",
        "cited": bool(sec.get("cited", True)),
    }


def _plain_section(seg: dict[str, Any], articles_by_id: dict[str, dict[str, Any]]) -> dict:
    """An old-shape segment (text, no citations) in the cited-section shape."""
    paragraphs = [[{"text": p.strip()}] for p in re.split(r"\n\n+", seg.get("text") or "")]
    sources = []
    for raw in seg.get("source_article_ids") or []:
        art = articles_by_id.get(str(raw))
        if art is None:
            continue
        sources.append(
            {
                "n": len(sources) + 1,
                "id": art.get("id"),
                "title": art.get("title", ""),
                "source": art.get("source", ""),
                "url": art.get("url", ""),
                "what_happened": art.get("summary", ""),
            }
        )
    return {
        "topic": seg.get("topic", ""),
        "paragraphs": [p for p in paragraphs if p[0]["text"]],
        "sources": sources,
        "cited": False,
        "writer": seg.get("writer"),
    }


def news_groups(
    segments: list[dict[str, Any]] | None,
    cited_sections: list[dict[str, Any]],
    articles_by_id: dict[str, dict[str, Any]],
    titles: dict[str, str],
    briefing: str | None,
    ids: Ids,
) -> list[dict[str, Any]]:
    """News sections in their stored order, each with its stories first.

    A story joins the section named by its ``category`` (also when that section has no
    text of its own); a segment joins the section named by its ``topic``. Old segments
    without ``cited_text`` render their plain text and source articles. With no usable
    segment, the plain ``briefing`` text is one section, "Today's briefing".
    """
    cited_by_index = {sec["index"]: sec for sec in cited_sections}
    groups: dict[str, dict[str, Any]] = {}

    def group(name: str, heading: str) -> dict[str, Any]:
        if name not in groups:
            groups[name] = {
                "name": name,
                "heading": heading or name,
                "id": ids.take("sec", name),
                "stories": [],
                "bodies": [],
            }
        return groups[name]

    for i, seg in enumerate(segments or []):
        sec = cited_by_index.get(i)
        if sec is None and isinstance(seg, dict) and str(seg.get("text") or "").strip():
            sec = _plain_section(seg, articles_by_id)
        if sec is None:
            continue
        if sec.get("kind") == "story":
            name = sec.get("category") or sec.get("title") or ""
            g = group(name, sec.get("category_heading") or titles.get(name, name))
            story = _body(ids, "story", sec.get("title") or "", sec, i)
            story.update(
                title=sec.get("title") or "",
                day=sec.get("day"),
                background=sec.get("background") or "",
            )
            g["stories"].append(story)
        else:
            name = str(sec.get("topic") or "")
            g = group(name, sec.get("heading") or titles.get(name, name))
            g["bodies"].append(_body(ids, g["id"], "text", sec, i))

    if not groups and str(briefing or "").strip():
        sec = _plain_section({"topic": "Today's briefing", "text": briefing}, {})
        g = group("Today's briefing", "Today's briefing")
        g["bodies"].append(_body(ids, g["id"], "text", sec, None))
    return [g for g in groups.values() if g["stories"] or g["bodies"]]


def masthead_summary(groups: list[dict[str, Any]]) -> str:
    """The first sentence of the lead section's first paragraph, at most 25 words, or ""."""
    if not groups:
        return ""
    lead = groups[0]
    body = (lead["bodies"] or lead["stories"])[0]
    paragraphs = body.get("paragraphs") or []
    return first_sentence(_paragraph_text(paragraphs[0])) if paragraphs else ""


class _Words(HTMLParser):
    """Counts words a reader reads: skips scripts, styles, SVG and ``data-noread``."""

    SKIP_TAGS = frozenset({"script", "style", "svg", "template"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.words = 0
        self._skip_tag: str | None = None
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_tag is not None:
            self._depth += tag == self._skip_tag
        elif tag in self.SKIP_TAGS or any(name == "data-noread" for name, _ in attrs):
            self._skip_tag, self._depth = tag, 1

    def handle_endtag(self, tag: str) -> None:
        if self._skip_tag == tag:
            self._depth -= 1
            if self._depth == 0:
                self._skip_tag = None

    def handle_data(self, data: str) -> None:
        if self._skip_tag is None:
            self.words += len(data.split())


def reading_minutes(html: str) -> int:
    """Whole minutes to read the visible text of *html* (at least 1)."""
    counter = _Words()
    counter.feed(html)
    counter.close()
    return max(1, math.ceil(counter.words / WORDS_PER_MINUTE))


_CSS_COMMENT = re.compile(r"/\*[^*]*\*+(?:[^/*][^*]*\*+)*/")


def inline_css(css: str) -> str:
    """The stylesheet without comments, as it is inlined (comments stay in the file)."""
    return _CSS_COMMENT.sub("", css)


def sha256_source(text: str) -> str:
    """A CSP source expression for an inline script or style: ``'sha256-...'``."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return f"'sha256-{base64.b64encode(digest).decode('ascii')}'"


def research_origin(url: str) -> str:
    """The origin of an absolute http(s) research URL, else "" (relative is 'self')."""
    parts = urlsplit(str(url or "").strip())
    if parts.scheme in ("http", "https") and parts.hostname:
        return f"{parts.scheme}://{parts.netloc}"
    return ""


def content_security_policy(scripts: list[str], styles: list[str], research_url: str) -> str:
    """Only what the page uses: its own inline script and style (by hash), its fonts and
    art (same origin), and requests to itself plus the research Worker's origin."""
    connect = " ".join(filter(None, ["'self'", research_origin(research_url)]))
    return "; ".join(
        [
            "default-src 'none'",
            "script-src " + " ".join(sha256_source(s) for s in scripts),
            "style-src " + " ".join(sha256_source(s) for s in styles),
            "img-src 'self'",
            "font-src 'self'",
            f"connect-src {connect}",
            "base-uri 'none'",
            "form-action 'none'",
        ]
    )


def sync_fonts(src_dir: Path, dest_dir: Path) -> list[str]:
    """Copy the font files (and their licence) beside the page, only those that changed.

    Returns the names copied. A missing *src_dir* copies nothing.
    """
    if not src_dir.is_dir():
        return []
    copied = []
    for src in sorted(p for p in src_dir.iterdir() if p.is_file()):
        dest = dest_dir / src.name
        if dest.is_file() and dest.read_bytes() == src.read_bytes():
            continue
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        copied.append(src.name)
    return copied


def page_weight(html: str, page_dir: Path, font_dir: Path | None = None) -> dict[str, int]:
    """Bytes of the page, the fonts it references and its art files.

    Fonts are looked up in ``page_dir/fonts`` (else *font_dir*), art in *page_dir*. A
    referenced file that is missing counts 0.
    """
    font_dirs = [page_dir / FONT_DIR] + ([font_dir] if font_dir else [])

    def size(name: str, dirs: list[Path]) -> int:
        for d in dirs:
            if (d / name).is_file():
                return (d / name).stat().st_size
        return 0

    fonts = sum(size(n, font_dirs) for n in sorted(set(_FONT_REF.findall(html))))
    art = sum(size(n, [page_dir]) for n in sorted(set(_ART_REF.findall(html))))
    page = len(html.encode("utf-8"))
    return {"page": page, "fonts": fonts, "art": art, "total": page + fonts + art}


def check_page_weight(weight: dict[str, int], max_kb: int) -> bool:
    """True when within *max_kb*; otherwise logs a warning and returns False."""
    if weight["total"] <= max_kb * 1024:
        return True
    logger.warning(
        "Page weight %d KB is over PAGE_MAX_KB=%d (page %d KB, fonts %d KB, art %d KB)",
        math.ceil(weight["total"] / 1024),
        max_kb,
        math.ceil(weight["page"] / 1024),
        math.ceil(weight["fonts"] / 1024),
        math.ceil(weight["art"] / 1024),
    )
    return False
