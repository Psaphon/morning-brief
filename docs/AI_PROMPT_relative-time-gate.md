# AI Development Prompt — relative-time-gate

**Branch:** `feature/relative-time-gate`
**Base:** `feature/fallback-quality-gate` (stacked; rebased onto develop by the PM)

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: relative-time-gate) for the full acceptance criteria.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM)

- `src/processors/freshness.py` `is_fresh()` keeps a fact whose `event_date` is missing or unparseable. That is the likely way 11-03 and 11-24 items reached the 2026-12-02 brief. It runs once, at extraction time in `src/main.py`.
- The extraction prompt in `src/summarizers/local.py` asks for `event_date` (the field list near the top of that file).
- Writer input: `build_request` in `src/summarizers/claude_writer.py` (Claude) and `_build_briefing_prompt` / `_briefing_summaries` in `src/summarizers/local.py` (fallback). Neither shows the event date or the brief date today.
- Validators: `src/validators/rules.py` (`validate_filler`, `check_chunk_filler`) run on both paths. Add the new check there so both get it.

## What to build

1. **Writer input:** each article block states its event date relative to the brief date, e.g. "When: yesterday (2026-12-01)", "When: 2026-11-03 (29 days ago)", "When: tomorrow (2026-12-03)". The system prompts gain one line: "Write tense from the brief date: past events in past tense; never 'today' or 'tomorrow' for an event on another date." Store the brief date on the articles once (e.g. `brief_date` passed down); don't call `datetime.now()` in several places.
2. **Tense check (`stale_tense` reason):** a sentence is dropped when it cites only articles whose `event_date` is before the brief date and it contains "today", "tonight", "tomorrow", "this morning", "is scheduled to", "will meet", "will vote", "will testify" or "ahead of". Keep the word list in `config/filler-patterns.toml` under a new `[stale_tense]` table. Both paths: Claude chunks via `check_chunk_filler` (pass the cited articles' event dates), local via `validate_briefing`.
3. **Missing event dates:** count facts saved with no parseable `event_date` and add the count to run metadata (`last_run.json`, next to the validator counts). Log one INFO line per run with the article ids. Don't change `is_fresh`'s keep-on-missing rule (that's a product decision); make it visible.
4. **Tests in `tests/test_relative_time.py`, with a frozen clock:**
   - a 12-01 event reported on 12-02 renders "yesterday" in the request;
   - "Senators will meet today to choose a leader." citing that article is dropped;
   - the same sentence for a 12-03 event is kept;
   - the missing-date count appears in the metadata.
   Use fictional names.
5. DEVPLAN: set relative-time-gate `Status:` to `Complete` and tick ONLY its own non-HUMAN criteria.

## Rules
- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. The signals golden test must pass unchanged.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- Commit message: `feat: relative event dates in writer input and stale-tense check (relative-time-gate)`
