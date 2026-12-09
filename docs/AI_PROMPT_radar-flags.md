# AI Development Prompt — radar-flags

**Branch:** `feature/radar-flags` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: radar-flags). Where this file differs, this file wins.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM)

- The downstream tool's half is built. The contract is one host directory, named by the host variable `MORNING_BRIEF_LINK_DIR`:
  - `interests/*.toml`: interests files written by the host, with `action = "flag"`.
  - `flags/YYYY-MM-DD.jsonl`: flag records written by the brief.
- Host variables do not reach the container: `docker-compose.yml` sets `MORNING_BRIEF_INTERESTS` itself. `scripts/run-pipeline.sh` already adds `docker-compose.credentials.yml` only when a credential exists; follow that pattern.
- Interest scores drive article selection, the per-feed `min_interest` gate, section order and the token budget. A flag file may hold dozens of terms, so **flag files must not change any of those**.
- The downstream reader accepts http(s) URLs up to 2048 characters, 50 records and 1 MB a file, and reads a file again when its content changes.
- This repo is public: call it "a downstream triage tool"; name no private project or path.

## What to build

1. **Container wiring:** `docker-compose.link.yml` mounts `${MORNING_BRIEF_LINK_DIR}/interests` at `/app/link/interests` read-only and `${MORNING_BRIEF_LINK_DIR}/flags` at `/app/link/flags`, and sets `MORNING_BRIEF_LINK_DIR=/app/link`. `run-pipeline.sh` adds it only when the variable is set and both directories exist, together with the credentials file when that applies. Otherwise the compose command is unchanged. Nothing else of the directory is mounted.
2. **Flag files** (`src/processors/flags.py`): `interests/*.toml` in name order, at most 20 files of 100 KB. Also honour `action = "flag"` in an operator file from `MORNING_BRIEF_INTERESTS`: such a file is then a flag file only. Each has an optional `label`, `min_score` (default 3) and `[keywords]` (term = weight 1 to 5). A file with another action or none in the link directory is ignored with a warning. Bad files and entries are skipped with a warning.
   - They add their `label` to matching bullets through the existing label path, and produce flags. They never enter `Interests.keywords` or `feed_minimums`. Test that selection, gate, section order and request bodies are identical with and without them.
3. **Flagging:** today's stored articles in the `reader` or `reading` lane, not duplicates, posts, promos or roundups. The score is the sum of that file's matching weights, and an article counts once, under the file where it scores highest. At most `FLAGS_PER_RUN` (5; 0 turns it off), highest score first, then newest, and no more than 2 per source.
   - URLs flagged in the last 30 days are skipped, using a table in the database. Upgrade an existing database in place.
   - The record is exactly as in the criteria, one JSON object per line, ASCII-escaped. `what_happened` is the validated text, or null when the article was not extracted.
   - Write atomically inside `flags/`, keeping the day's earlier records on a same-day re-run and adding none twice. The database is updated only after the file is in place. Refuse a symlink at the target.
4. **Never fatal:** any error logs and the brief goes on. `last_run.json` gets `flags: {files, matched, written}`.
5. README: the contract, the file format and the setting, in generic words. Do not open or edit any `.env*` file.

## Tests (`tests/test_radar_flags.py`, plus `tests/test_run_pipeline.py`)

Cover every criterion and rule, including: the compose arguments in all four combinations of credential and link directory; a missing `flags` directory; a read-only `flags` directory; two files matching one article; `min_score`; the per-source limit; a 30-day repeat; a crash between the file and the database; a same-day re-run; hostile titles (newlines, control characters, 10,000 characters, embedded instructions); a 3,000-character URL; a `javascript:` URL; a dropped `what_happened`; releases and signals-only articles never flagged. The signals golden test passes unchanged. Fictional content only.

## Rules

- Run `ruff check . && ruff format --check .`, `shellcheck` on changed shell files and `pytest tests/ -q` before EVERY commit. hub runs Python 3.14 and the sandbox 3.11.
- Regular expressions on article text must run in linear time (CodeQL blocks the merge otherwise).
- Do not change the extraction prompt or schema.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set radar-flags `Status:` to `Complete`, tick its criteria and correct its text to what you built.
- Commit message: `feat: flag articles for a downstream triage tool (radar-flags)`
