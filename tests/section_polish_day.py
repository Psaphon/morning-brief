"""A normal fixture day for section-polish: every request kind that sends article text.

``record_bodies`` runs the real writers against the HTTP stubs and returns each request
body they sent, in order, with today's date replaced by ``<TODAY>``. The golden file
``tests/fixtures/section_polish_bodies.json`` was recorded from ``develop`` before the
feature, so with the default settings the feature must leave every body byte-identical.

Regenerate (only on purpose): ``python -m tests.section_polish_day``.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.config import Config, OllamaConfig, StoryConfig, WriterConfig
from src.db import Database
from src.processors.lanes import load_sections
from src.stories.match import StoryMatcher, prepare_stories
from src.stories.store import StoryRun
from src.summarizers.bakeoff import run_bakeoff
from src.summarizers.claude_writer import WriterRun
from src.summarizers.writer import write_sections
from src.validators.grounding import ValidatorRun
from tests.stub_claude import Reply, StubClaude
from tests.stub_ollama import StubOllama

GOLDEN = Path(__file__).parent / "fixtures" / "section_polish_bodies.json"
FAKE_KEY = "sk-test-NOT-A-REAL-KEY-789"

WORLD, POLITICS = "World News", "US Politics"
CRYPTO, DEV = "Crypto / Web3 / ReFi", "Software Dev / DevOps / AI / ML"
STRIKE = ["Example Bay bridge", "harbor strike", "Port Vela"]

# id, category, title, story keys
DAY: list[tuple[int, str, str, list[str]]] = [
    (1, WORLD, "Harbor strike enters second week", STRIKE),
    (2, WORLD, "Port Vela dockers vote on offer", STRIKE[:2]),
    (3, WORLD, "Coastal ferry route reopens", []),
    (4, POLITICS, "Riverbank bill clears committee", []),
    (5, CRYPTO, "Tessel exchange lists new token", []),
    (6, DEV, "Quillon release adds build cache", []),
]


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def add_article(
    db: Database,
    n: int,
    category: str,
    title: str,
    keys: list[str] | tuple[str, ...] = (),
    *,
    source: str | None = None,
    url: str | None = None,
    full_text: str = "Body text. " * 50,
    details: list[str] | None = None,
    summary: str | None = None,
    duplicate_of: int | None = None,
) -> None:
    """Article *n* fetched now, with an extraction grounded for ``stub_claude``."""
    db.conn.execute(
        "INSERT INTO articles (id, url, url_hash, title, source, category, fetched_at, "
        "full_text, duplicate_of) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            n,
            url or f"https://news.example.test/story-{n}",
            f"h{n}",
            title,
            source or f"Outlet {n}",
            category,
            datetime.now(timezone.utc).isoformat(),
            full_text,
            duplicate_of,
        ),
    )
    db.conn.commit()
    db.save_extraction(
        n,
        {
            "what_happened": summary or f"Orion Corp reported {n}00 widgets shipped to Lisbon.",
            "details": (
                details
                if details is not None
                else [f"The shipment left on day {n}.", "Crews loaded it at night."]
            ),
            "entities": [],
            "numbers": [],
            "event_date": None,
            "status": "ongoing",
            "is_roundup": False,
            "topic_keys": list(keys),
        },
        "m",
    )


def seed_day(db: Database) -> None:
    for n, category, title, keys in DAY:
        add_article(db, n, category, title, keys)


def make_config(
    ollama: StubOllama,
    claude: StubClaude | None = None,
    *,
    writer: dict[str, Any] | None = None,
    ollama_opts: dict[str, Any] | None = None,
) -> Config:
    w = WriterConfig()
    if claude is not None:
        w = WriterConfig(
            mode="claude",
            api_url=claude.url,
            price_in_per_mtok=3.0,
            price_out_per_mtok=15.0,
            **(writer or {}),
        )
    return Config(
        ollama=OllamaConfig(host=ollama.url, **(ollama_opts or {})),
        writer=w,
        stories=StoryConfig(),
        # These fixtures test the interest order; the default is the fixed order.
        section_order="interest",
    )


async def write_claude_day(db: Database, cfg: Config, **kwargs: Any) -> list[dict]:
    """Prepare stories and write the brief with the Claude writer; the saved segments."""
    plan = await prepare_stories(
        db, cfg, StoryMatcher.load(db, cfg), load_sections(), today(), StoryRun()
    )
    await write_sections(
        db, cfg, ValidatorRun.from_config(cfg), WriterRun(), plan, StoryRun(), **kwargs
    )
    return db.get_briefing(today())["segment_map"]


def _normal(bodies: list[dict]) -> list[dict]:
    return json.loads(json.dumps(bodies).replace(today(), "<TODAY>"))


async def _record(workdir: Path) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}

    # Claude writer with a story; the crypto section's call fails, so it is written locally.
    db = Database(workdir / "claude.db")
    db.connect()
    try:
        seed_day(db)
        with StubOllama() as ollama, StubClaude() as claude:
            claude.reply(CRYPTO, Reply(status=500))
            await write_claude_day(db, make_config(ollama, claude))
            out["claude"] = _normal([r["body"] for r in claude.requests])
            out["ollama_claude_day"] = _normal([r["body"] for r in ollama.generate_calls])
    finally:
        db.close()

    # The local writer: one whole-brief request.
    db = Database(workdir / "local.db")
    db.connect()
    try:
        seed_day(db)
        with StubOllama() as ollama:
            cfg = make_config(ollama)
            await write_sections(db, cfg, ValidatorRun.from_config(cfg))
            out["ollama_local_day"] = _normal([r["body"] for r in ollama.generate_calls])

        # bakeoff on the same day.
        with StubOllama() as ollama:
            await run_bakeoff(db, make_config(ollama), "test-model:7b", today())
            out["bakeoff"] = _normal([r["body"] for r in ollama.generate_calls])
    finally:
        db.close()
    return out


def write_credentials(directory: Path) -> Path:
    """A credential directory holding a fake API key (set ``CREDENTIALS_DIRECTORY`` to it)."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "anthropic_api_key").write_text(FAKE_KEY, encoding="utf-8")
    return directory


def record_bodies() -> dict[str, list[dict]]:
    with tempfile.TemporaryDirectory() as tmp:
        previous = os.environ.get("CREDENTIALS_DIRECTORY")
        os.environ["CREDENTIALS_DIRECTORY"] = str(write_credentials(Path(tmp) / "creds"))
        try:
            return asyncio.run(_record(Path(tmp)))
        finally:
            if previous is None:
                del os.environ["CREDENTIALS_DIRECTORY"]
            else:
                os.environ["CREDENTIALS_DIRECTORY"] = previous


if __name__ == "__main__":
    GOLDEN.write_text(json.dumps(record_bodies(), indent=1, sort_keys=True) + "\n")
