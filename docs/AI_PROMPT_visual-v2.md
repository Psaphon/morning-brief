# AI Development Prompt — visual-v2

**Branch:** `feature/visual-v2` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: visual-v2) for the acceptance criteria. Where this file differs, this file wins.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM)

- The page is `templates/dashboard.html`: 1,086 lines with inline CSS and scripts, dark only. It is rendered by `render_dashboard` and published by `scripts/deploy-dashboard.sh`, which copies `index.html`, `functions/` and the referenced `art-*.jpg` to `gh-pages`. That branch keeps every file in its history.
- The written brief is built in the browser from JSON (`segment-data`, `articles-data`, `cited-data`); without JS the page shows plain text. Web text must be escaped: Jinja autoescape on the server, `textContent` in scripts, never `innerHTML`.
- Each section has follow-up actions (elaborate, research, sources) that call `/api/research` with the page's token. **They must keep working**, with the same requests.
- The raw diagnostics on the page are intentional. Keep the service health block, at the end.
- The operator reads it on a phone, first thing in the morning.

## What to build

1. **Server-rendered sections.** Render the cited sections, stories, sources and reading times in Jinja (partials in `templates/`), so the whole brief reads without JS. Scripts only enhance: follow-up actions, inline citations, remembered open/closed state, the viewer's local time. Old stored briefings still render.
2. **Order:** masthead → Economy at a glance strip → news sections in their stored order (stories first in each) → Dates ahead → For the stack → Reading → Art of the day → Sports (collapsed) → headlines → crypto list, service health and footer. Empty blocks vanish, also from the section bar.
3. **Masthead:** title, the edition date, and a one-line summary built in code: the first sentence of the lead section's first paragraph, at most 25 words, or nothing. Generated time as a `<time datetime>` in UTC, shown in the viewer's zone by script.
4. **Type and colour:** Source Serif 4 (SIL OFL), regular, semibold and italic, subset to Latin as WOFF2, at most 150 KB in total, with its licence file. If the sandbox cannot download it, use a system serif stack and say so clearly. System sans for headings and labels. Light and dark through `prefers-color-scheme`, every colour a CSS variable. A calm editorial page, not a dashboard: one column, generous spacing, thin rules, one accent colour, no card grid, no boxes inside boxes.
   - Fonts are files beside the page (`fonts/`), copied by the deploy script only when changed. CSS stays inline.
5. **Section bar:** sticky, horizontally scrollable, with 44 px targets and reading times ("Crypto · 2 min"). The current section is marked by script. Anchors land below the bar (`scroll-margin-top`). It never covers text and never makes the page scroll sideways.
6. **Sections** are `<details open>` with the heading in `<summary>`. State is remembered per section name in localStorage, inside try/catch.
7. **Citations:** superscripts are links to the source in that section's list (they work without JS). With JS, a tap shows title, outlet and domain inline under the paragraph; a second tap or Escape closes it. Keyboard and screen-reader friendly, with at least a 24 px tap area and no change to line height.
8. **Economy strip:** compact cards that scroll sideways on a phone, each with label, value, arrow plus word, change and sparkline. The read sits below. Never colour alone.
9. **Robust:** long words and URLs wrap; no sideways scroll at 320 px; text can be enlarged to 200%; `prefers-reduced-motion` respected; visible focus; a print style that opens every section. A `Content-Security-Policy` meta tag allows only what the page uses (hash the inline scripts; `connect-src 'self'` plus the Worker URL if one is configured).
10. `PAGE_MAX_KB` (1024): page, fonts and art together. Over it, log a warning.

## Tests (`tests/test_page_v2.py`)

Every criterion, on a full fixture edition and on an empty one: no external `src`, stylesheet, font or script; contrast of every text and background pair in both themes; weight; the order above; the full text of every section present in the HTML without scripts; each citation link has its target; unique ids; hostile text in every field; follow-up buttons send the same request as before; the CSP hashes match the scripts; the deploy script against a local bare repo, twice. Update existing tests that pin old markup only where the change is intended.

**Look at it.** If a headless browser can be installed in the sandbox outside the repo, take screenshots at 390 px and 1200 px in both themes, look at them, fix what looks wrong, and save the final four to `/workspace/data/preview/` (gitignored). Save the rendered full fixture page there as well, with its fonts. If no browser works, say so.

## Rules

- Run `ruff check . && ruff format --check .`, `shellcheck` on changed shell files and `pytest tests/ -q` before EVERY commit. hub runs Python 3.14 and the sandbox 3.11.
- Regular expressions on article text must run in linear time (CodeQL blocks the merge otherwise).
- Fictional content in fixtures (public repo). Do not open or edit any `.env*` file.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set visual-v2 `Status:` to `Complete`, tick its non-HUMAN criteria and correct its text and Files table to what you built.
- Commit message: `feat: editorial page design for phones, self-contained (visual-v2)`
