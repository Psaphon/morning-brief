# AI Development Prompt — section-merge

**Branch:** `fix/section-merge`
**Base:** `develop`

Read `CLAUDE.md` for project context and `docs/DEVPLAN.md` (Feature: section-merge) for the full acceptance criteria.
Do NOT push — the host workflow handles push and PR.

## Root cause (verified by the PM)

- `src/processors/lanes.py` `route_articles()`: when an article's extraction names no valid `section`, the article keeps the feed's raw `category`. `Sections.default_for(category)` already maps a category that *starts with* a section name (e.g. "US Politics (factual, non-opinion)") to that section id, but `route_articles` never calls it.
- `src/summarizers/writer.py` `_group_by_section()` groups by `article["category"]`, so the raw overlay category becomes its own page section beside "US Politics".
- `templates/dashboard.html` header: `{{ categories | length }} categories` counts article categories, not rendered sections.

## What to build

1. `route_articles`: if the extracted id is missing or unknown, fall back to `sections.default_for(article["category"])`. When either gives an id, set `category` to `sections.names[sid]`. A category that matches no section is unchanged (as today). `drop` still removes the article.
2. `_group_by_section` (writer.py): cross-section dedupe. An article id is placed in only one section. If articles are linked by `duplicate_of` (briefing-dedupe), keep only one article of the group, in the section of the group's first article in today's order. Log one INFO line per removed duplicate.
3. The dashboard header counts the sections actually rendered. Find where the brief's sections are passed to the template in `src/publishers/html.py` and use their count. Keep the article count. The wording becomes "N articles across M sections".
4. Tests in `tests/test_section_merge.py`:
   - feeds "US Politics" and "US Politics (factual, non-opinion)" with no extracted section → one "US Politics" section citing both;
   - an extracted section beats the category default;
   - an unmatched category is kept;
   - dedupe across sections (by id and by `duplicate_of`);
   - the header count equals the rendered sections.
   Use fictional names and outlets in fixtures, never real people.
5. DEVPLAN: set section-merge `Status:` to `Complete` and tick ONLY its own non-HUMAN criteria. Do not touch any other feature's checkboxes or text.

## Rules
- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. The signals golden test must pass unchanged.
- Do NOT push. Do NOT modify files outside scope (no config/feeds changes, no other features).
- Commit message: `fix: merge sections by reader section id and dedupe across sections (section-merge)`
