# Plan: extraction-fidelity

**Plan type:** features
**Target repo:** morning-brief
**Part:** 1 of 1
**Created:** 2026-11-30

## PM Kickoff

- **First action:** add the two features below to the DEVPLAN, after the brief-v2 features already queued.
- **Run mode:**
  - `teaser-gate`: overnight.
  - `qualifier-fidelity`: supervised. It changes the extraction prompt, so its first live results need review.
- **Operator setup:** none.
- **Supersedes / overlaps:**
  - The in-session NPR fetch fix (fix/ branch) reduces how often `teaser-gate` fires but doesn't replace it.
  - `qualifier-fidelity` reuses `summary-bakeoff` for measurement.
  - Neither changes the signals lane.

## Why this plan

The PM traced two errors from the 2026-11-29 edition back to the stages before the writer:

1. **Lost qualifiers:** extraction kept a number but dropped the conditions attached to it. "Stayed the fine pending a petition, and reimbursed the amount already paid" became "stayed the fine and reimbursed $14,400". The writer reproduced the stripped version faithfully. Numbers without their conditions read as different facts.
2. **Writing from a teaser:** an article page failed to fetch, so the only text was a feed teaser of about 30 words. The writer treated it as a full source and wrote stated facts from it, and it landed in a section chosen by feed category.

## Open Questions

- default: 150. What minimum number of fetched body words counts as a real article (`MIN_BODY_WORDS`)?
- default: show the "Also in the headlines" list. Teaser-only items appear as linked headlines at the end of their section. Show them, or drop them entirely?

## Constraints

- **Signals unchanged:** `signals-golden-test` passes with no fixture edits. The signals lane may keep using teasers as it does today.
- **Code-only checks:** both checks below run in code over extraction fields. They add no model calls.
- **Synthetic fixtures** only.

## Features

## Feature: teaser-gate

**Branch:** `feature/teaser-gate`
**Depends on:** none
**Status:** Not Started
**Requires:** ai

### Goal

An article whose page didn't fetch, or came back as little more than its feed teaser, is never used as a source for written, cited prose.

### Acceptance Criteria

- [ ] **Marking teaser-only:** an article is marked `teaser_only` when its fetch failed or its extracted body has fewer than `MIN_BODY_WORDS` words (config, default 150).
- [ ] **Excluded from writing:** teaser-only articles are excluded from section summaries, story updates, citations and Reading.
  - Test: a fixture run with one teaser-only article produces no sentence citing it.
  - Test: a stub Claude client records that the teaser was never in its input.
- [ ] **Headline list:** teaser-only articles render in an "Also in the headlines" list at the end of their section, showing title, source and link only, with no generated text. Turned off by a config flag (the test covers both settings).
- [ ] **Run report:** the run report gives a per-feed count of teaser-only articles, so a feed that persistently fails to fetch shows up without a manual audit. The test reads the report file.
- [ ] `signals-golden-test` passes unchanged
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `morning_brief/fetch.py` (existing fetcher) | Modify | record fetch outcome and body length |
| `morning_brief/gate.py` | Modify | `teaser_only` filter before writing |
| `morning_brief/templates/` | Modify | "Also in the headlines" list |
| `morning_brief/report.py` (existing run report) | Modify | per-feed teaser-only counts |
| `tests/test_teaser_gate.py` | Create | criteria above |

### Key Decisions

- **Headlines, not summaries:** a teaser-only item is shown as a headline, not summarized. A teaser is too thin to cite, but the headline still tells the reader the story exists.

## Feature: qualifier-fidelity

**Branch:** `feature/qualifier-fidelity`
**Depends on:** none
**Status:** Not Started
**Requires:** both

### Goal

Numbers and dated facts keep their conditions (pending, already paid, estimated, proposed, if approved, per year) from extraction through to the written sentence.

### Acceptance Criteria

- [ ] **Extraction field:** each numeric or dated fact gains `qualifiers: [str]`, short phrases taken from the source. The extraction prompt says a qualifier that changes a fact's meaning must be kept.
- [ ] **Writer rule:** the writer prompt says a number's qualifiers stay with it in the same sentence.
- [ ] **Validator check:** a written sentence that contains a number matching a fact with non-empty `qualifiers`, but none of those qualifiers' content words, is dropped.
  - Fixture: "reimbursed $14,400" with a qualifier "already paid" is dropped; "reimbursed the $14,400 she had already paid" is kept.
  - A number whose fact has no qualifiers is unaffected.
- [ ] **Measurement:** `summary-bakeoff` gains a qualifier-capture score: the share of ten synthetic fixture articles whose planted qualifiers survive extraction.
  - It reports that score next to a **control arm** that passes source sentences through unchanged, so a high score can't come from echoing the source (see the tech radar entry "Background shortcuts in benchmark scores").
  - Running the bakeoff CLI on the fixtures prints both scores, exit 0.
- [ ] [HUMAN] review one live edition for numbers that lost their conditions
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `morning_brief/extract/schema.py` | Modify | `qualifiers` field |
| `morning_brief/extract/prompts/` | Modify | keep meaning-changing qualifiers |
| `morning_brief/writer/prompts/` | Modify | qualifiers stay with their number |
| `morning_brief/validate/qualifiers.py` | Create | number/qualifier check |
| `morning_brief/bakeoff/` (summary-bakeoff) | Modify | qualifier-capture score and control arm |
| `tests/test_qualifiers.py` | Create | validator criteria |
| `tests/fixtures/v2/qualifiers/` | Create | ten synthetic articles with planted qualifiers |

### Key Decisions

- **Drop, don't fix:** the validator drops a qualifier-less sentence rather than trying to repair it. That's cheap, and a missing sentence is better than a misleading one.
- **Measure the model:** qualifier capture depends on the model's behavior, so it's tracked as a bakeoff score rather than asserted as a pass/fail unit test.
