# AI Development Prompt — section-polish

**Branch:** `feature/section-polish` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: section-polish) for the acceptance criteria. Where this file differs, this file wins.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM)

- `config/sections.toml` is already the closed section list, loaded by `load_sections` (`src/processors/lanes.py`). Its `name` doubles as the feed-category prefix and as the key everything else uses (routing, stories, `segment["topic"]`, stored briefings, the collapsed list). **Never change a `name`, and never use a title as a key.**
- `write_sections` (`src/summarizers/writer.py`) builds sections in the order articles arrive; story segments come before their section's segment. `src/publishers/html.py` then builds the cited page. Check where page order is decided today, and change it in one place.
- `build_request` (`claude_writer.py`) is shared by the Claude writer and `bakeoff`. The local paths are `generate_section_local` and `generate_daily_briefing` in `local.py`. Story calls use `article_lines` in `src/stories/writer.py`.
- `interest_score(article, interests)` is in `src/processors/interest.py`; `main.py` already loads the interests for the page.
- `_collapse_duplicates` (`html.py`) already computes "also covered by" for the headline list. The cited Sources list does not use it.

## What to build

1. **Titles:** an optional `title` per section in `config/sections.toml` (no new file): "Crypto", "Tech and AI", "Art", "Science and Space"; the others need none. A missing title shows the name. Titles are applied only when rendering (HTML page, terminal, email), including the heading above a section's stories. The models still get the raw name, so prompts do not change. Stored briefings from before this feature render with titles too. An empty or non-string title is a config error like the others.
2. **Order:** sections sorted by the highest `interest_score` among their articles, counting articles used by stories. Ties, and everything when there are no keywords, keep today's order. Reading stays where it is now. Apply it where the segments are built, so the page, terminal and email agree and a same-day reuse keeps the stored order.
3. **Token budget:** one shared helper, used by every request that sends article text to a writer: Claude section, story, local section, whole-brief local, and `bakeoff`.
   - Estimate the **whole request** (system text, instructions and articles) with `CHARS_PER_TOKEN`.
   - Claude: `WRITER_MAX_INPUT_TOKENS` (default 12000). The largest section on 2026-12-08 was well under that, so the default must change nothing on a normal day. Local: `BRIEFING_NUM_CTX` minus the request's own output allowance. `bakeoff` uses the smaller of the two, so every model sees the same articles.
   - Over budget: drop the lowest-interest articles (ties: last in today's order first) until it fits, keeping at least one. If one article alone is too big, shorten its details, then its summary, at a sentence end. Log one WARNING per request with the section and the count.
   - Dropped articles are gone from that request only. They stay in the headline list, and validation uses only the articles that were sent. An article dropped from a story request returns to its section, as for a failed story.
4. **Also covered by:** each entry in "Sources (N)" lists its duplicates as links, named by outlet, following `duplicate_of` chains. Skip duplicates with the same URL and any that are themselves cited in that list. Links are http(s) only. The client-side renderer uses `textContent`, never `innerHTML`. Old stored briefings render as before.
5. Document `title` and `WRITER_MAX_INPUT_TOKENS` in the README's configuration section. Do not open or edit any `.env*` file.

## Tests (`tests/test_section_polish.py`)

Cover every criterion, plus: routing and story matching still work with titles set; an old stored briefing gets titles; interest order with and without an interests file, with stories, and Reading unmoved; with the defaults, the request bodies for a normal fixture day are byte-identical to develop's; a tiny budget for each of the five request kinds, checked on the body the stub received; one oversized article; a duplicate chain; a `javascript:` duplicate URL; a `<script>` in an outlet name. Run the real `write_sections` and `render_dashboard` with `tests/stub_claude.py` and the Ollama stubs. Fictional names only (public repo).

## Rules

- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. The signals golden test must pass unchanged.
- Do not change any extraction prompt or schema.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set section-polish `Status:` to `Complete`, tick its criteria and correct its text and Files table to what you built.
- Commit message: `feat: section titles, interest order, token budget and duplicate links (section-polish)`
