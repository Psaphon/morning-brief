# AI Development Prompt — stack-feeds

**Branch:** `feature/stack-feeds` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: stack-feeds). Where this file differs, this file wins.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM on 2026-12-08)

- **Feed lanes replaced the planned `Signals` column:** `lanes = ["reader"]` in `config/feed_lanes.toml` already shows a feed and keeps it out of scoring and signals. Do not add a column.
- The closed section list is part of the extraction prompt and schema. **Do not add a section.**
- All URLs answer: `https://github.com/<owner>/<repo>/releases.atom` (10 entries each; claude-code alone releases almost daily, 300 KB of notes), `https://blog.cloudflare.com/rss/`, `https://ollama.com/blog/rss.xml` (64 entries, years old). Hacker News (100+ points) is already a feed.
- Release notes are not news: running the local model on them costs GPU time and gives poor text.

## What to build

1. **Blogs:** add Cloudflare Blog and Ollama Blog to `docs/FEEDS.md` under the software section, with `lanes = ["reader"]`. Check that old feed entries are not ingested as today's news; if they would be, fix it for feeds in general only if it is a small, safe change, otherwise say so.
2. **Releases** (`src/fetchers/releases.py`, no model calls): `config/stack-releases.toml` lists `[[repo]]` entries (`repo = "ollama/ollama"`, optional `name`, optional `major_minor_only`). Seed: ollama/ollama, anthropics/claude-code, tailscale/tailscale, binwiederhier/ntfy, astral-sh/ruff, comfyanonymous/ComfyUI. `STACK_RELEASES_FILE` can point to another file, `STACK_RELEASES_MAX` (8; 0 turns it off).
   - Fetched async with the other feeds: 15 s each, 2 MB cap, https to github.com only. One failing repo never affects the others.
   - New means: published since that repo's last shown release (kept in the database) and at most 3 days old. A first run shows only the last 24 h. Several new releases of one repo become one line with the newest version and "+2 more".
   - Skip prereleases by tag (`rc`, `beta`, `alpha`, `dev`, `pre`, `nightly`). Tolerate tags such as `v1.2.3`, `1.2.3` and `name-v1.2.3`; with `major_minor_only`, skip patch releases unless they are security releases.
   - **Security:** a release whose notes mention CVE-…, GHSA-…, "security fix", "security release", "vulnerability" or "vulnerabilities" is marked `security`, sorts first and is never skipped or cut by the cap.
   - One highlight per line: the first useful bullet or sentence of the notes (for a security release, the one with the match), as plain text of at most 20 words. Skip headings, "What's Changed", contributor lines, bare links and version bumps. No highlight is fine.
   - The state is saved only after the page is built, so a failed run does not lose releases. A same-day re-run shows the same list.
3. **Render:** a compact "For the stack" block on the page and terminal, after Dates ahead: name, version (linked), security mark, highlight, age. Hidden when empty. Everything is escaped; http(s) links only.
4. **Nothing else sees releases:** they are never stored as articles, so signals, stories, Reading, Dates ahead and interest flags are untouched. The signals golden test passes unchanged. Add the DEVPLAN's liveness check using lanes: a reader-only article that matches a ticker alias leaves signals byte-identical, and the same article in the signals lane changes them.
5. `last_run.json` gets `releases: {repos, failed, shown, security}`. README: the settings. Do not open or edit any `.env*` file.

## Tests (`tests/test_stack_releases.py`)

Trimmed, realistic Atom fixtures in each repo's note style (write them yourself; no copied release notes). Cover every rule above, including: HTML and `<script>` in notes; a 3 MB feed; invalid XML; a redirect to another host; a repo renamed on GitHub (redirect within github.com); a security patch under `major_minor_only`; 10 releases with 2 security ones at a cap of 3; a failed page build keeps the state; first run; same-day re-run; an old database; no generate calls.

## Rules

- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. hub runs Python 3.14 and the sandbox 3.11.
- Do not change the extraction prompt or schema.
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set stack-feeds `Status:` to `Complete`, rewrite its criteria and Files table to what you built, and leave its [HUMAN] line unticked.
- Commit message: `feat: new releases and blogs for the stack, outside signals (stack-feeds)`
