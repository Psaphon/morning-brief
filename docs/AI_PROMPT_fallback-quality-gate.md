# AI Development Prompt — fallback-quality-gate

**Branch:** `feature/fallback-quality-gate`
**Base:** `fix/section-merge` (stacked; rebased onto develop by the PM)

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: fallback-quality-gate) for the full acceptance criteria.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM)

- Both writer paths already run `validate_filler` (`src/validators/rules.py`): the local fallback through `validate_briefing` → `_apply_filler` in `src/summarizers/local.py`, Claude through `check_chunk_filler`. Extend those; don't add a parallel pipeline.
- `check_truncation` only looks at the paragraph's LAST sentence, and only for abbreviations and dangling prepositions. The 2026-12-02 failures were sentences cut off before their citation, anywhere in the paragraph: "noting that he himself had [[1,2]]", "The Declaration of Independence cited [[5,6]]", "Anthropic stated that Claude can exhibit [[6]]".
- Filler patterns live in `config/filler-patterns.toml` `[meta]` (case-insensitive regexes, no code change needed to add one).
- Alerts: `WriterRun.alerts` (`src/summarizers/claude_writer.py`) reach `last_run.json` via `src/main.py`. The writer spend-cap alert in `src/summarizers/writer.py` `_cap_reached` is the pattern to copy.

## What to build

1. `rules.py`:
   - **`cutoff`:** a sentence whose text, with any trailing `[[…]]` markers removed, does not end in terminal punctuation (`.`, `!`, `?`, or a closing quote/bracket after one) is dropped. This applies to every sentence, not only the last. The existing `truncated` stays.
   - **`dangling`:** a paragraph-initial sentence that opens with a back-referring demonstrative ("This", "These", "That", "Those", "Such" + a noun) is dropped when it is the first sentence of the section, or when the sentence before it was dropped.
   - **`repeat`:** within one section's text, a sentence whose content words (lower-cased, stop words removed, length ≥ 4) overlap ≥ 70% with an earlier kept sentence is dropped.
   - Add the new reasons to `REASONS`; drops are counted like the existing ones.
2. `config/filler-patterns.toml`: add summary-sentence patterns that match "These promotions and awards highlight ongoing engagement within the creative industries", "These upcoming events indicate a sustained focus on …" and "Developers will be watching …". Don't match ordinary news sentences: add a negative fixture.
3. **Banner:** segments from `_local_section` carry `"writer": "local"` (check what Claude segments carry already). The dashboard template renders a visible note on local sections: "Local draft: not checked by the section writer".
4. **Alert:** in `write_sections`, when `run.fallback >= 3`, append one alert to `run.alerts`: "N of M sections fell back to the local writer (top drop reasons: …)". Take the reasons from `run.dropped`.
5. Tests in `tests/test_fallback_quality.py` cover each rule, using the fixtures above with fictional names. Also:
   - a Claude-path chunk ending in proper punctuation before `[[1]]` is kept;
   - the banner renders only on local sections;
   - the alert fires at 3 fallbacks and not at 2.
6. DEVPLAN: set fallback-quality-gate `Status:` to `Complete` and tick ONLY its own non-HUMAN criteria.

## Rules
- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. The signals golden test must pass unchanged.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- Commit message: `feat: fallback quality gate — cutoff, dangling, repeat rules, local banner and alert (fallback-quality-gate)`
