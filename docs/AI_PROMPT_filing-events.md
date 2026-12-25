# AI Development Prompt — filing-events

**Branch:** `feature/filing-events`
**Base:** `develop`

Read `CLAUDE.md`, `docs/DEVPLAN.md` (`## Feature: filing-events`, the acceptance criteria) and
`docs/SIGNAL-SCHEMA.md` **§12**. The JSON schema `docs/schemas/signals-filings.schema.json`
already allows `guidance`, `acquisition`, `agreement` and `exec_change`, and requires
`direction = null` for the last three. Do NOT push. Do NOT change the schema or SIGNAL-SCHEMA.

The fetcher already stores 8-Ks with items `2.02,7.01,8.01,1.01,2.01,5.02`
(`DEFAULT_FILINGS_ITEMS`). Today only 2.02 filings are extracted and emitted
(`Database.filings_for_extraction`, `build_events` in `src/publishers/signals_filings.py`).
**EDGAR only:** `wire-feeds` is held, so there are no untagged wire releases. Every new
record has `origin = "edgar"`, an `accession` and `wire_id = null`.

## What to build

### `src/processors/filing_events.py` (new)

- `ITEM_EVENTS = {"1.01": "agreement", "2.01": "acquisition", "5.02": "exec_change"}`.
- `GUIDANCE_ITEMS = ("7.01", "8.01")`.
- `event_types(items: str) -> list[str]`: pure code, no model call. Rules:
  - One entry per mapped item, in the order `agreement`, `acquisition`, `exec_change`, with no
    duplicates.
  - Never returns `earnings` or `guidance`; those depend on extracted facts.
- `is_guidance_candidate(items: str) -> bool`: true when the filing has 7.01 or 8.01 and
  **no** 2.02. A 2.02 filing stays on the earnings path only.

### Extraction (`src/db.py`, `src/processors/filing_facts.py`)

- `filings_for_extraction` returns 2.02 filings **plus** guidance candidates. Keep it oldest
  first.
- A guidance candidate runs through the same `extract_filing`, with the same prompt and the
  same verification. It is a normal facts row, and the EPS and revenue fields are usually null.
- Do not change the earnings code path, the prompt text or the verification.
- `previous_earnings_facts` stays 2.02-only. Do not change it.
- `earlier_guidance` keeps returning rows from any item. A 7.01 guidance update is the correct
  baseline for the next comparison. Add a test that shows this: a 7.01 update, then a 2.02
  release with the same metric and period, gives a `guidance_change` against the update.
- Filings that are only 1.01, 2.01 or 5.02 are never sent to the model.

### Emitting (`src/publishers/signals_filings.py`)

Refactor `build_events` so that each stored filing yields zero or more records. Keep the
existing checks (universe stock, parseable `accepted_at`, not later than fetch, window,
not after `now`) and apply them once per filing.

- **earnings:** exactly today's logic and fields. Earnings records must stay byte-identical.
- **guidance:** the filing is a guidance candidate, has a facts row with `status != "failed"`,
  has a verified guidance range (`guidance_low` and `guidance_high` not null), and has
  EPS and revenue both null. If the release also has current EPS or revenue, skip it and log
  the count. Do not label results as guidance.
  - `components`: `guidance_change` comes from the stored column; the other three keys are
    null.
  - `direction` and `direction_n` come from the stored facts row, computed by the existing
    `compute_direction`. `direction` is null when `direction_n == 0`.
- **agreement / acquisition / exec_change:** one record per `event_types(items)` entry. This
  includes 2.02 filings, so a 2.02+5.02 filing gives an `earnings` and an `exec_change`
  record. It needs no facts row.
  - `direction = null`, `direction_n = 0`, and all four components null.
  - `period_end = null`.
- Every record keeps `knowable_at` as `accepted_at`, and `in_model_window` works as today.
- Sort by (`knowable_at`, `ticker`, `event`). The `event` key is new and only breaks ties;
  check that it doesn't reorder the existing golden file.
- The history file (`build_events(..., windowed=False)` in the backfill) picks the new records
  up automatically. Confirm that with a test, and don't add a second code path.
- Log one INFO line per run with the counts per event type.

### Golden file

Regenerate `tests/fixtures/brief_fixture/signals-filings.golden.json`. Add synthetic filings
to its fixture setup: one each of 1.01, 2.01, 5.02 and 7.01 with verified guidance, one 8.01
with no guidance, and one 2.02+5.02. Use made-up CIKs and accessions that match the patterns,
and fictional companies only.

The diff of the golden file must only **add** records. Write a test that loads the earnings
records from the previous golden file and compares them field by field with the new output.
Commit the previous earnings records as
`tests/fixtures/filings/earnings-records.pre-filing-events.json` to compare against.

### Tests (`tests/test_filing_events.py`)

- `event_types` and `is_guidance_candidate` cover every item combination in the criteria,
  plus an unknown item and an empty string.
- One fixture per event type, run through `build_events`. Check that each validates against
  the schema, and that non-guidance events have `direction` null, `direction_n` 0 and null
  components.
- A 7.01 with verified guidance gives `guidance` with the computed `guidance_change` and
  `direction`. A 7.01 or 8.01 without verified guidance gives nothing. A failed facts row
  gives nothing.
- Item-only filings never reach the model: use a stub Ollama that records calls and assert
  zero calls for 1.01, 2.01 and 5.02.
- The history file contains the new records.
- The `earlier_guidance` baseline test described above.

## Rules

- `tests/test_signals_golden.py`, `tests/test_filings_signals.py`, `tests/test_filing_facts.py`
  and `tests/test_filings_backfill.py` pass. Only change their assertions where they count
  records, and say which ones in the commit body.
- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit.
- Do NOT push. Do NOT touch `src/publishers/signals.py`, the scorer, the JSON schema,
  `docs/SIGNAL-SCHEMA.md`, `edgar.py` or the extraction prompt.
- Don't put fake executables in `/tmp`.
- Update the DEVPLAN entry's Files table if you touch more files than it lists. Leave Status
  alone.
- Commit message:

```
feat: emit agreement, acquisition, exec-change and guidance filing events

Items 1.01, 2.01 and 5.02 map to typed events in code, with direction
null. 7.01/8.01 releases without 2.02 are extracted like earnings and
become guidance events only when a verified guidance range is found.
Earnings records are unchanged; the golden file only gains records.
```
