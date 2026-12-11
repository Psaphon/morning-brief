# AI Development Prompt — dates-ahead-scan

**Branch:** `feature/dates-ahead-scan` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: dates-ahead-scan, and dates-ahead for the existing rules). Where this file differs, this file wins.
Do NOT push — the host workflow handles push and PR.

## Context

`src/processors/dates_ahead.py` selects entries only from the model's `event_date`. On live data the local model writes the publication date there even for upcoming events, so the list is empty. Add a code-only scan of the extraction's own sentences, used **alongside** `event_date`.

## What to build (all in `src/processors/dates_ahead.py`)

1. **`scan_sentences(extraction, published: date) -> list[tuple[date, str, bool]]`** (date, sentence, is_weekday): walk the `what_happened` and `details` sentences the same way `entry_text` does (reuse `_sentences`; skip validator-dropped sentences exactly as `entry_text` does).
   - **Explicit dates:** day + month in the forms `_date_patterns` already recognises ("Dec. 11", "December 11", "11 December", with or without year). With no year, pick the year that puts the date on or after `published` (handles December → January).
   - **Weekdays:** "on Friday", "by Friday", "Friday's", "this Friday", "next Friday". Resolve forward from `published` to the next such day within 7 days. A weekday equal to the published day's weekday means that same day only when the phrase is "today"-like; otherwise +7 days. Keep it simple and documented.
   - **Future gate (weekdays only):** the sentence must contain a future/scheduled marker (`will`, `is set to`, `are set to`, `is scheduled`, `is expected to`, `faces`, `deadline`, `unless`, `due to`), and must NOT contain a past marker next to the weekday (`last <Weekday>`, `on <Weekday> said`, `<Weekday> said`, `was held`, `were held`). Case-insensitive, word-bounded regexes.
2. **Selection:** in `select`, for each qualifying extraction (same lane, section, kind, roundup and status rules as today; for scan hits also allow status `completed`? NO — keep the existing status rule), collect candidates from `event_date` (existing path) and from `scan_sentences`. A scan candidate qualifies when its date is after the run date (UTC) and within `DATES_AHEAD_DAYS`, and is confirmed: explicit dates through the existing `confirms(article_text, day)`; weekday dates when the weekday word appears in the article text. Use the earliest qualifying date per article. The entry text is the sentence that named the date, cut with `cut_words` as today. Record/dedupe/store/render stay unchanged.
3. **Never fatal**, no model calls; the signals golden test must pass unchanged.
4. **Debug helper for the PM:** a `python -m src.processors.dates_ahead --db PATH --today YYYY-MM-DD` entry point (or a small function the PM can call) that opens the database **read-only** (`sqlite3.connect("file:PATH?mode=ro", uri=True)`), runs the selection over the stored extractions with the given run date, and prints `date | source | text` per entry. It must not write anything. If extractions with article text are not available from the database alone, print what is available and explain in the PR notes; do not invent data.

## Tests (`tests/test_dates_ahead.py`)

Synthetic, fictional sentences only (public repo). Cover: explicit "Dec. 11" and "11 December"; "on Friday" with "will" → next Friday; "by Friday's deadline"; "last Friday" excluded; "said on Friday" excluded; "was held Friday" excluded; weekday absent from the article text → excluded; date outside the window; date before the run date; December→January year roll; the model `event_date` path still works; both sources for one article → earliest; no generate calls (stub call count unchanged).

## Rules

- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit.
- Do not change the extraction prompt or schema. Do not open or edit any `.env*` file.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set dates-ahead-scan `Status:` to `Complete`, tick its code criteria (leave the real-data and [HUMAN] ones for the PM), and correct the Files table to what you built.
- Commit message: `feat: find upcoming dates in extraction sentences (dates-ahead-scan)`
