# AI Development Prompt — dates-ahead

**Branch:** `feature/dates-ahead` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: dates-ahead). Where this file differs, this file wins.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM on 67 live extractions, 2026-12-08)

- **`status` is unreliable:** only 2 were `scheduled`. "A 30-year water-sharing treaty is set to expire on December 12" was `ongoing`, with the right `event_date`. 11 other `ongoing` articles carried the publication date or the day after it as `event_date`.
- **`event_date` can be invented** from the publication date, so a date must be confirmed in the article text.
- **Articles are deleted after 2 days** (`db.cleanup_old_articles`). A 30-day list must keep its own copy, as the story tables do (`src/stories/store.py`, `src/db.py`).
- The whole-brief local prompt still asks for a last segment on "what to watch for tomorrow" (`_build_briefing_prompt`, `src/summarizers/local.py`); the Claude writer has no such section.
- The article text is available in `main.py` when extractions are saved.

## What to build

1. **Select** (`src/processors/dates_ahead.py`, no model calls): an extraction qualifies when its `event_date` is after the run date (UTC) and at most `DATES_AHEAD_DAYS` (30; 0 turns the feature off) days later, its `status` is `scheduled` or `ongoing`, its `kind` is `news`, it is not a roundup, and it belongs to a reader section (not `drop`, not signals-only).
   - **The date must be confirmed:** the article text names that day and month ("December 12", "Dec. 12", "12 December", "12/12" only with a year, or ISO). A year in the text must match. A weekday alone does not count.
   - Malformed dates are skipped with a warning.
2. **Text of an entry:** the first sentence of `what_happened` or `details` that names the date, with validator-dropped sentences excluded; otherwise the article's title. At most 30 words, cut at a word with "…".
3. **Store:** a `dates_ahead` table outside article retention (date, text, title, url, source, section, topic keys, first seen), upgrading an existing database in place. Rows whose date has passed are deleted. The same URL updates its row: if a later extraction of the same story confirms another date, the row moves. The same event from two sources (same date and at least 2 shared `topic_keys`) is one entry, keeping the first and listing the other as a link. A same-day re-run changes nothing.
4. **Render:** a compact "Dates ahead" list on the page and terminal after the written sections, sorted by date then first seen, at most `DATES_AHEAD_MAX` (10) entries, nearest first. Each is `Dec 12 — text`, linked to its source (http(s) only), with everything escaped. Hidden when empty. Display names only for the section, if shown at all.
5. **Local prompt:** remove the "last segment should look ahead" requirement and nothing else. Update `tests/fixtures/section_polish_bodies.json` only through its own regenerate command, and check that this line is the only difference.
6. **Never fatal:** any exception logs and the page is built without the list. `last_run.json` gets `dates_ahead: {new, shown}`.
7. README: the two settings. Do not open or edit any `.env*` file.

## Tests (`tests/test_dates_ahead.py`)

Cover every criterion and rule, including: an `ongoing` treaty expiry is included; a date that appears nowhere in the text is excluded; a weekday-only date is excluded; "March 2" in text with another year; today and the last day of the window; a past date; a malformed date; retention deletes the article and the entry stays; a moved date; two sources with one event; 12 entries show 10; `<script>` in a title; a `javascript:` URL; the year boundary (December to January); an old database; no generate calls. Run the real pipeline path with the Ollama stubs and the real `render_dashboard`. Fictional content only (public repo).

## Rules

- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. The signals golden test must pass unchanged. hub runs Python 3.14 and the sandbox 3.11.
- Do not change the extraction prompt or schema.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set dates-ahead `Status:` to `Complete`, tick its criteria and correct its text and Files table to what you built.
- Commit message: `feat: dates-ahead list built in code from confirmed event dates (dates-ahead)`
