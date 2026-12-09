# AI Development Prompt — story-threads

**Branch:** `feature/story-threads` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: story-threads) for the full acceptance criteria.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM)

- **Pipeline order** (`src/main.py` `run_pipeline`): extraction → validator → `is_fresh` → `db.save_extraction` → signals → `write_sections(reader_db, ...)` → render. `reader_db` is a `ReaderLaneDB` (`src/processors/lanes.py`) that routes articles to display categories using the slugs in `config/sections.toml`. Story config uses the slugs; stored `section` is the slug.
- **Articles are deleted after 2 days** (`db.cleanup_old_articles`). `story_items` must therefore keep its own copy of what it needs (title, url, source, date) and must not cascade or break when the article row is gone. Follow how the filings tables sit outside retention. Create the tables in `src/db.py` `SCHEMA`/`_migrate`, so an existing live database upgrades in place.
- **The local model over-reports "ongoing":** on 2026-12-08 it marked 53 of 76 articles `status: ongoing`. `ongoing_hint` will be noisy too, so never create a story from it alone. Word its prompt rule narrowly: true only for one specific, named story that has developed over several days and will continue (a trial, a war, a bill, a strike), not a general topic.
- **`topic_keys` must identify the story, not the subject.** Ask for proper names and specific terms ("Example Bay bridge", "harbor strike"), not "politics" or "AI". Normalize case and whitespace. A single shared generic key must not match: require at least 2 shared keys, for matching and for creation.
- **New extraction fields are optional.** A missing or malformed `ongoing_hint` / `topic_keys` becomes `False` / `[]`; it must never fail an extraction that parses today (`src/summarizers/schema.py`). Posts (`extract_post`) have no section and no keys.
- **Claude calls** go through the existing client in `src/summarizers/claude_writer.py` (`request_section` error handling, `load_api_key`, `cost_usd`) and the spend guard in `src/summarizers/writer.py` (`_cap_reached`, `_record_usage`). Refactor the HTTP part into a shared helper rather than copying it. Check the monthly cap before every story call.
- **Validation:** the `today` paragraph goes through the same checks as a section (`check_section`: grounding, attribution, tone, filler, citations), against that story's articles of today.
- **Same-day rerun:** `write_sections` reuses an existing briefing. Matching and lifecycle must also be idempotent for a second run on the same date (no duplicate items, no second new story).

## What to build

1. **Store** (`src/stories/store.py`): the tables and lifecycle in the criteria. All dates are UTC, and functions take `today` as a parameter (no hidden clock). A pinned story never goes dormant or closes by age. A new match reactivates a dormant story; a closed one stays closed.
2. **Match** (`src/stories/match.py`): keyword shortlist, then one local-model yes/no on the top candidate. Use the existing Ollama call helper and structured output. On any Ollama error the answer is "no". Cap the confirm calls per run (config, default 20).
3. **Freshness hook:** `is_fresh` gets its answer from the story matcher for stale facts only (pass a callable or a set from `main.py`; no global state). With no active stories, behavior is unchanged and no model call is made.
4. **Writer** (`src/stories/writer.py`): one call per story, at most `STORY_MAX_CALLS`. Order: pinned first, then most items today. Structured JSON reply `{today, background}`.
   - **Background must not drift.** Every sentence of the new background is grounding-checked against the previous background plus today's article texts. Over 120 words, or any sentence that fails: keep the previous background unchanged and log it. For a new story, a failed background is stored as "".
   - If the call fails, the cap is reached, or `today` does not survive validation, the story's articles go back into the normal section summary. No article may be lost and none may appear in both.
   - `SUMMARY_WRITER=local`: matching and lifecycle still run; no story block is written.
5. **Segments:** story blocks are stored in `segment_map` as segments with `"kind": "story"` plus slug, title, day number and background, placed before their section's segment. Existing segments without `kind` must render as before. If all of a section's articles went to stories, the section still shows its stories and makes no empty writer call.
6. **Render** (`src/publishers/html.py`, `templates/dashboard.html`): per the criteria, with `<details>` for "The story so far". Titles, backgrounds and text come from the web through a model: escape them (the client-side renderer uses `textContent`, never `innerHTML`, for these). `terminal.py` and `email.py` must not crash on story segments.
7. **Config** (`src/config.py`): `STORY_THREADS_ENABLED` (default true), `STORY_SECTIONS` (default `world-news,us-politics,crypto`), `STORY_NEW_PER_DAY` (2), `STORY_MAX_CALLS` (5), `STORY_DORMANT_DAYS` (10), `STORY_CLOSE_DAYS` (60), `STORY_MAX_CONFIRMS` (20). Document them in the README's configuration section. Do not open or edit any `.env*` file.
8. **CLI:** the four `stories` subcommands. An unknown slug exits non-zero with a clear message.
9. **Never fatal:** any exception in story code is logged, and the brief is produced as if the feature were off.
10. **Counts:** `last_run.json` gets `stories: {active, new, written, fallback}`.

## Tests (`tests/test_stories.py`)

Cover every criterion, plus: upgrade of an existing database without the tables; a story whose articles were deleted by retention still lists and renders; one shared key does not match; Ollama down means no match and no crash; a drifting background is rejected; a failed story call returns its articles to the section; a same-day rerun changes nothing; a `<script>` in a title is escaped; an exception in the matcher still yields a full brief. Fictional names only (public repo). Use `tests/stub_claude.py` and the existing Ollama stubs. Execute the real `write_sections` and `render_dashboard`; do not mock them.

## Rules

- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. The signals golden test must pass unchanged.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set story-threads `Status:` to `Complete` and tick only its own non-HUMAN criteria.
- Commit message: `feat: story threads — persistent ongoing stories with background and daily update (story-threads)`
