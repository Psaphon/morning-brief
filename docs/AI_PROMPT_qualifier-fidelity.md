# AI Development Prompt — qualifier-fidelity

**Branch:** `feature/qualifier-fidelity` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: qualifier-fidelity). Where this file differs, this file wins.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM)

- The extraction prompt and schema are `EXTRACTION_PROMPT` (`src/summarizers/local.py`) and `EXTRACTION_SCHEMA` (`src/summarizers/schema.py`), not `processors/extractor.py`. `numbers` is a list of strings that signals and the grounding check read: **do not change it.**
- **The local model skips optional fields.** On 2026-12-08, adding one optional field made it drop `people`, `claims`, `section` and `kind` from all 113 articles while every test passed. Every field sent to the model must be in `required`, except `ticker_sentiment`. Keep `PARSE_REQUIRED` as it is.
- Output is capped by `EXTRACT_NUM_PREDICT`, and a cut-off reply fails the article. The new field must stay small.
- Writer checks run per sentence inside `check_section` / `_chunk_failure` (`claude_writer.py`), and for local text in `validate_briefing` and `generate_section_local`. Story text goes through `check_section` too. Drops are counted by reason in `WriterRun.dropped` and `last_run.json`. On 2026-12-08 the misattribution check alone dropped 13 chunks and cost one section, so **a wrong drop has a real price**.
- `tests/test_art.py` pins a hash of the extraction prompt and schema. Update it on purpose, with a comment.

## What to build

1. **Extraction field** `qualified_numbers`: at most 5 items `{number, qualifier}`, after `claims` and before `section`. `number` is copied as in the article; `qualifier` is the article's own short phrase (at most 8 words) that changes what the number means: proposed, pending, estimated, up to, if approved, already paid, per year, over ten years, alleged. `[]` when no number has one. One short prompt rule, with one example that uses fictional facts.
   - Parsing: a malformed item is dropped and a malformed field becomes `[]`; it never fails an extraction. In code, keep an item only if its number and its qualifier both occur in the article text (case, whitespace and quote style ignored). Posts have none. Stored extractions without the field still load.
2. **Writers:** `article_lines` adds a "Conditions:" list ("$14,400: already paid") when there are any; `_briefing_text` adds them in the same form for the local writer. Both writer prompts and the story prompt get one rule: keep a number's condition with it in the same sentence, or leave the number out. `grounding_text` must cover the new lines.
3. **Check** (`src/validators/qualifiers.py`): a sentence fails when it uses a qualified number of an article it cites and keeps no trace of the condition.
   - Match the normalized number with its unit: "$14,400" is not "14,400 people"; "$1.2 million" equals "$1.2M". Skip plain years and unit-less numbers below 100.
   - The condition counts as kept when the sentence shares a content word with the qualifier (light stemming), **or** uses a word from the same family. Families live in `config/qualifier-families.toml`: proposed/planned (would, could, plan, propose, seek, request, if, pending, await, until), estimated (about, around, nearly, roughly, estimate, expect, forecast, up to, as much as), past payment (already, had paid, previously), alleged (accuse, allege, claim, charge), rate (per, a year, annual, monthly, each, over, "-year"). One family per qualifier, chosen by its words; a qualifier in no family needs a shared content word.
   - If the same number is also given without that condition in another cited article, or in the same article's `what_happened`, the sentence passes.
   - `QUALIFIER_CHECK` = `enforce` (default), `warn` or `off`. Warn logs the sentence and keeps it.
   - Reason `qualifier` in the drop counts and in the "dropped a chunk" log line, with the number and the condition.
4. **Measurement:** `bakeoff --qualifiers` (or the CLI form that fits) runs the real extraction on the ten fixture articles and prints the capture score next to the control arm. The control arm returns each article's own sentences as its qualifiers, scored by the same function. Because echoing would score high on capture alone, also print **precision** (the share of returned qualifiers that were planted) for both arms. Include at least 3 plain numbers per article that have no condition. Exit 0.
5. README: the new setting. Do not open or edit any `.env*` file.

## Tests (`tests/test_qualifiers.py`)

Cover every criterion and rule above, including: both DEVPLAN fixture sentences; "would cost $5 million" for "proposed"; "$5 million" against "5 million people"; a year; a small count; a bare duplicate in another cited article; an invented qualifier dropped at parse; the model's schema has every field required except `ticker_sentiment`; an old stored extraction; a story paragraph; the local path; all three modes; a full `write_sections` run with the stubs showing the count in `last_run.json`. Fictional content only (public repo).

## Rules

- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. The signals golden test must pass unchanged. hub runs Python 3.14 and the sandbox 3.11.
- Change nothing else in the extraction prompt.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set qualifier-fidelity `Status:` to `Complete`, tick its non-HUMAN criteria and correct its text and Files table to what you built.
- Commit message: `feat: numbers keep their conditions from extraction to sentence (qualifier-fidelity)`
