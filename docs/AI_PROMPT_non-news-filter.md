# AI Development Prompt — non-news-filter

**Branch:** `feature/non-news-filter`
**Base:** `feature/relative-time-gate` (stacked; rebased onto develop by the PM)

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: non-news-filter) for the full acceptance criteria.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM)

- Extraction already returns `section` (the reader section an article belongs to, by topic). See the field list in the extraction prompt in `src/summarizers/local.py`. `src/processors/lanes.py` `route_articles` applies it, and `drop` removes the article.
- Routing failures on 2026-12-02:
  - AI-lab model releases and an AI-lab training delay landed in "Crypto / Web3 / ReFi";
  - a museum membership-discount ad landed in Art;
  - a history essay was stitched into US Politics.

## What to build

1. **Extraction field `kind`:** one of `news`, `promo` (ads, discounts, sponsored or membership offers), `opinion`, `essay` (history or explainer without a news event). Add it to the extraction prompt and parser. A missing or invalid value counts as `news`, so old rows still work.
2. **Routing (`route_articles`):**
   - `promo` → dropped (same as `drop`).
   - `opinion` and `essay` → dropped from sections whose `config/sections.toml` entry lacks `allow_opinion = true`. No section sets it yet; add the key as documented and default it to false.
3. **Topic routing prompt:** add explicit lines to the `section` instructions: AI labs, models and AI policy go to software-dev, even when the feed is a crypto feed; crypto means blockchain, tokens and exchanges.
4. **Tests in `tests/test_non_news_filter.py`:**
   - a promo is dropped;
   - an essay is dropped from us-politics;
   - news is kept;
   - an invalid `kind` counts as news;
   - parsing an extraction reply with `kind` works.
   Use a stub Ollama reply with fictional names. For the prompt text, assert the AI-lab line is present.
5. DEVPLAN: set non-news-filter `Status:` to `Complete` and tick ONLY its own non-HUMAN criteria.

## Rules
- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. The signals golden test must pass unchanged. Signals read raw articles, so `kind` must not change them.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- Commit message: `feat: extraction kind drops promos and keeps essays out of news sections (non-news-filter)`
