# AI Development Prompt — art-of-the-day

**Branch:** `feature/art-of-the-day` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: art-of-the-day). Where this file differs, this file wins.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM against the live APIs on 2026-12-08)

- **The Met retired `/public/collection/v1/search` on 2026-10-01 (HTTP 410), so the page has had no artwork since.** Use `/public/collection/v1.1/search` (`q`, `hasImages`, `isPublicDomain`, `offset`, `limit`; same `total` and `objectIDs` shape). `isPublicDomain` did not narrow the count, so check each object's own `isPublicDomain`. `/v1/objects/{id}` still works.
- **Art Institute of Chicago:** `GET https://api.artic.edu/api/v1/artworks/search`. With a plain `q` plus `query[term][is_public_domain]=true`, the text match is optional: a nonsense word returned all 62,317 works at a score near 5, while real matches scored above 50. Require the text match (an Elasticsearch `bool` with `must`), or drop low scores. Try it live if the sandbox has network. Images: `https://www.artic.edu/iiif/2/{image_id}/full/843,/0/default.jpg`. Object page: `https://www.artic.edu/artworks/{id}`.
- Claude calls go through `post_messages` (`src/summarizers/claude_writer.py`) with `load_api_key`, `_cap_reached` and `_record_usage`, as `src/stories/writer.py` does. Check the monthly cap before each call.
- The page is published by `scripts/deploy-dashboard.sh`, which copies only `dashboard.html` to the `gh-pages` branch. **That branch keeps every image in its history forever**, so images must be small.
- Section ids in `config/sections.toml` are part of the extraction prompt and schema. **Do not add, remove, rename or reorder them.**

## What to build

1. **Theme call** (`src/art/theme.py`): as in the criteria. Input: today's written section and story texts, marked as data. Structured JSON, parsed strictly; one bad reply means no theme. `search_terms` are things a museum catalogue would contain (objects, scenes, gestures, weather), not abstract words.
   - Check the theme in code too: at most 8 words, no digits, and no name of a person from today's extractions. A theme that fails is treated as no theme.
2. **Candidates** (`src/fetchers/art.py`): search both museums for each term, keep only public-domain works with an image, at most 8 in total from at least 2 terms when possible, with no artist twice. Cap the requests (30 a run) and the time (60 s in total). Skip works shown in the last 60 days (the `artworks` table; store museum and object id, upgrading an existing database in place). The same date and the same replies give the same candidates.
3. **Pick and note call:** Claude gets the theme and the candidates' metadata (id, title, artist, date, medium, tags) and returns `{id, note}`. The id must be one of the candidates. The note is 2 or 3 sentences, at most 70 words, and may state only facts in the metadata; every number and name in it must appear in the metadata or the theme (use the existing grounding helpers). A failed note is dropped, and the first candidate is shown with the theme and no note. At most 2 Claude calls a day, no retries.
4. **Without Claude** (local writer, no key, cap reached, no valid theme): one date-seeded public-domain work from the existing general and ceramics searches, with no theme and no note.
5. **Image** (`src/art/image.py`): https only, from the two museums' image hosts only, also after redirects. Download at most 15 MB; refuse anything Pillow does not identify as JPEG, PNG or WebP, and anything over 50 megapixels. Re-encode as JPEG without metadata: `ART_MAX_EDGE` (1200 px) and `ART_MAX_KB` (200), lowering quality, then size, until it fits. Add Pillow to the dependency files CI and the Dockerfile use. On failure try the next candidate, at most 3.
   - Write `data/output/art-<first 12 of sha256>.jpg` and remove older `art-*.jpg` there.
   - `scripts/deploy-dashboard.sh`: copy the `art-*.jpg` the page references, and remove other `art-*.jpg` from the deploy tree. No image is fine. Test the script against a local bare repo.
6. **Render:** one art block replaces "Daily Art" (page and terminal), with alt text, width and height set, lazy loading, the credit linking to the object page (https only), and everything escaped. Never a museum URL in `src`.
7. **Art news retired:** give section `art` an `into = "reading"` option: after extraction its articles join the Reading pool instead of forming a section. Feeds with an art category move from the `reader` lane to `reading`; their `signals` lane is unchanged. Art must not appear as a section, a story or a headline group. The extraction prompt and schema must stay byte-identical (test it).
8. **Never fatal, never silent:** any exception logs, and the page is built without art. `last_run.json` gets `art: {status, museum, calls, reason}`, with status `themed`, `plain` or `none`. Three runs in a row with `none` log one ERROR that says so.
9. README configuration section: the new settings (`ART_ENABLED` default true, `ART_MAX_EDGE`, `ART_MAX_KB`). Do not open or edit any `.env*` file.

## Tests (`tests/test_art.py`, extend the existing file)

Stub museums, stub Claude, real Pillow, real `render_dashboard`. Cover every criterion and rule above, including: the 410 reply; a Met object with `isPublicDomain: false` from a public-domain search; low-score AIC results; a 60-day repeat; a theme naming a person in the news; a note with an invented date; an id not in the list; the cap reached before each call; an image host outside the list, also by redirect; a huge image; a non-image body; a re-run on the same day makes no new calls and keeps the same work; old databases; three `none` runs. Fictional news content only (public repo).

## Rules

- Run `ruff check . && ruff format --check .`, `shellcheck` on changed shell files and `pytest tests/ -q` before EVERY commit. The signals golden test must pass unchanged. hub runs Python 3.14 and the sandbox 3.11.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set art-of-the-day `Status:` to `Complete`, tick its criteria and correct its text and Files table to what you built.
- Commit message: `feat: one themed public-domain artwork a day, hosted with the page (art-of-the-day)`
