# Development Plan: Morning Brief

**Status:** Complete
**Created:** 2026-03-28
**Updated:** 2026-04-07

## Overview

Morning Brief is an automated daily news and intelligence dashboard. It fetches RSS feeds, financial/crypto data, and artwork, summarizes articles with a local LLM (Qwen via Ollama), renders an interactive HTML dashboard, and deploys to Cloudflare Pages. This plan covers the remaining work to reach a production-ready v1.0 with progressive-disclosure content presentation.

## Constraints

- Python 3.11+, async HTTP via httpx
- SQLite only (single-user, once-daily batch)
- Ollama for summarization (no paid API for bulk work)
- No secrets in code — all config via environment variables
- One broken feed must never crash the pipeline
- Docker deployment with cap_drop ALL, no-new-privileges
- Dashboard must be hostable for free (Cloudflare Pages static + Workers for API)

---

## Feature: docker-deployment

**Branch:** `feature/docker-deployment`
**Depends on:** none
**Status:** Complete
**Requires:** ai

### Goal

Finalize Dockerfile and docker-compose.yml so the full pipeline runs unattended in a container with persistent data.

### Acceptance Criteria

- [x] Multi-stage Dockerfile: build stage installs deps, runtime stage is slim
- [x] docker-compose.yml mounts `data/` volume for SQLite persistence and `.env` for config
- [x] `docker compose up` runs the full pipeline end-to-end
- [x] Container uses cap_drop ALL and no-new-privileges
- [x] Container can reach Ollama on the host network (for summarization)
- [x] Output dashboard.html is accessible from the host via volume mount
- [x] All tests pass inside the container
- [x] Lint clean

---

## Feature: systemd-scheduling

**Branch:** `feature/systemd-scheduling`
**Depends on:** docker-deployment
**Status:** Complete
**Requires:** both

### Goal

Create a systemd timer that triggers the pipeline at 4:15 AM ET daily.

### Acceptance Criteria

- [x] `morning-brief.service` systemd user unit runs the pipeline
- [x] `morning-brief.timer` triggers at 4:15 AM ET daily
- [x] Health check validates dashboard output
- [x] On failure: log with timestamp and exit code
- [x] [HUMAN] Enable timer: `systemctl --user enable --now morning-brief.timer`
- [x] Tests cover health check logic
- [x] Lint clean

---

## Feature: daily-briefing

**Branch:** `feature/daily-briefing-batch`
**Depends on:** none
**Status:** Complete
**Requires:** ai

### Goal

Combine article summaries into a ~500-1000 word daily briefing via Ollama.

### Acceptance Criteria

- [x] `generate_daily_briefing()` in `src/summarizers/local.py`
- [x] `daily_briefings` table in SQLite
- [x] Progressive-disclosure prompt: lead → themed sections → forward look
- [x] Appears in dashboard and terminal
- [x] Skips gracefully if Ollama unreachable
- [x] Only generates once per day
- [x] Tests pass, lint clean

---

---

## Feature: systemd-bugfix

**Branch:** `fix/systemd-units`
**Depends on:** none
**Status:** Merged
**Requires:** ai

### Goal

Fix two bugs in the systemd unit files that prevent them from working as user-level units.

### Acceptance Criteria

- [ ] `morning-brief.timer`: Fix `OnCalendar` timezone syntax — timezone goes at end, not beginning
- [ ] `morning-brief.service`: Remove `Requires=docker.service` (system-level unit, can't be referenced from user-level)
- [ ] `morning-brief.service`: Change `After=docker.service network-online.target` to `After=network-online.target`
- [ ] `morning-brief.service`: Change `WorkingDirectory=/opt/morning-brief` to `WorkingDirectory=%h/Projects/morning-brief`
- [ ] `morning-brief.service`: Add `Environment=DEPLOY_ENABLED=true`
- [ ] Verify with `systemd-analyze verify`
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `morning-brief.timer` | Modify | Fix OnCalendar syntax |
| `morning-brief.service` | Modify | Fix dependencies and paths |

---

## Feature: article-retention

**Branch:** `feature/article-retention`
**Depends on:** none
**Status:** Merged
**Requires:** ai

### Goal

Clear old articles from the database daily so the pipeline always works with fresh content. Prevents unbounded DB growth and keeps the dashboard focused on today's news.

### Acceptance Criteria

- [ ] At pipeline start, delete articles older than 2 days from the `articles` table
- [ ] Preserve the `daily_briefings` table (briefings are archived, not deleted)
- [ ] Deduplication still works — articles seen today that were also seen yesterday should not reappear as "new"
- [ ] Add a `last_seen_at` column to articles for smarter retention (update on re-fetch, delete when not seen for 2 days)
- [ ] Log how many articles were cleaned up
- [ ] Tests cover retention logic and dedup-across-days edge case
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/db.py` | Modify | Add retention cleanup method, `last_seen_at` column |
| `src/main.py` | Modify | Call cleanup at pipeline start |
| `tests/test_db.py` | Modify | Test retention and dedup edge cases |

### Key Decisions

- 2-day window (not 1) to handle articles that span midnight or late-publishing feeds
- `last_seen_at` tracks when an article was last fetched — prevents dedup gaps after cleanup
- Briefings table is never cleaned (used for archive/future trading bot)

---

## Feature: relevance-scoring

**Branch:** `feature/relevance-scoring`
**Depends on:** none
**Status:** Merged
**Requires:** ai

### Goal

Score and rank articles by relevance using cheap heuristics (no LLM). This determines which articles get summarized and which make it into the briefing. Runs in milliseconds, not minutes.

### Acceptance Criteria

- [ ] New `src/processors/scorer.py` module with `score_articles(articles) -> list[ScoredArticle]`
- [ ] Scoring factors (all configurable weights):
  - Source reputation weight (configurable per-source in FEEDS.md or config)
  - Recency (newer = higher)
  - Cross-source coverage (same story from multiple feeds = important)
  - Category priority weight (configurable — politics > art for "must-know")
  - Title keyword signals (e.g., "breaking", "exclusive", major entity names)
- [ ] Returns ranked list with numeric score and contributing factors
- [ ] Category-balanced output: top N articles per category, not just top N overall
- [ ] Scored articles stored in DB (score column on articles table)
- [ ] Tests cover each scoring factor independently
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/scorer.py` | Create | Scoring engine |
| `src/db.py` | Modify | Add score column to articles table |
| `src/main.py` | Modify | Wire scoring after dedup, before summarization |
| `tests/test_scorer.py` | Create | Test each scoring factor |

### Key Decisions

- No LLM involved — pure heuristics for speed
- Weights are configurable so the user can tune what "important" means
- Cross-source detection uses fuzzy title matching (same as existing dedup)
- Category balance ensures Florida politics always gets 1-2 slots even if score is low
- Source weights default: major outlets (BBC, NPR) = 1.0, niche blogs = 0.5, configurable

---

## Feature: docker-git-deploy

**Branch:** `fix/docker-git-deploy`
**Depends on:** none
**Status:** Merged
**Requires:** ai

### Goal

Fix the gh-pages deploy step by adding git to the Docker runtime image. Currently `scripts/deploy-dashboard.sh` fails with `git: command not found` because the slim Python image doesn't include git.

### Acceptance Criteria

- [ ] `Dockerfile` runtime stage installs `git` via `apt-get`
- [ ] Keep the image slim — only add git, not the full build toolchain
- [ ] `scripts/deploy-dashboard.sh` runs successfully inside the container
- [ ] Dashboard deploys to gh-pages branch
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `Dockerfile` | Modify | Add `git` to runtime stage apt-get |

### Key Decisions

- Only add `git` to runtime, not build stage — deploy runs at the end of the pipeline
- Consider adding `openssh-client` too if git push uses SSH (check deploy script)

---

## Feature: balanced-summarization

**Branch:** `feature/balanced-summarization`
**Depends on:** relevance-scoring
**Status:** Merged
**Requires:** ai

### Goal

Summarize only the top-ranked articles, balanced across categories. Replace the current "first 50 in DB order" approach with score-driven, category-aware selection.

### Acceptance Criteria

- [ ] `get_unsummarized_articles()` uses relevance score instead of insertion order
- [ ] Category round-robin: summarize top N per category (configurable, default 8 per category)
- [ ] Total summarization budget configurable (default ~50 articles)
- [ ] Dashboard only shows today's articles (not the entire DB history)
- [ ] Articles without summaries still appear in dashboard but below summarized ones
- [ ] Timing metrics still work (articles/minute, total duration)
- [ ] Tests cover category balancing and score-based selection
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/db.py` | Modify | Score-aware article selection |
| `src/summarizers/local.py` | Modify | Use scored selection |
| `src/publishers/html.py` | Modify | Filter to today's articles only |
| `tests/test_summarizer.py` | Modify | Test balanced selection |

### Key Decisions

- ~50 articles total (8 per category × 6 categories ≈ 48) fits within Ollama's throughput
- Summarized articles appear first in each category section
- Unsummarized articles appear as title-only links below

---

## Feature: structured-briefing

**Branch:** `feature/structured-briefing`
**Depends on:** balanced-summarization
**Status:** Merged
**Requires:** ai

### Goal

Evolve the daily briefing to output structured data — the ~1000 word narrative plus a mapping of which segments reference which source articles. This enables the interactive expand/collapse UI.

### Acceptance Criteria

- [ ] Briefing prompt instructs Ollama to output JSON: `{"segments": [{"topic": "...", "text": "...", "source_article_ids": [1,2,3]}]}`
- [ ] Each segment is a thematic paragraph with IDs linking back to the article summaries that informed it
- [ ] `daily_briefings` table stores both the rendered text and the JSON segment map
- [ ] `db.get_briefing()` returns both text and segment data
- [ ] Fallback: if Ollama returns malformed JSON, store plain text briefing (no segments)
- [ ] HTML publisher passes segment data to template as JSON for JavaScript
- [ ] Tests cover JSON parsing, fallback behavior, segment-to-article mapping
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/local.py` | Modify | Structured briefing prompt with JSON output |
| `src/db.py` | Modify | Store/retrieve segment map alongside briefing |
| `src/publishers/html.py` | Modify | Pass segment JSON to template |
| `tests/test_briefing.py` | Modify | Test structured output and fallback |

### Key Decisions

- JSON output from Ollama — Qwen 2.5 handles structured output reasonably well
- Graceful fallback: if JSON parsing fails, treat entire response as plain text (no expandable segments)
- Segment IDs reference article primary keys in the articles table
- Segment map stored as JSON text column in daily_briefings table

---

## Feature: interactive-dashboard

**Branch:** `feature/interactive-dashboard`
**Depends on:** structured-briefing
**Status:** Merged
**Requires:** ai

### Goal

Transform the static HTML dashboard into a progressive-disclosure reading experience. The main ~1000 word briefing is always visible. Clicking a segment expands it to show source article summaries and action buttons.

### Acceptance Criteria

- [ ] Main briefing renders as readable paragraphs (no change to initial view)
- [ ] Each briefing segment is clickable — expands to show:
  - The individual article summaries that informed this segment
  - Article titles linked to original source URLs
  - Source attribution for each article
- [ ] Expanded view includes action buttons (placeholder — wired in research-worker feature):
  - "Elaborate" (Claude explains significance)
  - "Research" (Claude investigates a question)
  - "Sources & Further Reading" (extract citations from articles)
- [ ] Buttons are visible but disabled with "Coming soon" tooltip until research-worker is built
- [ ] Collapse/expand is smooth with CSS transitions
- [ ] Works on mobile (touch-friendly expand targets)
- [ ] Pure vanilla JavaScript — no framework dependencies
- [ ] Page still loads and reads fine with JavaScript disabled (progressive enhancement)
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `templates/dashboard.html` | Modify | Add expand/collapse UI, action buttons, JS |
| `src/publishers/html.py` | Modify | Embed segment JSON and article data in page |
| `tests/test_publishers.py` | Modify | Test that segment data is embedded correctly |

### Key Decisions

- Vanilla JS over React/Vue — keeps it a static page, no build step, Cloudflare Pages serves as-is
- Segment data embedded as `<script type="application/json">` in the page
- CSS transitions for expand/collapse (not JS animation)
- Action buttons render but are disabled until research-worker feature is complete

---

## Feature: research-worker

**Branch:** `feature/research-worker`
**Depends on:** interactive-dashboard
**Status:** Merged
**Requires:** both

### Goal

Cloudflare Worker that proxies Claude API calls for on-demand research. Powers the action buttons on the interactive dashboard.

### Acceptance Criteria

- [x] Cloudflare Worker at `/api/research` accepts POST with `{action, article_ids, question?}`
- [x] Three actions:
  - `elaborate`: Claude explains significance/importance of the topic
  - `research`: Claude investigates a user-provided question about the topic
  - `sources`: Claude/Ollama extracts citations, sources, and further reading from articles
- [x] Worker proxies to Claude API with `ANTHROPIC_API_KEY` stored as Cloudflare secret
- [x] Response streams back to the dashboard and renders inline below the segment
- [x] Rate limiting: max 10 requests per hour per user (prevent abuse)
- [x] Error handling: graceful failure message if API is down or rate limited
- [x] [HUMAN] Deploy Worker to Cloudflare (`wrangler deploy`)
- [x] [HUMAN] Set `ANTHROPIC_API_KEY` as Cloudflare Worker secret
- [x] Tests cover request validation and response formatting
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `worker/` | Create | Cloudflare Worker directory |
| `worker/src/index.js` | Create | Worker request handler |
| `worker/wrangler.toml` | Create | Worker configuration |
| `templates/dashboard.html` | Modify | Wire action buttons to Worker API |
| `tests/test_worker.py` | Create | Test request validation |

### Key Decisions

- Cloudflare Workers free tier: 100K requests/day — more than enough
- Claude API for elaborate/research, could use Ollama for sources extraction
- API key stored as Cloudflare secret, never exposed to client
- Streaming response for better UX on longer research queries
- Dashboard JS calls Worker via fetch(), renders response inline

---

## Feature: worker-hardening

**Branch:** `feature/worker-hardening`
**Depends on:** research-worker
**Status:** Merged
**Requires:** both

### Goal

Close the three credit-drain attack vectors in the research Worker (open CORS, client-supplied article text, per-isolate rate-limit Map) and replace the hardcoded model constant with env configuration. Ships before `wrangler secret put ANTHROPIC_API_KEY` so the Worker is hardened before any spend can occur. Single atomic PR — partial hardening creates a false sense of security.

### Acceptance Criteria

**CORS lockdown**
- [ ] `corsHeaders()` reads allowed origin from `env.DASHBOARD_ORIGIN` (set via wrangler vars, default rejects all)
- [ ] Returns `Access-Control-Allow-Origin: <env.DASHBOARD_ORIGIN>` when request `Origin` header matches; otherwise omits the header (browsers will block)
- [ ] Preflight (OPTIONS) returns 204 only for matching origin

**Request authentication via HMAC**
- [ ] Pipeline computes `HMAC-SHA256(env.DASHBOARD_HMAC_KEY, brief_id)` at brief-generation time, embeds as `<meta name="dashboard-token">` in the rendered HTML
- [ ] Dashboard JS reads the token from the meta tag and sends it as `X-Dashboard-Token` on every Worker request
- [ ] Worker rejects (401) when `X-Dashboard-Token` is absent or fails HMAC verification
- [ ] Token includes a brief-generation timestamp; Worker rejects tokens older than 48h (covers a weekend-old brief but caps replay window)

**Per-article content signing (closes the proxy hole)**
- [ ] Pipeline computes `HMAC-SHA256(env.DASHBOARD_HMAC_KEY, JSON.stringify({id, title, source, summary}))` per article when generating the brief; emits as `article.sig`
- [ ] Worker, in `resolveArticles`, recomputes the HMAC over each provided article and rejects (400) on any mismatch
- [ ] An attacker who modifies `title`/`source`/`summary` in the request body to anything not generated by the pipeline causes the request to fail
- [ ] `validateBody` adds per-article size caps: `title <= 256`, `source <= 256`, `summary <= 4096` chars

**Rate-limit migration to Workers KV**
- [ ] In-memory `rateLimitStore = new Map()` removed
- [ ] `wrangler.toml` declares `[[kv_namespaces]]` binding named `RATE_LIMIT`
- [ ] `checkRateLimit(ip, env)` does `await env.RATE_LIMIT.get(ip, 'json')` / `.put(ip, json, {expirationTtl: 3600})`
- [ ] Eventual consistency documented in code comment (~60s global propagation, acceptable for hourly limit)

**Env-configurable model**
- [ ] Hardcoded `const ANTHROPIC_MODEL = 'claude-sonnet-4-6'` removed
- [ ] Read from `env.ANTHROPIC_MODEL` with fallback to `'claude-sonnet-4-6'`
- [ ] `wrangler.toml` declares `ANTHROPIC_MODEL` under `[vars]` for non-secret default

**Request size cap**
- [ ] Worker reads `Content-Length` header; rejects (413) if > 64 KB before parsing JSON

**Tests**
- [ ] `tests/test_worker.py` adds: off-origin request rejected (403/no CORS header); missing/expired/forged HMAC token rejected (401); article with tampered `summary` rejected (400); oversized payload rejected (413); KV rate-limit increment/window-reset behavior (mock KV); env-configurable model used when set
- [ ] All existing 32 tests still pass
- [ ] Lint clean

**[HUMAN] Cloudflare setup**
- [x] [HUMAN] Create Workers KV namespace `RATE_LIMIT` via `wrangler kv:namespace create RATE_LIMIT`, paste the binding ID into `wrangler.toml`
- [x] [HUMAN] Set `wrangler secret put DASHBOARD_HMAC_KEY` (generate with `openssl rand -hex 32`); copy the same value into pipeline env as `DASHBOARD_HMAC_KEY`
- [x] [HUMAN] Set `wrangler vars` for `DASHBOARD_ORIGIN` to the Pages production URL
- [x] [HUMAN] Set `wrangler secret put ANTHROPIC_API_KEY`
- [x] [HUMAN] `wrangler deploy`
- [x] [HUMAN] Smoke-test from the live dashboard; check `wrangler tail` for any 401/400 noise

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `worker/src/index.js` | Modify | All worker-side hardening |
| `worker/src/auth.js` | Create | HMAC token + per-article signature verification helpers (~40 LOC) |
| `worker/wrangler.toml` | Modify | KV namespace binding, `[vars]` for DASHBOARD_ORIGIN + ANTHROPIC_MODEL |
| `src/pipeline.py` | Modify | Compute per-brief token + per-article signatures during brief generation; inject into rendered HTML |
| `templates/dashboard.html` | Modify | Read token from meta tag; attach `X-Dashboard-Token` header on Worker fetch; drop `articles_by_id` upload pattern (articles carry their own signatures inline) |
| `tests/test_worker.py` | Modify | Add HMAC, off-origin, tampered-article, oversized-payload, KV rate-limit test cases |
| `tests/test_pipeline.py` | Modify | Verify pipeline emits valid tokens + signatures |
| `env.example` | Modify | Add `DASHBOARD_HMAC_KEY` |

### Key Decisions

- **Signed-content over server-sourced articles.** The brief is publicly served on Cloudflare Pages — the threat model isn't content confidentiality, it's preventing the Worker from being a generic Claude proxy. Per-article HMAC signatures close the proxy hole without introducing R2/D1/KV-for-articles. Same security outcome at a fraction of the implementation cost.
- **HMAC token validity: 48h.** A brief is generated nightly and consumed the next morning. 48h covers Friday-brief-read-Sunday-night without exposing a wide replay window. Tokens regenerate every cycle, so a leaked token is naturally rotated.
- **KV over Durable Object.** Single-user dashboard, $5–10/wk budget. KV's eventual consistency (~60s) lets a coordinated multi-region attacker exceed the per-hour limit by ~10× during the window — but Anthropic's account-level spend cap is the real ceiling. DO would be over-engineering.
- **Single PR, not split.** Partial hardening (CORS-only, HMAC-only) creates a deceptive checkmark while the proxy hole stays open. Ship all three protections atomically so the security state is binary: pre-hardening (vulnerable) → post-hardening (protected).
- **No request signature on Worker → Anthropic.** That call uses `x-api-key` directly. The hardening is for the dashboard → Worker boundary; the Worker → Anthropic call is already protected by the API key.

### Notes

- The existing user-facing error string `'Claude API authentication failed. Check ANTHROPIC_API_KEY.'` (line 180 of `worker/src/index.js`) is what triggered the 2026-05-14 stranded-worker bug under the old `_detect_auth_failure` substring scan. With the new `_classify_run` cascade, this string is no longer load-bearing for workflow safety, but consider whether the user-facing copy needs softening (it's currently developer-grade error text being shown to an end user).
- `wrangler kv:namespace create` produces a binding ID; the [HUMAN] step paste-into-wrangler.toml is the one place the autonomous workflow can't proceed without a human. Build a `wrangler.toml.template` if the user wants to make this cleaner in the future.
- After deploy, check `wrangler tail` for ~5 minutes during a real dashboard session — first-time HMAC mismatch bugs (clock skew, base64 padding, etc.) show up immediately and are cheap to fix before going live for real.
- This feature does NOT change the AI prompts in `buildPrompt` — `elaborate`/`research`/`sources` semantics are preserved. The hardening is purely at the request boundary.

---

## Feature: briefing-archive

**Branch:** `feature/briefing-archive`
**Depends on:** structured-briefing
**Status:** Merged
**Requires:** ai

### Goal

Persist daily briefings in SQLite for historical reference and future use (e.g., trading bot, trend analysis). The daily_briefings table already exists — this feature ensures it's preserved across article cleanups and queryable.

### Acceptance Criteria

- [ ] `daily_briefings` table is never cleaned by article-retention
- [ ] Add `briefing_metadata` column: JSON with article count, categories covered, top sources
- [ ] Add `db.get_briefing_history(days=30)` method for querying past briefings
- [ ] Terminal command to view past briefings: `python -m src.cli history --days 7`
- [ ] Tests cover archive persistence across retention cycles
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/db.py` | Modify | Add metadata column, history query method |
| `src/cli.py` | Modify | Add `history` subcommand |
| `tests/test_db.py` | Modify | Test archive persistence |

### Key Decisions

- Simple SQLite storage for now — structured analytics (sentiment, entities) is future work
- Metadata captures enough context to understand the briefing without re-fetching articles
- No expiration on briefings — storage is trivial (few KB per day)

---

## Feature: claude-synthesis

**Branch:** `feature/claude-synthesis`
**Depends on:** structured-briefing
**Status:** Merged
**Requires:** ai

### Goal

Optional upgrade: when `ANTHROPIC_API_KEY` is set, use Claude instead of Ollama for the daily briefing. Higher reasoning quality for connecting themes across categories.

### Acceptance Criteria

- [ ] `src/summarizers/cloud.py` calls Claude API with all summaries as context
- [ ] Outputs same structured JSON format as Ollama briefing (segments with source article IDs)
- [ ] Gated behind `ANTHROPIC_API_KEY` env var — falls back to Ollama if not set
- [ ] Rate-limited: one API call per pipeline run
- [ ] Tests cover prompt construction and graceful skip
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/cloud.py` | Modify | Implement Claude synthesis call |
| `src/config.py` | Modify | Add ANTHROPIC_API_KEY config |
| `src/main.py` | Modify | Try Claude first, fall back to Ollama |
| `tests/test_cloud.py` | Create | Test prompt construction and skip logic |

### Key Decisions

- Use Claude API directly (httpx), not anthropic SDK — keeps deps lighter
- Same structured output format as Ollama briefing for UI compatibility
- Max ~4000 tokens input to keep costs low

---

## Feature: signal-emit

**Branch:** `feature/signal-emit`
**Depends on:** relevance-scoring, atrade `fixed-universe`
**Status:** Merged (#44)
**Requires:** both
**Contract:** `docs/SIGNAL-SCHEMA.md` — APPROVED 2026-09-01. Build to it exactly; do not redesign it.

### Goal

Emit a point-in-time, per-ticker signal artifact for the **atrade** project to consume. This is the *producer* side of a versioned contract shared with atrade (`/home/comp/Projects/atrade`). morning-brief already scores *articles* for relevance; this feature maps that news flow onto a fixed ticker universe, aggregates a per-ticker score, stamps each with the timestamp it was actually knowable, records provenance, and writes a stable, versioned artifact atrade reads.

This is a **shared contract** — the schema is defined once and versioned. It must match atrade's consumer (`docs/SIGNAL-SCHEMA.md` in atrade, feature `signal-schema-and-ingest`). Coordinate both sides before either merges.

**The contract is settled — read `docs/SIGNAL-SCHEMA.md` before writing any code here.** It was
signed off 2026-09-01 and is authoritative: artifact path and shape (§2), field rules (§3),
mean aggregation (§4), the `knowable_at` derivation including the nullable-`published_at`
fallback (§5), and provenance (§7). Do not re-derive any of it from these acceptance criteria.

**Prerequisite — satisfied 2026-09-01.** atrade's `fixed-universe` merged
(`Psaphon/atrade#11`), so `/home/comp/Projects/atrade/config/universe.toml` now exists and is
the authority for which symbols exist. **Read it; do not invent tickers.** It holds 27 symbols
(12 ETFs, 15 mega-cap stocks) in this shape:

```toml
schema_version = "1.0.0"

[[tickers]]
symbol = "SPY"
asset_class = "etf"
name = "SPDR S&P 500 ETF Trust"
```

`config/ticker_map.toml` must cover **exactly** those 27 symbols — no extras, none missing. A
symbol here that is absent from the universe produces signals atrade will reject outright
(contract §6); a universe symbol missing here silently produces no signals for that ticker,
with no error. Add a test asserting the two sets are equal, so the drift §10.4 accepts as a
`[HUMAN]` risk at least fails loudly on this side.

**Build order (contract §11):** atrade `fixed-universe` → morning-brief `signal-emit`
(producer) → atrade `signal-schema-and-ingest` (consumer).

### Acceptance Criteria

- [x] Maps scored articles to tickers via a committed ticker→keyword/entity map covering atrade's fixed universe (config-driven; unmatched articles contribute to no ticker)
- [x] Aggregates matched articles into a per-ticker numeric score (bounded, rank-able — never free text)
- [x] Each emitted signal record carries: `schema_version`, `ticker`, `score`, `knowable_at` (the article's publish/ingest time — the point-in-time control), and `provenance` (contributing article IDs + sources)
- [x] `knowable_at` is derived from real article timestamps, never "now at emit time" — no look-ahead leakage into the artifact
- [x] Writes a versioned artifact to a stable path morning-brief and atrade agree on (e.g. `data/signals/signals-<date>.json`, schema_version pinned); atomic write (temp + rename)
- [x] Emitting is optional/gated and never crashes the main pipeline if it fails (one broken stage must not break the brief)
- [x] [HUMAN] Coordinate the schema + output path with atrade's `signal-schema-and-ingest` before merge; version it; this feature must land before atrade's strategy layer depends on it
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/publishers/signals.py` | Create | Map articles→tickers, aggregate, write versioned artifact |
| `config/ticker_map.toml` | Create | Ticker → keyword/entity map over atrade's fixed universe |
| `src/main.py` | Modify | Call the signal emitter after scoring (gated, non-fatal) |
| `src/config.py` | Modify | Config for emit toggle + output path |
| `tests/test_signals.py` | Create | Aggregation, knowable_at correctness, no-look-ahead, atomic write |

### Key Decisions

- **Score is bounded and auditable**, never free text — mitigates prompt-injection from poisoned news sources (atrade treats it as non-dispositive anyway).
- **`knowable_at` comes from the article, not emit time** — the single most important correctness property; it is the look-ahead-bias control the whole atrade backtest rests on.
- **Versioned artifact, atomic write** — atrade may read while morning-brief writes; never expose a partial file.
- Ticker universe is owned by atrade (`config/universe.toml`); morning-brief's ticker_map references the same symbols. Keep them in sync.

### Cross-Repo Note

This is the morning-brief half of a two-repo contract flagged by the PM:
`signal-emit` (this, producer) ↔ atrade `signal-schema-and-ingest` (consumer).
Build/coordinate this **before** atrade's `strategy-and-risk-gate` (which depends
on `signal-schema-and-ingest`) so the strategy layer has a real, agreed signal feed.

---

## Nice-to-Have

### Cloudflare Access

**Requires:** human
**When:** Once personal/local content is added (Manatee County, portfolio data)

Add Cloudflare Access email-based authentication (free, 1 user) to restrict dashboard access. Not needed while content is public news only — URL is obscure and robots.txt blocks indexing.

---

## Feature: failure-alerting

**Branch:** `fix/failure-alerting`
**Depends on:** signal-emit; hub live with `ntfy-stack-startup` and `data-backup-runtime` deployed (hub #64, #66)
**Status:** Merged (#52)
**Requires:** both

### Goal

A failed morning-brief run must reach the operator's phone. Today it reaches nobody. Found 2026-09-14 while fixing the timer timezone (#47), re-scoped 2026-10-01 against the live hub install (#51):

- The unit that actually runs is the repo-root `morning-brief.service`, linked into hubop's user manager by `scripts/install-user-units.sh` from the pipeline clone `~/.local/share/morning-brief-pipeline`. It has no `OnFailure=` at all. (`deploy/` is the old root `/opt` install, unused on hub; out of scope.)
- `morning-brief-failure@.service` does not exist anywhere in the repo.
- hubop **cannot read its own journal** on hub (`journalctl --user` → "insufficient permissions"), and the run's output does not reach `/var/log/syslog`. A failed run today leaves the operator nothing to read. The run's output must also land in a file hubop can read.
- hubop's user manager PATH has no `/usr/local/sbin`, so a bare `hub-alert` in a user unit is "command not found". Call it by absolute path.
- A late or failed run matters downstream: atrade's cycle at 06:30 Eastern falls back to baseline-only when that day's signal artifact is missing, silently.

The alert path is hub's ntfy stack (`/usr/local/sbin/hub-alert`, which reads `/etc/hub/ntfy.env`; hub #64/#66/#156).

### Acceptance Criteria

- [x] `OnFailure=morning-brief-failure@%n.service` is in `[Unit]` of the repo-root `morning-brief.service`
- [x] The run's stdout+stderr go to `%S/morning-brief-last-run.log` (`append:`, emptied by the first `ExecStartPre`), so the last run is always readable by hubop without journal access. Not in a `StateDirectory=` subdirectory: systemd opens stdio before creating it (209/STDOUT on hub, 2026-10-01, fixed in a follow-up PR)
- [x] A `morning-brief-failure@.service` template exists at the repo root and `scripts/install-user-units.sh` links it next to the main unit
- [x] The failure unit runs `scripts/notify-failure.sh %i`, which calls hub's publisher by absolute path (`${HUB_ALERT:-/usr/local/sbin/hub-alert} "<title>" "<body>" high`) with a title naming the failed unit, and a body holding the last ~15 lines of `last-run.log` plus the command to read the whole file; it never hardcodes an ntfy host
- [x] If the publisher is missing or not executable, or `hub-alert` exits non-zero, `notify-failure.sh` writes an error to stderr and exits non-zero rather than succeeding silently
- [x] A test runs `systemd-analyze --user verify` on every `*.service`/`*.timer` at the repo root (template units via an instance name) and fails on any `Unknown key` / `Unknown section` line; it skips only when `systemd-analyze` is absent AND `CI` is unset, so CI can never skip it
- [x] A test runs `notify-failure.sh` with `HUB_ALERT` pointing at a recording stub and asserts the title, priority and body it receives; it fails if the stub was never called (a non-executable stub must not fall through to the real publisher)
- [x] Mutation-checked: moving `OnFailure=` into `[Service]`, deleting the failure unit, or dropping it from `install-user-units.sh` turns the suite red
- [x] [HUMAN] On the live hub, force a failing run and confirm the push reaches the phone with the log tail in it (2026-10-01: alert received; the real 08:15 failure also alerted, which surfaced the 209/STDOUT bug fixed in #54)
- [x] All tests pass
- [x] Lint clean

---

## Feature: signals-golden-test

**Branch:** `feature/signals-golden-test`
**Depends on:** none
**Status:** Merged (#67)
**Requires:** ai

### Goal

Pin today's signals output with an end-to-end test. Every later feature then has to prove it leaves atrade's input unchanged.

### Acceptance Criteria

- [ ] `tests/fixtures/brief_fixture/articles.json` holds at least 12 synthetic articles across at least 3 categories with fixed published times (UTC). At least 4 of them match ticker aliases from the real alias map. Two of them are a same-story pair (the same sale, the same distinctive figure in both titles), for `briefing-dedupe` to use later.
- [ ] `tests/test_signals_golden.py` runs the real CLI run command end-to-end against the fixture, using a temp data dir and DB. Ollama is replaced by the stub in `tests/stub_ollama.py`, which serves canned responses over HTTP and records every request. The test asserts that `data/signals-<date>.json` equals `signals.golden.json`, ignoring only `emitted_at`.
- [ ] A second test changes one fixture article's text so it no longer matches its ticker alias, and asserts the output now **differs** from the golden file. This proves the test is live.
- [ ] A separate test, `test_generate_call_count`, asserts the stub received exactly `articles + 1` generate calls (current behaviour). Later features update only this test.
- [ ] `python scripts/regen_golden.py` regenerates the golden file and exits 0. A failing run exits non-zero.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `tests/fixtures/brief_fixture/articles.json` | Create | Synthetic articles |
| `tests/fixtures/brief_fixture/signals.golden.json` | Create | Pinned signals output |
| `tests/stub_ollama.py` | Create | HTTP-level Ollama stub that records requests |
| `tests/test_signals_golden.py` | Create | Golden, liveness and call-count tests |
| `scripts/regen_golden.py` | Create | Regenerates the golden file explicitly |

### Key Decisions

- Stub at the HTTP layer so the real summarizer code runs: mocking functions would skip the boundary.
- The golden file is regenerated only by the script, and only in PRs that change the signal contract.

## Feature: article-extraction

**Branch:** `feature/article-extraction`
**Depends on:** signals-golden-test
**Status:** Merged (#77)
**Requires:** both

### Goal

Change the per-article step from free prose to validated JSON facts. Use the article's own title as the headline, and flag roundup articles.

### Acceptance Criteria

- [x] `summarize_single` calls Ollama with a structured-output JSON schema (`format`). Each request the stub records includes the schema, `num_ctx`, temperature and seed from config, and the article's published date.
- [x] Schema fields:
  - `what_happened`: at most 2 sentences and `EXTRACT_MAX_WORDS` words (default 50).
  - `entities`: names copied exactly from the article.
  - `numbers`: figures copied exactly.
  - `event_date`: `YYYY-MM-DD` or null, resolved against the published date.
  - `status`: `happened`, `scheduled` or `ongoing`.
  - `is_roundup`: bool.
- [x] With the stub returning valid JSON, the fixture run stores one row per article in a new `extractions` table (`article_id` PK, `json`, `model`, `created_at`). The existing `summary` column holds `what_happened`, so the page keeps working.
- [x] With the stub returning malformed JSON twice for one article, that article is marked `extraction_failed` and left out of the briefing. The run exits 0 and logs the article id.
- [x] A `what_happened` over the word limit is cut at the last sentence boundary within the limit (unit test).
- [x] Articles with `is_roundup: true` are left out of the briefing input but still appear in the signals output.
- [x] The signals golden test passes unchanged.
- [x] [HUMAN] On hub, the PM runs extraction live over one day's articles, reports the JSON-valid rate (target 95% or higher), and pastes 5 sample extractions into the PR.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/local.py` | Modify | New extraction prompt and call |
| `src/summarizers/schema.py` | Create | JSON schema, parsing, word-limit trim |
| `src/config.py` | Modify | `OLLAMA_NUM_CTX`, `EXTRACT_TEMPERATURE`, `EXTRACT_SEED`, `EXTRACT_MAX_WORDS`, `EXTRACT_NUM_PREDICT`, `CHARS_PER_TOKEN` |
| `src/db.py` | Modify | `extractions` table and `extraction_failed` flag |
| `tests/stub_ollama.py` | Modify | Canned JSON responses |
| `tests/test_extraction.py` | Create | The criteria above |

### Key Decisions

- **The headline is the article's title, not generated text.** Titles are accurate and cost nothing.
- **No "significance" or "key actors" fields.** Those sections were the main source of filler, and their label text was leaking into the output.
- **Retry once, then exclude.** Never fall back to raw article text.
- Prompt rules: facts only (who did what, figures, when); copy names, tokens and companies exactly as written; no evaluation or impact language.

### Notes

The briefing step will only ever see these extractions, never the full text, which matches the current design. One article per extraction rules out mixing up facts across articles, the failure behind "Modigliani at Christie's".

## Feature: output-validator

**Branch:** `feature/output-validator`
**Depends on:** article-extraction
**Status:** Merged (#78)
**Requires:** ai

### Goal

Before anything is rendered, check every generated sentence in code and drop the ones that aren't grounded in their source or that contain filler.

### Acceptance Criteria

- [x] **Number check:** each digit group in a sentence (commas stripped) must appear in its source text. Unit cases: "$44.6 million" against a source containing "$44.6M" passes; "$45.6 million" fails.
- [x] **Name check:** each capitalized token that isn't sentence-initial, is at least 3 characters, and isn't in `config/name_allowlist.txt` must match the source case-insensitively on its first `max(4, len-2)` characters. Unit cases: "Democrats" against "Democratic" passes; "Christie's" against a source without it fails.
- [x] **Banned-phrase check:** case-insensitive match against `config/banned_phrases.txt`, plus the overlay at `$MORNING_BRIEF_BANNED_OVERLAY` if that file exists. Unit case: "This highlights the volatility" fails. With the overlay file missing, there is no error.
- [x] The source for `what_happened` is the article's title plus its text (the same 12,000-character cut). The source for a section lede is that section's bullets.
- [x] With `VALIDATOR_MODE=enforce`, the fixture run with one ungrounded sentence from the stub renders without it, and the run metadata reports `dropped: {number: 1}`. With `warn`, the sentence is kept and a warning is logged.
- [x] If every sentence of an extraction is dropped, the article is left out of the briefing.
- [x] Each run writes sentences checked and sentences dropped by reason to the run metadata.
- [x] The signals golden test passes unchanged.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/validators/__init__.py` | Create | Package |
| `src/validators/grounding.py` | Create | Number, name and banned-phrase checks |
| `config/banned_phrases.txt` | Create | Seed list (see Notes) |
| `config/name_allowlist.txt` | Create | Common capitalized words: months, weekdays, "The", acronyms |
| `src/config.py` | Modify | `VALIDATOR_MODE`, overlay path |
| `src/main.py` (`run_pipeline`) | Modify | Run the validator after extraction and after the briefing |
| `tests/test_validator.py` | Create | The criteria above |

### Key Decisions

- Drop the whole sentence rather than rewrite it. A 7B rewrite would introduce new errors.
- The validator is a backstop. It can't catch a name that appears in the source in a different role. The main defence is structural: one article per bullet.

### Notes

Seed `banned_phrases.txt` (one per line): `highlights`, `underscores`, `key actors`, `key players`, `landscape`, `it is worth noting`, `plays a crucial role`, `significant shifts`, `these developments`, `will be closely monitored`, `shape the future`, `pave the way`, `ever-evolving`, `navigating`, `the importance of`, `a testament to`, `sheds light`, `delve`, `in today's`, `robust`.

## Feature: briefing-dedupe

**Branch:** `feature/briefing-dedupe`
**Depends on:** signals-golden-test
**Status:** Merged (#68)
**Requires:** ai

### Goal

When several articles cover the same story, show one of them in the briefing and list the others as "also covered by".

### Acceptance Criteria

- [ ] Two articles in the same category, published within `DEDUPE_WINDOW_HOURS` (default 48) of each other, count as duplicates if their titles share a distinctive number token (one with a decimal point, or 3 or more digits, ignoring `$`, `%` and the M/B suffixes) **and** at least one capitalized non-allowlisted word. The fixture's same-story pair is detected; two unrelated same-category articles are not.
- [ ] The longer article is kept. The other gets `duplicate_of` set, and its URL shows as "also covered by" under the kept bullet.
- [ ] The freed slot is refilled from the category's next article, so each category still gets up to 8.
- [ ] The DB row count is the same before and after the run (dedupe never deletes rows).
- [ ] The signals golden test passes unchanged.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/dedupe.py` | Create | Duplicate detection |
| `src/processors/selection.py` *(confirm: where `select_balanced_articles` lives)* | Modify | Dedupe before selecting, then refill |
| `src/db.py` | Modify | `duplicate_of` column |
| `tests/test_dedupe.py` | Create | The criteria above |

### Key Decisions

- Match on titles only, before summarizing, so duplicates never use up an LLM call.
- Plain word overlap (Jaccard) missed the real case: two Christie's titles scored about 0.2. The shared-figure rule catches it.

## Feature: interest-filter

**Branch:** `feature/interest-filter`
**Depends on:** signals-golden-test
**Status:** Merged (#70)
**Requires:** both

### Goal

Rank briefing articles by the operator's interests, and stop high-volume feeds such as arXiv from filling sections with off-topic papers.

### Acceptance Criteria

- [x] The interests TOML is read from `$MORNING_BRIEF_INTERESTS` (default `~/.config/morning-brief/interests.toml`, uncommitted). It has a `[keywords]` table (`term = weight`, 1–5) and `[feeds."<source>"] min_interest = N`, where `<source>` is the article's stored `source` value. `config/interests.example.toml` is committed with generic placeholders.
- [x] An article's interest score is the sum of the weights of keywords found in its title plus first 2,000 characters (case-insensitive, matched on word boundaries).
- [x] Within a category, articles are ordered by interest score, then by current order. Articles from a feed with `min_interest` that score below it are not summarized. Fixture: a feed item with no matching keyword is excluded, and one with a match is included.
- [x] `$MORNING_BRIEF_INTERESTS` accepts several paths separated by `:`. Keywords are merged across files, and when the same keyword appears in more than one file, the highest weight wins. Fixture: two files sharing a keyword at weights 2 and 4 score it as 4.
- [x] A file may set a top-level `label = "<text>"`. Bullets whose article matches any keyword from that file show the label (several labels are de-duplicated). Fixture: a file labelled `On radar` tags only the matching bullets in the rendered page JSON.
- [x] Listed files that are missing are skipped with one INFO line each. With no files present at all, selection is identical to before (a test compares the outputs).
- [x] The signals golden test passes unchanged.
- [x] [HUMAN] The operator writes the interests file on hub.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/interest.py` | Create | Load the file and score articles |
| `config/interests.example.toml` | Create | Generic example |
| `src/summarizers/local.py` | Modify | Order and filter in `select_balanced_articles` |
| `src/config.py` | Modify | Interests path |
| `tests/test_interest.py` | Create | The criteria above |

### Key Decisions

- Keyword weights, not an LLM relevance call: free, predictable, and easy to tune.
- Confirmed by the PM: signals are built from `db.get_todays_articles()` (every stored article) and emitted before summarization selection in `src/main.py`, so this filter cannot change atrade's input. The golden test still guards it.

## Feature: category-briefing

**Branch:** `feature/category-briefing`
**Depends on:** article-extraction, output-validator
**Status:** Superseded by brief-reader-v2 (#79, #83, #84); reusable parts moved to `section-polish`
**Requires:** both

### Goal

Replace the single briefing call with one small call per category. The model only ranks the validated bullets and writes an optional lede. Every item shown carries its own source.

### Acceptance Criteria

- [ ] Each category call receives at most 8 lines of the form `[id] title — what_happened` and returns JSON: `{lede: string (≤ LEDE_MAX_WORDS, default 25, or ""), ranked_ids: [3–5 ids from the input]}`.
- [ ] The stub records exactly one generate call per non-empty category. `test_generate_call_count` is updated to `articles + categories`.
- [ ] With `num_ctx` set very small, the lowest-interest articles are dropped from that call, a warning is logged, and no recorded request exceeds the budget.
- [ ] Ids not in the input are ignored. If no valid ids come back, the section falls back to the top 3 by interest score with no lede.
- [ ] Section titles come from configured category display names, with no LLM involved. Sections are ordered by their highest interest score.
- [ ] The lede goes through the validator with the section's bullets as its source.
- [ ] A test walks the rendered page JSON. Every bullet has a source URL belonging to its own article, every source appears exactly once, and no text field exists without a source id (the lede is the only exception).
- [ ] `_build_briefing_prompt` is removed.
- [ ] The signals golden test passes unchanged.
- [x] [HUMAN] The PM runs one live day on hub, and the operator reviews the page on the phone.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/briefing.py` | Create | Per-category ranking and lede call, token guard |
| `src/summarizers/local.py` | Modify | Remove the old briefing prompt |
| `src/config.py` | Modify | `LEDE_ENABLED`, `LEDE_MAX_WORDS`, category display names |
| `templates/` | Modify | Section: title, lede, bullets (linked title, `what_happened`, source, also-covered) |
| `src/publishers/html.py` | Modify | New page JSON shape |
| `tests/test_briefing.py` | Create | The criteria above |

### Key Decisions

- **Bullets are the extractions themselves, not rewritten.** The model never paraphrases across articles, so it can't merge two stories into one.
- **Titles come from config.** Model-written titles were the source of the false "Upcoming Events and Trends" framing.
- **Per-category calls fix the silent truncation risk.** The worst case was about 12k tokens in a single call.

## Feature: section-polish

**Branch:** `feature/section-polish`
**Depends on:** cited-summary-page
**Status:** Merged (#149)
**Requires:** ai

### Goal

Carry the still-useful parts of the superseded `category-briefing` into the brief-reader-v2 sections: readable titles, interest ordering, a hard token budget, and duplicate coverage in the sources.

### Acceptance Criteria

- [x] Section titles: an optional `title` per section in `config/sections.toml` ("Crypto", "Tech and AI", "Art", "Science and Space"; the others have none), with no LLM involved. A section without one shows its name. `name` stays the key for routing, stories, `segment["topic"]`, stored briefings and the headline list; titles are applied only when rendering (page headings, including the heading above a section's stories, and terminal panels), so models still get the name and briefings stored before this feature render with titles too. An empty or non-string `title` is a config error.
- [x] Sections are ordered by the highest `interest_score` among their articles, counting articles used by stories (ties, and everything with no keywords, keep today's order; Reading stays in place). The order is applied once in `write_sections` (and to the categories of the whole-brief local prompt), so the saved segments carry it to the page and terminal, and a same-day reuse keeps the stored order.
- [x] Token budget: one helper (`src/summarizers/budget.py`) for every request that sends article text: Claude section, story, local section, whole-brief local and `bakeoff`. It estimates the whole request (system text, instructions and articles) with `CHARS_PER_TOKEN`. Budgets: `WRITER_MAX_INPUT_TOKENS` (default 12000) for Claude; `BRIEFING_NUM_CTX` minus the request's output allowance for local; the smaller of the two for `bakeoff`. Over budget, the lowest-interest articles leave that request (ties: last in today's order first), keeping at least one; a single article still too big has its details, then its summary, cut at a sentence end. One WARNING per request names it, its section and the count. Left-out articles stay in the headline list, validation uses only the articles sent, and an article left out of a story request returns to its section. With the defaults, the request bodies of a normal fixture day are byte-identical to develop's (golden recorded from develop). Stub tests with a tiny budget check the body each stub received for all five kinds.
- [x] Each cited source in the "Sources (N)" list shows its duplicates (`duplicate_of`, chains followed) as "also covered by" links named by outlet, skipping a duplicate with the source's own URL or one cited in the same list. Links are http(s) only and set with `textContent`. Old stored briefings render as before. The headline list's existing "Also covered by" links are now http(s) only too.
- [x] The signals golden test passes unchanged.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `config/sections.toml` | Modify | Optional `title` per section |
| `src/processors/lanes.py` | Modify | Parse and validate `title`; `section_titles()` for renderers |
| `src/processors/interest.py` | Modify | `order_by_interest` (Reading pinned) |
| `src/summarizers/budget.py` | Create | Shared token-budget helper |
| `src/summarizers/writer.py` | Modify | Section order; budget for Claude sections; interests passed down |
| `src/summarizers/claude_writer.py` | Modify | `request_text`, `fit_section` |
| `src/stories/writer.py` | Modify | Budget for story requests; left-out articles return to the section |
| `src/summarizers/local.py` | Modify | Budget for local section and whole-brief calls; whole-brief category order |
| `src/summarizers/bakeoff.py`, `src/cli.py` | Modify | Budget (smaller of the two) and interests for `bakeoff` |
| `src/config.py` | Modify | `WRITER_MAX_INPUT_TOKENS` |
| `src/main.py` | Modify | Pass interests to the writer and titles to the renderers |
| `src/publishers/html.py`, `src/publishers/terminal.py`, `templates/dashboard.html` | Modify | Titles in headings; also-covered links in sources |
| `README.md` | Modify | Document `title` and `WRITER_MAX_INPUT_TOKENS` |
| `tests/test_section_polish.py`, `tests/section_polish_day.py`, `tests/fixtures/section_polish_bodies.json` | Create | The criteria above; the fixture day and its develop golden |
| `tests/test_topic_routing.py` | Modify | Expect the Science and Space title in the heading |

### Key Decisions

- **Titles from config, not the model.** From `category-briefing`: model-written titles produced false framings.
- **Titles only at render time.** The name stays the one key, so nothing stored or sent to a model changes, and old briefings get titles for free.
- **Drop by interest, not by position.** The budget cuts what the operator cares about least.
- **No email renderer yet.** `publishers/email.py` is still a stub; titles apply to it through `section_titles()` once it renders.

## Feature: dates-ahead

**Branch:** `feature/dates-ahead`
**Depends on:** cited-summary-page (was category-briefing, superseded)
**Status:** Merged (#152, #153)
**Requires:** ai

### Goal

Build a "Dates ahead" list in code from confirmed event dates in the extractions, replacing the "look ahead" segment the local whole-brief prompt asked the model to write.

### Acceptance Criteria

- [x] An extraction qualifies when its `event_date` is after the run date (UTC) and at most `DATES_AHEAD_DAYS` (default 30; 0 turns the feature off) days later, its `status` is `scheduled` or `ongoing` (an `ongoing` treaty expiry is included), its `kind` is `news` (missing counts as news), it is not a roundup, and its article is in a reader section (reader lane, not the Reading lane; section not `drop` and not Reading, `into` followed).
- [x] The date must be confirmed in the article text (title and full text): "December 12", "Dec. 12", "12 December", "12/12" only with a year (US month/day order), or ISO. A year written with the date must match; a weekday alone does not count. Malformed dates are skipped with a warning.
- [x] Entry text: the first `what_happened` or `details` sentence naming the date, from the extraction saved after the validator (dropped sentences excluded), or the title if it names the date; otherwise there is no entry. At most 30 words, cut at a word with "…".
- [x] A `dates_ahead` table outside article retention (date, text, title, url, source, section, topic keys, other sources, first seen), created on connect so an existing database is upgraded in place. Rows whose date has passed are deleted. The same URL updates its row (a moved date moves it). The same event from two sources (same date, at least 2 shared `topic_keys`) is one entry, keeping the first and listing the other as a link. A same-day re-run changes nothing.
- [x] Page and terminal show a compact "Dates ahead" list after the written sections, by date then first seen, at most `DATES_AHEAD_MAX` (10) entries, nearest first. Each is `Dec 12 — text`, linked to its source (http(s) only), everything escaped; the section is not shown. Hidden when empty.
- [x] The local whole-brief prompt no longer asks for a last "look ahead" segment; `tests/fixtures/section_polish_bodies.json` was regenerated with `python -m tests.section_polish_day` and that line is the only difference.
- [x] Never fatal: any exception logs and the page is built without the list. `last_run.json` gets `dates_ahead: {new, shown}`.
- [x] This feature makes no generate calls (the stub's call count is the same with the feature on and off).
- [x] The signals golden test passes unchanged.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/dates_ahead.py` | Create | Select, confirm the date in the text, entry text, store, load |
| `src/db.py` | Modify | `dates_ahead` table |
| `src/config.py` | Modify | `DATES_AHEAD_DAYS`, `DATES_AHEAD_MAX` |
| `src/main.py` | Modify | Collect saved extractions with their article; build the list; `last_run.json` |
| `src/publishers/html.py`, `templates/dashboard.html` | Modify | Dates-ahead block |
| `src/publishers/terminal.py` | Modify | Dates-ahead panel |
| `src/summarizers/local.py` | Modify | Drop the "look ahead" requirement |
| `tests/fixtures/section_polish_bodies.json` | Regenerate | The prompt line above |
| `README.md` | Modify | The two settings |
| `tests/test_dates_ahead.py` | Create | The criteria above, including a real pipeline run with the Ollama stub |

### Key Decisions

- **The text decides, not `status`.** On live extractions `status` and `event_date` were unreliable, so a date counts only when the article names it.
- **US order for numeric dates.** "3/12/2026" is March 12; day-first numeric dates are not read, so they never confirm the wrong day.
- **Its own table.** Articles are deleted after 2 days; the list keeps its own copy, like the story tables.

## Feature: stack-feeds

**Branch:** `feature/stack-feeds`
**Depends on:** signals-golden-test
**Status:** Merged (#154)
**Requires:** both

### Goal

Fetch sources relevant to the tools this fleet runs, and show them in the brief, without touching atrade's input.

### Acceptance Criteria

- [x] Feed lanes replace the planned `Signals` column: the Cloudflare Blog (`https://blog.cloudflare.com/rss/`) and Ollama Blog (`https://ollama.com/blog/rss.xml`) are `docs/FEEDS.md` software feeds with `lanes = ["reader"]`, so they are shown but kept out of scoring and signals. No column and no section were added; Hacker News stays as it was.
- [x] Old blog entries: an entry is "today's" when it is first stored, so a new feed's whole backlog would arrive as news. The two stack blogs set `max_age_days = 3` in `config/feed_lanes.toml`; other feeds are unchanged.
- [x] `src/fetchers/releases.py` (no model calls) reads `[[repo]]` entries (`repo`, optional `name`, `major_minor_only`) from `config/stack-releases.toml` (`STACK_RELEASES_FILE`), seeded with ollama/ollama, anthropics/claude-code (`major_minor_only`), tailscale/tailscale, binwiederhier/ntfy, astral-sh/ruff and comfyanonymous/ComfyUI. `STACK_RELEASES_MAX` (8) caps the lines; 0 turns it off and nothing is fetched.
- [x] Each `releases.atom` is fetched concurrently with the other feeds: 15 s and 2 MB per repo, https to github.com only, redirects followed only within github.com (a renamed repo works; another host is never contacted). Invalid XML, a status error, an oversized body or a timeout fails that repo alone.
- [x] New means published after the repo's last shown release (table `stack_releases`) and at most 3 days old; a repo's first run shows only the last 24 hours. Several new releases are one line with the newest version and "+N more".
- [x] Prerelease tags (`rc`, `beta`, `alpha`, `dev`, `pre`, `nightly`) are skipped; `v1.2.3`, `1.2.3` and `name-v1.2.3` all parse; `major_minor_only` skips patch releases unless they are security releases.
- [x] Notes mentioning CVE-…, GHSA-…, "security fix(es)", "security release", "vulnerability" or "vulnerabilities" mark the line `security`: it sorts first and is never skipped or cut by the cap.
- [x] One highlight per line: the first useful bullet or sentence (for security, the matching one), plain text of at most 20 words. Headings, "What's Changed", contributor lines, changelog pointers, bare links, version bumps, `<script>`/`<style>` and PR references are skipped. No highlight is fine.
- [x] The state is saved only after the page and terminal output are built; a failed run saves nothing. A same-day re-run compares against the state from before today and shows the same list. Every fetched repo gets a row; failed repos are untouched; a line cut by the cap is not recorded as shown.
- [x] A "For the stack" block after Dates ahead, on the page and the terminal: name, linked version, security mark, "+N more", highlight, age. Hidden when empty. Text is escaped (Rich markup too); links are http(s) only.
- [x] Releases are never stored as articles, so signals, stories, Reading, Dates ahead and interest flags never see them. A pipeline run with releases leaves the signals golden output unchanged and makes no extra generate calls.
- [x] Liveness check using lanes: a reader-only fixture article that matches a ticker alias leaves the signals output equal to the golden file; the same article in the signals lane changes it.
- [x] The signals golden test passes unchanged.
- [x] `last_run.json` gains `releases: {repos, failed, shown, security}`. README documents the settings.
- [x] [HUMAN] The PM verifies each feed URL on hub and confirms the first run fetches them.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/fetchers/releases.py` | Create | Repo list, capped github.com-only fetch, tag rules, security mark, highlights, selection, state |
| `config/stack-releases.toml` | Create | The six seed repos |
| `src/db.py` | Modify | `stack_releases` table (created on old databases too) |
| `src/config.py` | Modify | `STACK_RELEASES_FILE`, `STACK_RELEASES_MAX` |
| `src/main.py` | Modify | Fetch with the feeds, build after Dates ahead, save state after the page is built, `last_run.json` |
| `src/publishers/html.py`, `templates/dashboard.html` | Modify | "For the stack" block |
| `src/publishers/terminal.py` | Modify | "For the stack" panel |
| `docs/FEEDS.md`, `config/feed_lanes.toml` | Modify | Cloudflare and Ollama blogs, reader lane only |
| `README.md` | Modify | The settings |
| `tests/test_stack_releases.py` | Create | Every rule above, the lanes liveness check and pipeline runs with the Ollama stub |

### Key Decisions

- atrade boundary exception: this adds feeds, but the signals output must stay byte-identical for them; the golden test proves it.
- **Releases are not articles.** Release notes are not news; the local model would cost GPU time for poor text, so lines are built in code and kept in their own table.
- **Lanes, not a `Signals` column.** `lanes = ["reader"]` already keeps a feed out of scoring and signals.
- **github.com only, redirects checked hop by hop.** The fetch never follows a redirect off github.com or to plain http.

## Feature: radar-flags

**Branch:** `feature/radar-flags`
**Depends on:** interest-filter, output-validator
**Status:** Merged (#155)
**Requires:** ai

### Goal

Write stack-relevant articles as flags that a downstream triage tool ingests. The brief only casts a cheap keyword net, in code; judging happens downstream.

### Acceptance Criteria

- [x] The contract is one host directory, `MORNING_BRIEF_LINK_DIR`: `interests/*.toml` (flag files, read-only) and `flags/YYYY-MM-DD.jsonl` (flag records). `docker-compose.link.yml` mounts only those two at `/app/link`; `scripts/run-pipeline.sh` adds it only when the variable is set and both exist, alongside the credentials file when that applies. Otherwise the compose command is unchanged.
- [x] A flag file sets `action = "flag"`, an optional `label`, `min_score` (default 3) and `[keywords]` (weights 1 to 5). Up to 20 files of 100 KB are read in name order; a link-directory file with another action or none is ignored with a warning; bad files and entries are skipped with a warning. An operator interests file with `action = "flag"` is a flag file only.
- [x] Flag files add their label through the existing label path and never enter interest keywords or feed minimums: selection, the `min_interest` gate, section order and every model request body are identical with and without them (end-to-end test).
- [x] Today's articles in the `reader` or `reading` lane, not duplicates, posts, promos or roundups, are scored per file; each counts once, under the file where it scores highest at or above `min_score`. At most `FLAGS_PER_RUN` (default 5; 0 turns it off) per run, highest score first, then newest, at most 2 per source. URLs flagged in the last 30 days are skipped (`flagged_urls` table, added to an existing database in place).
- [x] Record fields only: `url` (http(s), at most 2,048 characters), `title` (200 characters), `source`, `published` (UTC), `matched_keywords`, `score`, `what_happened` (the validated text cut to 60 words, or null when not extracted). Never full text; control characters stripped; one ASCII-escaped JSON object per line; at most 50 records and 1 MB a file. A test walks the file.
- [x] Writes are atomic (temp file plus rename inside `flags/`), a symlink at the target is refused, a same-day re-run keeps the earlier records and adds none twice, and the database is updated only after the file is in place. Any error is logged and the brief goes on. `last_run.json` gains `flags: {files, matched, written}`.
- [x] The signals golden test passes unchanged.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/flags.py` | Create | Flag files, selection, records, atomic write |
| `src/processors/interest.py` | Modify | Skip `action = "flag"` files when scoring |
| `src/publishers/html.py` | Modify | Labels shown when only flag files are labelled |
| `src/db.py` | Modify | `flagged_urls` table and helpers |
| `src/config.py` | Modify | `MORNING_BRIEF_LINK_DIR`, `FLAGS_PER_RUN` |
| `src/main.py` | Modify | Load flag files, run flags after extraction, status |
| `docker-compose.link.yml` | Create | The two mounts |
| `scripts/run-pipeline.sh` | Modify | Add the link override when set up |
| `tests/test_radar_flags.py`, `tests/test_run_pipeline.py` | Create / Modify | The criteria above |

### Key Decisions

- Flag records come from web articles and are read by an agent with privileges downstream, so they are treated as untrusted data: fixed fields, capped lengths, no full text.
- Flag files live outside the repo; the committed docs stay generic.
- Flags are a separate keyword net: a flag file may hold dozens of terms, so it must never shift what the brief selects, gates, orders or sends to a model.

## Feature: signal-direction

**Branch:** `feature/signal-direction`
**Depends on:** article-extraction; atrade `signal-direction-reader` merged
**Status:** Merged (#104)
**Requires:** ai

### Goal

Add an optional per-ticker news `direction` to the signals file for atrade's shadow arm. `score` is not changed.

### Acceptance Criteria

- [x] For articles that match ticker aliases (using the existing alias code, run before the LLM call), the extraction request includes those tickers. The response may contain `ticker_sentiment: {TICKER: -1|0|1}`. Tickers that weren't requested, and values that aren't one of those three, are discarded. Articles with no matches get no ticker list (checked with the stub).
- [x] Each signal record gains `direction` (a float in [-1, 1], the mean over contributing articles, rounded to 2 places, or null) and `direction_n` (an int). Fixture: a ticker with sentiments +1 and −1 gets `0.0` and `2`. With the stub returning `"bullish"`, the result is `null` and `0`.
- [x] `score`, `knowable_at`, `article_count` and provenance are byte-identical to the previous golden file. A test checks this field by field. The golden file is regenerated in this PR, with only the two new fields added.
- [x] The signals file emits `schema_version: "1.2.0"` (the contract, `docs/SIGNAL-SCHEMA.md`, is already at 1.2.0 with `direction` and `direction_n` documented, and atrade's reader has shipped). Signals are emitted after the extraction loop and take `direction` only from extracted signal articles, so direction is sparse at first.
- [x] The signal file contains no string values outside enumerated fields (a test walks the file).
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/schema.py` | Modify | `ticker_sentiment` field |
| `src/summarizers/local.py` | Modify | Pass matched tickers into the extraction call |
| `src/publishers/signals.py` | Modify | `direction`, `direction_n` |
| `tests/fixtures/brief_fixture/signals.golden.json` | Modify | New fields only |
| `tests/test_signal_direction.py` | Create | The criteria above |

### Key Decisions

- **No extra LLM call.** Sentiment rides on the existing extraction call.
- **Per ticker, not per article.** An article about one company often mentions others in passing.
- **Ship order:** contract bump in both repos, then atrade's reader merged, then this feature emits.

### Notes

Sentiment comes from a model reading untrusted article text, so a crafted article can push it. It is bounded, numeric and paper-only, and the shadow arm is there to measure whether it helps at all. Scores bunching between 0.44 and 0.61 is a scorer issue and is out of scope; it goes to the backlog.

## Feature: source-audit

**Branch:** `feature/source-audit`
**Depends on:** none
**Status:** Merged (#74)
**Requires:** both

### Goal

Measure, per feed, how much real article text comes through, so paywalled and truncated sources can be identified and replaced.

### Acceptance Criteria

- [ ] `morning-brief audit-sources --days N` exits 0 and prints one row per feed with:
  - item count
  - median extracted text length in words
  - share of items under `AUDIT_MIN_WORDS` (default 150)
  - share of items containing paywall markers (from `config/paywall_markers.txt`: "subscribe to continue", "sign in to read", and similar)
  - fetch error count
  - a verdict of `ok`, `truncated`, `paywalled` or `failing`

  It also writes the same data to `data/source-audit-<date>.json`.
- [ ] Fixture: a synthetic feed whose items are 40-word teasers plus a marker gets `paywalled`. A full-text feed gets `ok`. A feed returning HTTP errors gets `failing`.
- [ ] Read-only: the DB row count and the signals output are unchanged by an audit run.
- [x] [HUMAN] The PM runs it over 7 days on hub and posts the table in a PR comment with proposed replacements for every non-`ok` reader feed (free, full-text, journalist-direct first). Done 2026-11-30: the 7-day table and replacement proposals are held privately (they cover host-only feeds); generic reader-feed fixes landed in this PR.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/source_audit.py` | Create | Per-feed metrics and verdicts |
| `config/paywall_markers.txt` | Create | Marker phrases |
| `src/cli.py` *(confirm)* | Modify | `audit-sources` command |
| `tests/test_source_audit.py` | Create | The criteria above |

## Feature: feed-lanes

**Branch:** `feature/feed-lanes`
**Depends on:** source-audit
**Status:** Merged (#75)
**Requires:** ai

### Goal

Give each feed explicit lanes (`reader`, `signals`, `rnd`), so the news the operator reads, atrade's inputs and R&D material can each change without affecting the others.

### Acceptance Criteria

- [x] Feed config gains `lanes` (a list). `reader` feeds the briefing. `signals` feeds the scorer. `rnd` feeds only `radar-flags` and is never shown in the briefing.
- [x] The existing `signals = false` flag is migrated: `false` becomes lanes without `signals`. Feeds with no `lanes` keep today's behaviour (`reader` + `signals`).
- [x] arXiv feeds move to `rnd` only. The fixture run shows no arXiv item in the page JSON while its flag records still appear.
- [x] A fixture feed in `signals` only appears in signals output but not on the page; a `reader`-only feed does the reverse.
- [x] The signals golden test passes unchanged with today's feed config.
- [x] Feeds from `$MORNING_BRIEF_FEEDS_OVERLAY` merge over the committed config, matched by feed id. A missing overlay file is skipped with one INFO line.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/config.py` | Modify | Lanes, overlay path |
| feed config *(confirm path)* | Modify | Lanes on every feed; arXiv to `rnd` |
| `src/processors/selection.py` *(confirm)* | Modify | Reader lane only |
| `src/processors/scorer.py` input selection *(confirm)* | Modify | Signals lane only, output unchanged |
| `tests/test_feed_lanes.py` | Create | The criteria above |

### Key Decisions

- Lanes are per feed, not per article: simple, auditable, and they match how sources are actually chosen.

## Feature: reader-coverage

**Branch:** `feature/reader-coverage`
**Depends on:** feed-lanes, article-extraction, output-validator (extraction schema and validator)
**Status:** Merged (#79)
**Requires:** both

### Goal

Cover more articles, with richer extracted facts, so section summaries can run 2–5× longer.

### Acceptance Criteria

- [x] `READER_MAX_PER_CATEGORY` (default from Open Questions) replaces the fixed 8. A fixture with 20 eligible articles in one category summarizes exactly the configured number, chosen by interest score.
- [x] `EXTRACT_MAX_WORDS` defaults to 120, and the extraction schema gains `details`: up to 4 short factual sentences beyond `what_happened`, under the same validator.
- [x] Each run logs its total duration and per-stage durations. A run passing `RUN_DEADLINE_MINUTES` logs a warning (fixture with a stub clock).
- [x] [HUMAN] The PM confirms on hub that one full run finishes within the deadline, and posts the timing.
- [x] The signals golden test passes unchanged.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/config.py` | Modify | Caps, deadline |
| `src/summarizers/schema.py` | Modify | `details` field |
| `src/processors/selection.py` *(confirm)* | Modify | Configurable cap |
| `src/pipeline.py` *(confirm)* | Modify | Stage timing, deadline |
| `tests/test_reader_coverage.py` | Create | The criteria above |

## Feature: claude-section-writer

**Branch:** `feature/claude-section-writer`
**Depends on:** reader-coverage
**Status:** Merged (#83) — off by default; [HUMAN] key + live run open
**Requires:** both

### Goal

Have the Claude API write each reader section as a long, readable summary with research-paper-style citations, using only validated extractions.

### Acceptance Criteria

- [x] With `SUMMARY_WRITER=claude`, each reader section gets one API call. Input: section name, plus for each article its id, title, source, `what_happened` and `details`. Output: prose paragraphs where each chunk drawn from a source ends with `[[id]]`, or `[[id1,id2]]` when it combines sources. Target length comes from config.
- [x] Code splits the output into chunks at citation markers. Each chunk is validated against the union of its cited articles' text. Chunks that fail, cite unknown ids, or have no citation are dropped and counted in the run metadata.
- [x] If a section loses more than `WRITER_MAX_DROP_SHARE` of its chunks (default 0.3), or the API errors or times out, that section falls back to the local writer, and the page marks it "local fallback".
- [x] Spend guard: each call's token usage is recorded in SQLite, priced from config. When the month-to-date estimate reaches the cap, the writer switches to local until the month rolls over, logs once, and sends one `hub-alert`.
- [x] The API key comes from `$CREDENTIALS_DIRECTORY` (systemd `LoadCredential=`). With the credential missing, the writer falls back to local and logs that clearly, with no traceback containing secrets.
- [x] Tests use a stub HTTP server for the API. They cover valid output, an uncited chunk, an unknown id, a wrong number in a chunk, an API 500, and the cap being reached.
- [x] A test walks the request bodies the stub recorded and finds no article full text.
- [x] `SUMMARY_WRITER=local` uses the existing local path unchanged.
- [x] [HUMAN] Operator: API key on the SECRETS USB. PM: one live run on hub, posting the drop counts and token spend.
- [x] The signals golden test passes unchanged.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/claude_writer.py` | Create | API call, chunking, citation parsing |
| `src/summarizers/writer.py` | Create | Chooses `claude` or `local`, handles fallback |
| `src/validators/grounding.py` | Modify | Validate a chunk against several sources |
| `src/db.py` *(confirm)* | Modify | `api_usage` table |
| `src/config.py` | Modify | Writer, model, prices, cap, targets |
| systemd unit *(PM maps: the hub role that owns it)* | Modify | `LoadCredential=` |
| `tests/test_claude_writer.py` | Create | The criteria above |

### Key Decisions

- **Hybrid.** Local does the bulk extraction (one call per article). Claude does only the writing (one call per section). Quality goes up where it matters, while spend stays small and capped.
- **Extractions only.** Less data leaves the box, fewer tokens are used, and the validator has clean ground truth.
- **Fall back per section, not per page.** One bad section shouldn't cost the whole brief.

## Feature: cited-summary-page

**Branch:** `feature/cited-summary-page`
**Depends on:** claude-section-writer
**Status:** Merged (#84) — [HUMAN] phone review open (needs the Claude writer live)
**Requires:** both

### Goal

Render the brief as one long summary made of sections, with tappable citations, and per-article details tucked away.

### Acceptance Criteria

- [x] Each section renders its title followed by its prose. Each `[[id]]` becomes a small superscript link to that article's URL (several ids become several links), with the source name in the link's title.
- [x] Below each section, a collapsed "Sources (N)" list holds every cited article: title, source, and its `what_happened`.
- [x] `dates-ahead` and the "On radar" and "For the stack" labels still render.
- [x] A test walks the rendered page JSON and HTML: every citation link matches an article in that section, no `[[` markers remain in the HTML, and every cited article appears in the sources list.
- [x] The page passes an HTML validator (`html5validator` or equivalent, pinned) in CI.
- [x] [HUMAN] The operator reads one live brief on the phone and approves the layout.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `templates/` *(confirm)* | Modify | Section prose, citations, collapsed sources |
| page publisher *(confirm)* | Modify | New page JSON shape |
| `tests/test_cited_page.py` | Create | The criteria above |

## Feature: social-feeds

**Branch:** `feature/social-feeds`
**Depends on:** feed-lanes, article-extraction, output-validator (`what_happened` and the validator)
**Status:** Merged (#80)
**Requires:** ai

### Goal

Support journalist-direct sources: Bluesky and Mastodon profile feeds, plus Substack and Ghost newsletters.

### Acceptance Criteria

- [x] Feed config accepts `kind`: `article` (default), `post` or `newsletter`.
  - `post` items (Bluesky and Mastodon RSS) skip page fetching and the extraction call. Their post text is used directly as `what_happened`, capped at 120 words, and validated against itself. The stub records no generate call for them.
  - `newsletter` behaves like `article`. If the item's own content field already holds at least `AUDIT_MIN_WORDS` words, that text is used instead of fetching the page.
- [x] Posts from one author within `POST_GROUP_HOURS` (default 12) are grouped into one source entry, so a thread isn't counted as many sources.
- [x] Fixtures (synthetic) cover a Bluesky-style RSS profile, a Mastodon-style RSS profile and a newsletter feed with full content.
- [x] `source-audit` reports `post` feeds with verdict `ok-post` (short by design).
- [x] The signals golden test passes unchanged (`post` feeds default to the `reader` lane only).
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/fetchers/` *(confirm)* | Modify | Feed `kind` handling |
| `src/processors/source_audit.py` | Modify | `ok-post` verdict |
| `tests/fixtures/social/` | Create | Synthetic feeds |
| `tests/test_social_feeds.py` | Create | The criteria above |

### Notes

The specific journalists and accounts go in the uncommitted feeds overlay, not the repo.

## Feature: summary-bakeoff

**Branch:** `feature/summary-bakeoff`
**Depends on:** claude-section-writer
**Status:** Merged (#85)
**Requires:** ai

### Goal

Make the "go back to local-only" decision measurable: score any local model's section writing against the Claude writer on the same day's extractions.

### Acceptance Criteria

- [x] `morning-brief bakeoff --model NAME --date YYYY-MM-DD` runs the local writer with that model on the stored extractions for that date, without publishing. It prints, side by side with that day's Claude output:
  - chunk validator pass rate
  - citation coverage (share of articles cited)
  - words per section
  - fallback count
- [x] It writes `data/bakeoff-<date>-<model>.json` and exits 0. A date with no stored extractions exits non-zero with a clear message.
- [x] Fixture: stub models with known outputs produce the expected scores.
- [x] It makes no API calls (the stub records none).
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/bakeoff.py` | Create | Scoring |
| `src/cli.py` *(confirm)* | Modify | `bakeoff` command |
| `tests/test_bakeoff.py` | Create | The criteria above |

### Key Decisions

- The switch back to local is a config flip (`SUMMARY_WRITER=local`), made when a bakeoff shows parity. The radar entry carries the trigger.

## Feature: fetch-contact

**Branch:** `feature/fetch-contact`
**Depends on:** none
**Status:** Merged (#86)
**Requires:** both

### Goal

Every outbound fetch identifies the tool and a way to reach the operator, and the public page shows the same contact.

### Acceptance Criteria

- [ ] All HTTP requests (feeds, article extraction, and later EDGAR and wires) go through one client that sends a single User-Agent built from config: tool name, version, and `CONTACT_EMAIL` or `CONTACT_URL`. A stub server records the header on every request type.
- [ ] With `CONTACT_EMAIL` unset, feed fetches still run with a contact-less User-Agent and log one WARNING.
- [ ] The page build adds a small "Contact" footer line from `CONTACT_EMAIL` when set, and leaves it out when unset. A test builds the page both ways.
- [ ] The address never reaches git or logs: a test scans tracked files and captured logs for the configured value.
- [x] [HUMAN] The operator creates the alias. The PM sets `CONTACT_EMAIL` on hub (host-only contact file). Hub can't send the test email (the ISP blocks outbound port 25), so the operator mailed the alias from the phone and confirmed it forwards (2026-12-12)
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/http.py` *(confirm; reuse an existing client if there is one)* | Create | Shared client and User-Agent |
| `src/config.py` | Modify | `CONTACT_EMAIL`, `CONTACT_URL` |
| page template *(confirm path)* | Modify | Contact footer |
| `tests/test_fetch_contact.py` | Create | The criteria above |

### Key Decisions

- **An alias, not a real mailbox.** It forwards to an inbox the operator watches, doesn't reveal the real address, and can be switched off and replaced if it attracts spam.
- **The address is injected at build time.** It appears on the deployed page but never in the public repo.

## Feature: filings-contract

**Branch:** `feature/filings-contract`
**Depends on:** feed-lanes
**Status:** Merged (#94)
**Requires:** ai

### Goal

Define the filings-lane file and the backfill history file in SIGNAL-SCHEMA, and add a CIK to every stock in the alias map, without changing any existing signal.

### Acceptance Criteria

- [x] `docs/SIGNAL-SCHEMA.md` gets the next minor version and a new section for `signals-filings.json` and `filings-history.jsonl`, following §8's rules. The section covers:
  - every field and its type
  - the enums: `lane` = `filings`; `event` = `earnings`, `guidance`, `acquisition`, `agreement`, `exec_change`; `origin` = `edgar`, `wire`, `both`
  - the `direction` range [-1, 1], or null
  - `direction_n`, the count of verified components
  - the component fields: `eps_yoy`, `rev_yoy`, `rev_accel`, `guidance_change`
  - `in_model_window` (bool)
  - the `knowable_at` rule from Constraints
- [x] A JSON schema file for both new files is committed. A test validates the synthetic fixtures against it.
- [x] `config/ticker_map.toml` gains `cik` for every stock symbol and none for ETFs. A test loads the real file and fails if any stock lacks a 10-digit CIK or any ETF has one.
- [x] The signals golden test passes unchanged: adding `cik` does not alter matching.
- [x] The same SIGNAL-SCHEMA text lands in atrade (companion `filings-reader`) the same day.
- [x] [HUMAN] The PM checks each CIK against EDGAR's company search on hub.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `docs/SIGNAL-SCHEMA.md` | Modify | Version bump, new section |
| `docs/schemas/signals-filings.schema.json` | Create | Machine-checkable schema |
| `config/ticker_map.toml` | Modify | `cik` per stock |
| `tests/fixtures/filings/` | Create | Synthetic files for both formats |
| `tests/test_filings_contract.py` | Create | The criteria above |

### Key Decisions

- **Separate file, not new records in the existing file.** atrade's current reader ignores unknown fields. If filings records arrived in the existing file, they would silently mix into the news shadow arm. A separate file makes that impossible.
- `direction` is defined here independently of `signal-direction`'s field, so this plan doesn't wait on it. The two may be unified later.

## Feature: edgar-fetcher

**Branch:** `feature/edgar-fetcher`
**Depends on:** filings-contract, fetch-contact
**Status:** Merged (#96)
**Requires:** both

### Goal

Each run, fetch new 8-K filings for the universe's stocks from EDGAR, with their exhibit press releases and exact acceptance times.

### Acceptance Criteria

- [x] `morning-brief filings fetch` reads the CIKs from the alias map and gets each company's recent filings from EDGAR's JSON submissions API *(PM verifies the endpoint)*. For each new 8-K it stores:
  - accession number
  - CIK and ticker
  - acceptance time (UTC)
  - item numbers
  - the primary document's and Exhibit 99.x's text
  - `origin = edgar`
  - fetch time
- [x] Only items listed in `FILINGS_ITEMS` are stored (default `2.02,7.01,8.01,1.01,2.01,5.02`). Re-running is idempotent: accession numbers are unique.
- [x] Acceptance-time conversion is tested on fixtures on both sides of a daylight-saving change.
- [x] [HUMAN] The PM confirms which zone the API's acceptance time is really in, by comparing one known filing with its EDGAR index page, and records the answer in a code comment and the test.
- [x] With `CONTACT_EMAIL` unset, the command exits 0, logs one WARNING and stores nothing. A stub HTTP server records that no request was made.
- [x] Against the stub server:
  - every request carries the User-Agent
  - no more than `SEC_MAX_RPS` requests are sent in any one-second window
  - a 429 triggers backoff
  - repeated 403s stop the run for that day with an ERROR
  - the contact address is absent from captured logs
- [x] The daily `morning-brief` run calls the fetch step when the `filings` lane is enabled. A fetch failure is logged and never fails the brief.
- [x] The signals golden test passes unchanged.
- [x] [HUMAN] With `CONTACT_EMAIL` already set by `fetch-contact`, the PM confirms one real run stores the latest earnings 8-K for at least one stock.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/fetchers/edgar.py` | Create | Client, rate limiter, parsing |
| `src/storage/filings.py` *(confirm)* | Create | `filings` table |
| `src/cli.py` *(confirm)* | Modify | `filings fetch` |
| `src/config.py` | Modify | `SEC_MAX_RPS`, `FILINGS_ITEMS`, lane toggle |
| `tests/fixtures/edgar/` | Create | Synthetic submissions JSON and filings |
| `tests/test_edgar_fetcher.py` | Create | The criteria above |

### Key Decisions

- **Per-company polling of the submissions API**, not the all-filers "latest filings" feed. The universe is small, the volume is a handful of requests per run, and it gives item numbers and acceptance times in one place.
- **Earnings releases are 8-K Item 2.02** with the press release attached as Exhibit 99.1, so EDGAR alone covers both the filing and the release.

## Feature: wire-feeds

**Branch:** `feature/wire-feeds`
**Depends on:** edgar-fetcher
**Status:** Held (no qualifying feed, 2026-11-22)
**Requires:** both

### Goal

Add press-release wire feeds to the `filings` lane, matched to universe stocks only by exchange-ticker tags, and merged with the EDGAR copy of the same release.

### Acceptance Criteria

- [ ] Feeds with `lanes = ["filings"]` and `kind = "wire"` are fetched by the shared feed fetcher. They never appear in the reader or signals lanes (a fixture proves both).
- [ ] An item matches a stock only through an exchange tag, such as `(NYSE: XYZ)` or `(Nasdaq: XYZ)`, for a universe stock. Alias text is never used. Fixtures:
  - an item that mentions the company name without a tag is not matched
  - a tag for a non-universe ticker is not matched
  - ETFs are never matched
- [ ] Matched items are stored in `filings` with `origin = wire` and their publish time.
- [ ] A wire item and an EDGAR filing for the same ticker are merged into one event (`origin = both`) when both hold:
  - they fall within `MERGE_WINDOW_HOURS` (default 24)
  - their normalized opening text is similar enough (`MERGE_SIMILARITY`, default 0.8)

  The merged event keeps the earlier timestamp as `knowable_at`, and extraction uses the EDGAR text. A fixture pair proves it.
- [ ] The signals golden test passes unchanged.
- [ ] [HUMAN] The PM checks which wire each universe stock uses (from its latest earnings release), adds only verified free, full-text feeds to config, and confirms a real run fetches them.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| feed config *(confirm path)* | Modify | Wire feeds, `filings` lane |
| `src/fetchers/wire.py` | Create | Ticker-tag matching |
| `src/processors/filings_merge.py` | Create | Wire and EDGAR merge |
| `tests/fixtures/wire/` | Create | Synthetic feeds |
| `tests/test_wire_feeds.py` | Create | The criteria above |

### Key Decisions

- Exchange tags are precise. The existing alias-in-text matching is noisy, and this lane must not inherit that.

### Notes

GlobeNewswire publishes public RSS feeds, including site-wide, public-company, subject and industry feeds. PR Newswire publishes RSS and full-text feeds. The PM verifies the current URLs.

### Hold reason (PM, 2026-11-22)

- No free, full-text wire feed works from hub: PR Newswire's RSS carries only ~290-character summaries; GlobeNewswire returns 403 to hub even with the contact User-Agent; Business Wire's public RSS returns no items.
- EDGAR already carries every universe earnings release as an 8-K EX-99.1, accepted 0–20 minutes after the wire (e.g. 2 min for one pre-market release, 18 min for another). With one brief a day, the wire adds no usable lead time.
- Revisit if a free full-text wire becomes reachable, or if the lane moves to intraday runs. The contract's `origin = wire | both` values stay defined but unused.


## Feature: filing-facts

**Branch:** `feature/filing-facts`
**Depends on:** edgar-fetcher
**Status:** Merged (#97)
**Requires:** both

### Goal

Extract earnings and guidance numbers from each earnings release, verify them against the text, and compute a bounded direction in code.

### Acceptance Criteria

- [x] For each stored `2.02` event (or wire earnings release), one local-model call returns JSON matching a strict schema:
  - diluted EPS, current and prior-year period
  - revenue, current and prior-year period
  - the guidance range for the next period or year, if given (low, high, metric, period)
  - each value as written plus its scale ("in millions")

  Invalid JSON is retried once, then stored as failed.
- [x] Every extracted number is checked against the source text after normalization: commas, currency symbols, parentheses for negatives, and "billion"/"million". An unverified value is set to null and counted. Fixtures:
  - a release whose numbers are all present verifies fully
  - an altered number is nulled
- [x] Code computes the components:
  - `eps_yoy` and `rev_yoy`, as % change between the current and prior-year values from the same release, so the scale cancels
  - `rev_accel`: this quarter's `rev_yoy` minus the same company's previous quarter's, from stored history
  - `guidance_change`: +1, 0 or -1, comparing this release's guidance midpoint with the same metric and period's midpoint from the company's previous release in the table, beyond `GUIDANCE_TOLERANCE`
- [x] `direction` = `clip(Σ wᵢ·tanh(componentᵢ / kᵢ), -1, 1)`, over verified components only, with weights renormalized. Weights and `k` come from config. `direction_n` is the number of components used; with none, direction is null.
- [x] A test with a stub model shows:
  - the prompt contains no instruction to judge good or bad news
  - the model's output can't set `direction` directly (an injected `"direction": 1` in the output is ignored)
- [x] The call sends `num_ctx` and the deterministic temperature and seed from config, and trims long releases to the financial tables and highlights *(implementation decides how)* within the context budget.
- [x] [HUMAN] The PM runs it on hub on the last four earnings releases of three universe stocks and posts each extracted value next to the release text in a PR comment.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/filing_facts.py` | Create | Extraction call, verification |
| `src/processors/filing_direction.py` | Create | Components and direction |
| `src/summarizers/schema.py` *(confirm)* | Modify | Extraction schema |
| `src/config.py` | Modify | Weights, `k`, tolerance |
| `tests/test_filing_facts.py` | Create | The criteria above |

### Key Decisions

- **Year-over-year growth is a stand-in for "surprise".** Analyst consensus isn't freely available. Acceleration and guidance changes are kept as separate components so the event study can test each one.
- **Direction is code, not model judgement**, for injection resistance and to limit the model recalling outcomes.

## Feature: filings-signals

**Branch:** `feature/filings-signals`
**Depends on:** filing-facts, atrade `filings-reader` merged (wire-feeds held 2026-11-22; EDGAR-only)
**Status:** Merged (#99)
**Requires:** ai

### Goal

Emit `signals-filings.json` each run, next to the existing signals file.

### Acceptance Criteria

- [x] Each run writes `signals-filings.json` atomically (temp file and rename), with one record per event whose `knowable_at` falls within `FILINGS_EMIT_DAYS` (default 30).
- [x] The output validates against the committed schema. A test walks every string, and only enum values, tickers, timestamps and pattern-checked accession numbers are allowed.
- [x] A golden file for the filings output is added (`tests/fixtures/brief_fixture/signals-filings.golden.json`). The existing signals golden test passes unchanged.
- [x] The run time never appears as `knowable_at`: a fixture whose fetch happens two days after acceptance keeps the acceptance time.
- [x] With the lane disabled, no file is written and the existing output is byte-identical.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/publishers/signals_filings.py` | Create | Writer |
| `src/cli.py` *(confirm)* | Modify | Call it in the daily run |
| `tests/fixtures/brief_fixture/signals-filings.golden.json` | Create | Golden output |
| `tests/test_filings_signals.py` | Create | The criteria above |

## Feature: filings-backfill

**Branch:** `feature/filings-backfill`
**Depends on:** filing-facts
**Status:** Merged (#100)
**Requires:** both

### Goal

Rebuild the filings history from EDGAR's archive so the hypothesis can be tested on years of events, instead of waiting a year for new ones.

### Acceptance Criteria

- [x] `morning-brief filings backfill --since YYYY-MM-DD` does the following for every universe stock:
  - fetches historical earnings 8-Ks and their exhibits, including the API's older paged files
  - stores them in the same `filings` table
  - extracts facts with the same code as the daily run
  - writes `data/filings-history.jsonl` in the contract format
- [x] Each record carries `in_model_window` = `knowable_at` earlier than `FILINGS_MODEL_CUTOFF` (runtime config, the configured model's training-data cutoff).
- [x] Resumable: a second run skips stored accession numbers. A stub clock past `BACKFILL_WINDOW_UTC` stops the run cleanly at the next item, with a summary line.
- [x] Rate limiting and the User-Agent rule are the same as `edgar-fetcher`'s (shared client; a test shows it).
- [x] [HUMAN] The PM sets `FILINGS_MODEL_CUTOFF` from the model card, runs the backfill on hub, and posts these counts in the PR:
  - events per stock
  - verification rate
  - `direction_n` distribution
  - in-window vs out-of-window counts
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/fetchers/edgar.py` | Modify | Historical paging |
| `src/processors/filings_backfill.py` | Create | Resumable, window-bound runner |
| `src/cli.py` *(confirm)* | Modify | `filings backfill` |
| `tests/test_filings_backfill.py` | Create | The criteria above |

### Notes

Only events after the model's cutoff are fully free of the model having seen what came next. Earlier events are reported, but kept separate.

## Feature: filing-events

**Branch:** `feature/filing-events`
**Depends on:** filings-signals
**Status:** Merged (#174)
**Requires:** ai

### Goal

Emit non-earnings 8-K events (agreements, acquisitions, executive changes, standalone guidance updates) as typed events, so they can be tested separately.

### Acceptance Criteria

- [x] Items map to events in code, with no model call:
  - `1.01` → `agreement`
  - `2.01` → `acquisition`
  - `5.02` → `exec_change`
- [ ] A `7.01` or `8.01` release, or an untagged-item wire release, becomes `guidance` only when `filing-facts` extracts a verified guidance range from it. `guidance_change` and `direction` are computed as for earnings. (EDGAR part done in #174; the wire part waits on `wire-feeds`)
- [x] Non-guidance events have `direction` null. They appear in the output and the history file. A fixture covers each type.
- [x] The filings golden file is regenerated in this PR with only the new event records added. A field-by-field test shows the earnings records are unchanged.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/filing_events.py` | Create | Item-to-event mapping |
| `src/publishers/signals_filings.py` | Modify | Emit new types |
| `tests/test_filing_events.py` | Create | The criteria above |
| `src/db.py` | Modify | Extract guidance candidates |
| `src/processors/filing_facts.py` | Modify | Docstring only |
| `src/processors/filings_backfill.py` | Modify | `--counts` verification rate covers earnings only |
| `src/cli.py` | Modify | `filings extract` help text |
| `tests/test_filings_signals.py` | Modify | Golden fixture filings |
| `tests/test_filing_facts.py` | Modify | A 7.01 is now extracted |
| `tests/fixtures/brief_fixture/signals-filings.golden.json` | Modify | New records |
| `tests/fixtures/filings/earnings-records.pre-filing-events.json` | Create | Previous earnings records |

### Key Decisions

- No direction for agreements, acquisitions or executive changes: their effect isn't well defined in code. The event study measures them by type.

## Feature: attribution-and-roles

**Branch:** `feature/attribution-and-roles`
**Depends on:** none
**Status:** Merged (#115)
**Requires:** both

### Goal

Every extracted claim records who said it and who it's about, and every named person carries a role. The writer can't attach a statement to the wrong person or name someone without saying who they are.

### Acceptance Criteria

- [ ] **Extraction schema:** gains `people: [{name, role}]`, plus `speaker` and `subject` on each claim. Running extraction validation on `tests/fixtures/v2/attribution_bad_extraction.json` rejects a quoted or reported claim that has no `speaker`.
- [ ] **Misattribution check:** the output validator, run on `tests/fixtures/v2/attribution.json` (person A's statement about person B's term), drops a written sentence that gives the statement to A about A, and keeps the correctly attributed sentence.
- [ ] **Role check:** the output validator drops a sentence that introduces a person with no role, either in the sentence or in `people`. It keeps the same sentence once the role is added.
- [ ] **Writer prompt:** the first mention of a person includes their role, and quotes stay attached to their speaker. The rendered fixture page shows roles on first mention.
- [ ] `signals-golden-test` passes unchanged
- [x] [HUMAN] read one live edition; no named person appears without a role
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/extractor.py` | Modify | `people`, `speaker` and `subject` fields |
| `src/processors/extractor.py` (prompt) | Modify | ask for role and speaker |
| `src/validators/attribution.py` | Create | speaker/subject and role checks |
| `src/summarizers/claude_writer.py`, `src/summarizers/local.py` (prompts) | Modify | role-on-first-mention and quote rules |
| `tests/test_attribution.py` | Create | criteria above |
| `tests/fixtures/v2/attribution*.json` | Create | synthetic fixtures |

### Key Decisions

- **Matching in code:** the checks match names in code against the extraction fields, not with another model call, so they cost nothing to run.
- **Roles from the article:** roles come from the article itself via local extraction. No web lookups.

## Feature: validator-rules-v2

**Branch:** `feature/validator-rules-v2`
**Depends on:** none
**Status:** Merged (#116)
**Requires:** ai

### Goal

Drop the new filler forms before render: meta-sentences, truncated sentences, cross-source arithmetic and page-metadata facts.

### Acceptance Criteria

- [ ] **Meta-sentences:** sentences whose subject is the coverage itself are dropped ("Other coverage looked at…", "a review noted that…", "In other news,", "<X> has two matters in view"). Patterns live in `config/filler-patterns.toml`, and adding a pattern there takes effect without code changes (test edits a temp copy).
- [ ] **Truncation:** a sentence at a paragraph's end that stops at a month or title abbreviation or a dangling preposition ("…until Nov.") is dropped. Controls ending in "U.S." or "Inc." mid-paragraph are kept.
- [ ] **Cross-source arithmetic:** a sentence whose numbers or date intervals appear in none of its cited extractions is dropped ("four days before", "compared with 37"). A sentence whose numbers all appear in a cited extraction is kept.
- [ ] **Page metadata:** extraction ignores page-chrome facts such as image, video and word counts. On a fixture article containing "66 images, 0 videos", the extraction has no such fact.
- [ ] **Fixture run:** the validator CLI on `tests/fixtures/v2/filler.json` drops exactly the flagged sentences and keeps every control, exit 0
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/validators/grounding.py` (or a new `src/validators/rules.py`) | Modify | four new rule types |
| `config/filler-patterns.toml` | Create | editable meta-sentence patterns |
| `src/processors/extractor.py` (prompt) | Modify | exclude page-chrome facts |
| `tests/test_validator_v2.py` | Create | criteria above |
| `tests/fixtures/v2/filler.json` | Create | flagged sentences and controls |

### Key Decisions

- **Drop, don't rewrite:** a dropped sentence is removed rather than sent back to the writer. This adds no Claude calls and matches the existing validator's behavior.

## Feature: topic-routing

**Branch:** `feature/topic-routing`
**Depends on:** none
**Status:** Merged (#117)
**Requires:** ai

### Goal

An article's section comes from what it's about, not the feed it arrived on.

### Acceptance Criteria

- [ ] **Section field:** extraction returns `section` from a closed list in `config/sections.toml`: the existing sections plus `science-space`, `sports`, `reading` and `drop`.
- [ ] **Content wins:** on a fixture where an article from a crypto-lane feed is about data-center power leases, the article lands in the section its extraction names, not Crypto.
- [ ] **Fallback:** a missing or invalid `section` value falls back to the feed lane's default section. Tested with a malformed extraction.
- [ ] **`drop`:** items with no national or interest relevance (for example a local crime report) are left out of every section.
- [ ] **Renders:** Sports and Science/Space render as their own sections on the fixture page
- [ ] `signals-golden-test` passes unchanged (routing affects reader sections only)
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `config/sections.toml` | Create | closed section list, order, collapsed-by-default flags; also absorbs `section-polish`'s display names if that has merged (one section file, not two) |
| `src/processors/extractor.py` | Modify | `section` field |
| `src/processors/lanes.py` | Modify | content section overrides the feed default for the reader lane |
| `tests/test_topic_routing.py` | Create | criteria above |

## Feature: freshness-gate

**Branch:** `feature/freshness-gate`
**Depends on:** none
**Status:** Merged (#118)
**Requires:** ai

### Goal

Months-old announcements stop appearing as news.

### Acceptance Criteria

- [ ] **Event date:** extraction records `event_date` per fact: when it happened, not when the article was published.
- [ ] **Gate:** with a frozen clock, facts with `event_date` older than `FRESHNESS_DAYS` (config, default 4) are dropped before writing. Future-dated facts (upcoming hearings, launches) are kept.
- [ ] **Exception hook:** a hook `is_active_story(article)` is consulted, and facts it accepts are kept regardless of age. It returns False until `story-threads` lands.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/extractor.py` | Modify | `event_date` |
| `src/processors/freshness.py` | Create | freshness filter and story hook |
| `tests/test_freshness.py` | Create | criteria above, frozen clock |

## Feature: neutral-voice

**Branch:** `feature/neutral-voice`
**Depends on:** attribution-and-roles
**Status:** Merged (#119)
**Requires:** both

### Goal

The politics and world sections report what happened in neutral terms. Evaluative language survives only as an attributed quote. This applies equally regardless of who the subject is.

### Acceptance Criteria

- [ ] **Neutral claims:** extraction marks evaluative source sentences `tone: evaluative` and supplies a neutral claim. A fixture sentence like "X doubled down on <loaded description>" yields "X announced <concrete action>".
- [ ] **Loaded terms:** the validator applies `config/loaded-terms.toml` to the sections listed there (default: us-politics, world). A sentence using a listed term outside an attributed quote is dropped; the same term inside a quote with a speaker is kept.
- [x] [HUMAN] read one live edition's politics and world sections for leaked editorializing
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `config/loaded-terms.toml` | Create | editable term list and the sections it applies to |
| `src/processors/extractor.py` (prompt) | Modify | tone flag and neutral claim |
| `src/validators/tone.py` | Create | loaded-term check |
| `tests/test_neutral_voice.py` | Create | criteria above |

## Feature: story-threads

**Branch:** `feature/story-threads`
**Depends on:** attribution-and-roles, freshness-gate, topic-routing
**Status:** Complete
**Requires:** both

### Goal

Multi-week stories become persistent threads. Each has a short, slowly updated background and today's update, shown at the top of its section. The writer handles one story at a time instead of blending it into a section paragraph.

### Acceptance Criteria

- [x] **Storage:** SQLite tables `stories` (slug, title, section, background, started, last_update, status active|dormant|closed, pinned) and `story_items` (story, article, date).
- [x] **Matching:** extraction adds `topic_keys` (3–6 keywords). Matching shortlists active stories by keyword overlap, then a local-model yes/no confirms the top candidate. Run on two synthetic days, day 2's matching article joins day 1's story.
- [x] **New stories:** a story is created when at least 2 articles from at least 2 sources share topic keys and the local model says they report one event still unfolding (a per-article `ongoing_hint` was true for 48 of 56 live articles, so it was dropped), only in sections listed in config (default: world, us-politics, crypto). New stories per day are capped by config (default 2).
- [x] **Updates:** each active story with items today gets one Claude call returning a cited `today` paragraph and an updated `background` of at most 120 words. Story calls per run are capped by config (default 5); a stub Claude client records the call count. Stories beyond the cap fall back to the normal section summary.
- [x] **No duplicates:** articles used in a story are removed from that section's summary input. The fixture page shows no fact twice.
- [x] **Lifecycle:** with a fake clock, a story with no items for `STORY_DORMANT_DAYS` (default 10) goes dormant, and one dormant for 60 days closes. `freshness-gate`'s hook now returns True for articles matched to active stories.
- [x] **CLI:** `stories list`, `stories close <slug>`, `stories pin <slug>` and `stories rename <slug> <title>` work against a temp database (exit codes checked).
- [x] **Render:** a story shows its title, a "Day N" badge (days since started), a collapsed "The story so far" with the background, and today's update with citations.
- [ ] [HUMAN] after a week live, the operator confirms the threads track real ongoing stories
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/stories/store.py` | Create | tables and lifecycle |
| `src/stories/match.py` | Create | keyword shortlist and local confirm |
| `src/stories/writer.py` | Create | capped per-story Claude call |
| `src/cli.py` | Modify | `stories` subcommands |
| `templates/dashboard.html` + `src/publishers/html.py` | Modify | story block |
| `tests/test_stories.py` | Create | two-day run, caps, lifecycle, CLI |

### Key Decisions

- **One story per call:** each Claude call sees one story plus its background, not a blended section. This is the main quality lever, and it keeps each call small.
- **Cheap matching:** keywords first, then a local-model confirm. No embeddings service to run.
- **State is backed up:** story state lives in the existing SQLite database under the backed-up data path.

## Feature: reading-section

**Branch:** `feature/reading-section`
**Depends on:** topic-routing
**Status:** Merged (#120)
**Requires:** ai

### Goal

Blogs, essays, newsletters and Show-HN-style posts get a light-touch Reading section: interest-matched, a bit varied, not ranked by popularity, and not summarized like news.

### Acceptance Criteria

- [ ] **Pool:** the Reading pool is items in the `reading` lane plus articles routed to `reading`. Items must pass the interest-filter threshold.
- [ ] **Selection:** N items (config, default 6), sampled by interest weight with a date-seeded random generator, at most 2 per source. The same date and pool give the same picks; a different date gives different picks.
- [ ] **No popularity signal:** HN points, rank and comment counts are not inputs. A test asserts the scoring function never reads those fields.
- [ ] **Item format:** title, source domain, a "why it might interest you" line of at most 25 words (local model, from the extraction) and a link. No citations, no section summary.
- [ ] **No duplicates:** Reading items are excluded from news sections. rnd-lane processing is unchanged.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/reading.py` | Create | pool, weighted sampling, per-source cap |
| `templates/dashboard.html` + `src/publishers/html.py` | Modify | Reading list |
| `config/feed_lanes.toml` | Modify | mark blog/HN/newsletter feeds `reading` |
| `tests/test_reading.py` | Create | criteria above |

## Feature: economy-glance

**Branch:** `feature/economy-glance`
**Depends on:** none
**Status:** Merged (#156)
**Requires:** both

### Goal

Replace the DeFi TVL "Markets" block with a short "Economy at a glance": six indicators from
public-domain U.S. government data fetched without a key (Treasury, Federal Reserve H.10, EIA, BLS),
each shown as level, direction and change with a sparkline, plus 2–3 plain sentences built in code
from fixed templates. No model call, no ticker board, no key.

### Acceptance Criteria

- [x] **Sources:** `src/economy/sources.py` has one async fetcher per source (Treasury daily yield
  curve CSV, Fed H.10 broad dollar CSV, EIA gas/diesel RSS, BLS v2 JSON), each limited to 20 s and
  2 MB, https and the same host after redirects (followed by hand, parsed host compared). Parsing is
  strict and by column or series name; `ND`, `-` and empty cells are skipped. A failure, changed
  format or a value outside the series' range in `config/economy.toml` drops that series for the
  day with a warning. Early in January the previous year's Treasury file is fetched too.
- [x] **Store:** `economy_observations (series, date, value, first_seen)`, created in place on an
  existing database, kept 400 days; revisions update the value and keep `first_seen`. Gasoline
  history builds up from it. A source that fails shows its stored value while it is no older than
  10 days (daily), 14 (weekly) or 50 (monthly, counted from the month's end). BLS is requested at
  most once per series a day (`meta` key `economy:bls_day:<series>`), so a same-day re-run uses
  stored values. The CPI 12-month change is computed at fetch time (the reply holds three years)
  and stored as `cpi_12m`.
- [x] **Glance** (`src/economy/glance.py`, pure): 10-year and 2-year yields with 1-week and 1-month
  change in percentage points; dollar and gasoline in percent (gasoline also shows the price),
  against the observation nearest 7 and 30 days earlier within 4 days, else no figure. Inflation
  and unemployment show level and previous month every day, marked "new" for 3 days after a new
  month first arrives (not on a series' first load). Direction up/down/flat with a flat band per
  series in config. Every indicator carries its date; one with no valid or fresh data is left out;
  the block is hidden with fewer than 2.
- [x] **Read:** 2 or 3 sentences from templates: a new release first, then the largest move
  relative to its flat band; a quiet week says so. The only everyday meaning given is that a
  higher (lower) Treasury yield tends to push mortgage rates up (down). No advice, forecasts or
  causes. Every template agrees with its computed sign (tested for every series and direction).
- [x] **Sparklines:** inline SVG, last 30 days (daily) or last 12 points (weekly, monthly), at least
  5 points, no scripts, `role="img"` with an `aria-label` and `<title>`.
- [x] **Render:** "Economy at a glance" where "Markets" was, on the page and terminal; direction by
  arrow and word; a source line credits the U.S. Treasury, Federal Reserve, EIA and BLS.
- [x] **Removed:** DeFi Llama TVL and chain fetcher, its rows and tests; the unused FRED and Finnhub
  fetcher (`src/fetchers/financial.py`) and their keys. CoinGecko prices and Etherscan gas, when
  present, show as a small "Crypto" list; old FRED/DeFi rows in `market_data` are never shown.
- [x] `ECONOMY_ENABLED` (default true); `last_run.json` has `economy: {shown, failed}`; never fatal.
- [x] The signals golden output is unchanged and no generate calls are added (tested end to end).
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/economy/sources.py` | Create | guarded HTTP, strict parsers, one fetcher per source, config loader |
| `src/economy/glance.py` | Create | changes, directions, staleness, "new", sparklines, template read |
| `src/economy/run.py` | Create | fetch, store and build; BLS once a day; `EconomyRun` metadata |
| `config/economy.toml` | Create | series, plausible ranges, indicators, flat bands, staleness limits |
| `src/db.py` | Modify | `economy_observations` table and helpers; crypto-only market rows |
| `src/fetchers/crypto.py` | Modify | remove `fetch_defi_llama_tvl` |
| `src/fetchers/financial.py` | Delete | FRED and Finnhub, unused |
| `src/config.py` | Modify | `ECONOMY_ENABLED`; drop the FRED and Finnhub keys |
| `src/main.py`, `src/cli.py` | Modify | run the block in Stage 1; pass it to the page and terminal |
| `src/publishers/html.py`, `templates/dashboard.html` | Modify | economy block and small Crypto list in place of Markets |
| `src/publishers/terminal.py` | Modify | economy panel and Crypto table |
| `tests/test_economy.py` | Create | criteria above |
| `tests/test_crypto.py`, `tests/test_publishers.py`, `tests/test_signals_golden.py` | Modify | DeFi and market tests removed; golden harness stubs the economy step |
| `tests/test_financial.py` | Delete | fetcher removed |

### Key Decisions

- **Public-domain government sources, no key:** FRED's terms bar storing or archiving its content
  and the page is committed to a public branch daily; its S&P 500, VIX and Bitcoin series need their
  owners' permission. Treasury, the Fed, EIA and BLS publish public-domain data without a key.
- **Templates, not a model:** the read is chosen from computed directions, so it cannot contradict
  a sign, and the run adds no generate calls.
- **Points for yields, percent for prices:** a yield's change in percent misleads.
- **Derived 12-month CPI change stored at fetch time:** the 400-day retention is too short to keep
  the year-earlier index month. A month whose year-earlier value BLS lacks (October 2025, `-`) has no
  12-month figure.
- **Direction first:** arrow and word, never colour alone.

## Feature: art-of-the-day

**Branch:** `feature/art-of-the-day`
**Depends on:** none
**Status:** Merged (#150)
**Requires:** both

### Goal

Replace art-news listings with one public-domain artwork chosen to resonate with a theme drawn from the day's news, with a short note on why. This is meant as the page's most shareable piece.

### Acceptance Criteria

- [x] **Theme call:** after the sections are written, one Claude call reads the day's written section and story texts (marked as data) and returns `theme` (a general human idea or feeling, at most 8 words), `why` (at most 40 words) and 3–5 `search_terms` (objects, scenes, gestures, weather). The prompt forbids themes about a named victim, a specific death or tragedy, or a political side. The reply is parsed strictly, and the theme is checked in code too: at most 8 words, no digits, no name of a person from today's extractions. A failing theme means no theme. A stub-client test checks the prompt carries these rules.
- [x] **Museum search:** the Art Institute of Chicago API (text match required with an Elasticsearch `bool`/`must`, low scores dropped) and The Met Collection API (`/v1.1/search`, since `/v1/search` answers 410; each object's own `isPublicDomain` checked) are searched for each term, no keys. Only public-domain works with an image qualify; at most 8 candidates, from at least 2 terms when possible, no artist twice. At most 30 requests and 60 s a run. Works shown in the last 60 days are skipped (`artworks` gains `museum`, `object_id`, `shown_on` and `details`, upgraded in place). The same date and replies give the same candidates.
- [x] **Hosting:** the chosen image is downloaded at build (https, the two museums' image hosts only, also after redirects, at most 15 MB; JPEG, PNG or WebP up to 50 megapixels), re-encoded as a metadata-free JPEG within `ART_MAX_EDGE` (1200 px) and `ART_MAX_KB` (200), lowering quality then size, and written as `data/output/art-<sha256[:12]>.jpg` (older ones removed). `scripts/deploy-dashboard.sh` copies only the art file the page references and removes other art files from the deploy tree. No hotlinking. On failure the next candidate is tried, at most 3.
- [x] **Note call:** a second Claude call, given the theme and the candidates' metadata (id, title, artist, date, medium, tags), returns `{id, note}`: the id must be a candidate's, the note 2–3 sentences and at most 70 words, every number and name grounded in the metadata or the theme. A failed note is dropped and the picked work is shown with the theme. At most 2 calls a day, each after the spend-cap check, no retries; a same-day re-run reuses the stored work with no calls.
- [x] **Render:** one art block replaces "Daily Art" on the page and in the terminal: the image (hosted file only, alt text, width and height, lazy loading), title, artist, date, museum credit linking to the https object page, the theme and the note, all escaped.
- [x] **Fallback:** without Claude (local writer, no key, cap reached, no valid theme) a date-seeded public-domain Met work from the general and ceramics searches, with no theme or note. If a museum API fails or nothing qualifies, the block is omitted, exit 0. Any exception is logged and the page is built without art. `last_run.json` gets `art: {status, museum, calls, reason}` (`themed`, `plain`, `none`); three `none` runs in a row log one ERROR.
- [x] **Art news retired:** section `art` gets `into = "reading"`: after extraction its articles join the Reading pool instead of forming a section. Art-category feeds move from the `reader` lane to `reading`, their `signals` lane unchanged. Art is not a section, a story or a headline group, and the extraction prompt and schema are byte-identical (tested).
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/art/theme.py` | Create | theme and pick-and-note prompts, strict parsing, theme and note checks |
| `src/art/daily.py` | Create | the day's flow: calls, cap, candidates, image, fallback, reuse, `none` streak |
| `src/art/image.py` | Create | checked download, re-encode under the caps, `art-<hash>.jpg` |
| `src/fetchers/art.py` | Modify | Met v1.1 and AIC searches, public-domain filter, candidates, request budget, plain pick |
| `src/db.py` | Modify | `artworks` columns (in-place upgrade), art block storage, 60-day keys, meta helpers |
| `src/config.py` | Modify | `ART_ENABLED`, `ART_MAX_EDGE`, `ART_MAX_KB` |
| `src/main.py`, `src/cli.py` | Modify | art stage after the briefing, `last_run.json`; CLI renders routed articles and today's art |
| `templates/dashboard.html` + `src/publishers/html.py`, `src/publishers/terminal.py` | Modify | art block |
| `src/processors/lanes.py`, `config/sections.toml`, `config/feed_lanes.toml` | Modify | `into = "reading"`; art feeds to the `reading` lane |
| `scripts/deploy-dashboard.sh` | Modify | publish only the referenced art file |
| `requirements.txt` | Modify | Pillow (CI and the Dockerfile install from it) |
| `tests/test_art.py` | Modify | stub museums and Claude, real Pillow and render, deploy against a local bare repo |

### Notes

Music, video and poetry pairings go to FEATURE-REQUESTS: embeds bring in third-party trackers, so they'd be link-only at most. Network use is outbound HTTPS to the two museum APIs and their image hosts, with no credentials.

## Feature: visual-v2

**Branch:** `feature/visual-v2`
**Depends on:** section-polish, story-threads, reading-section, economy-glance, art-of-the-day
**Status:** Merged (#157)
**Requires:** both

### Goal

A V2 design: an editorial reading experience on a phone, built for the new structure, with no third-party requests.

### Acceptance Criteria

- [x] **Server-rendered:** sections, stories, source lists and reading times are rendered in Jinja (`templates/partials/`), so the whole brief reads without JS. The script only adds the follow-up actions, inline citations, remembered open/closed state, the current section in the bar and the viewer's local time. Old stored briefings (segments without `cited_text`, or only the plain briefing text) still render.
- [x] **Typography:** one reading column of about 68 characters. Body text in Brief Serif, a Latin subset of Source Serif 4 (SIL OFL; regular, semibold, italic as WOFF2, 86 KB together, renamed because the licence reserves the name "Source"), at 18 px with 1.6 line height; system sans for headings and labels. Light and dark themes via `prefers-color-scheme`, every colour a CSS variable, one accent colour, thin rules, no card grid.
- [x] **Masthead:** title, the edition date, and a one-line summary built in code: the first sentence of the lead section's first paragraph, at most 25 words, or nothing. The generated time is a `<time datetime>` in UTC, shown in the viewer's own time zone by script.
- [x] **Section bar:** sticky, scrolls sideways inside itself, 44 px targets with reading times ("Crypto · 1 min"); the current section is marked by script; anchors land below the bar. Each section is a `<details open>` with its heading in `<summary>`; open/closed state is remembered per section name in localStorage inside try/catch.
- [x] **Order:** masthead → Economy at a glance → news sections in their stored order (stories first in each) → Dates ahead → For the stack → Reading → Art of the day → Sports (collapsed) → Headlines → crypto prices, service health and footer. Empty blocks vanish, also from the section bar.
- [x] **Story block:** a left accent rule, a "Day N" badge, a collapsed "The story so far", then today's update.
- [x] **Citations:** superscripts are links to the source in the section's list (they work without JS). With JS, a tap shows title, outlet and domain inline under the paragraph; a second tap or Escape closes it. A 24 px tap area without changing the line height. Source lists are collapsed by the script (open without it, so the links land).
- [x] **Follow-up actions:** every section and story has Elaborate, Research… and Further reading, sending the same request as before (`{action, article_ids, articles_by_id, question?}` with the page token, to `/api/research` or `RESEARCH_URL`).
- [x] **Economy strip:** compact cards that scroll sideways on a phone, each with label, value, arrow plus word, change and sparkline; the read sits below. Direction is never shown by colour alone.
- [x] **Self-contained:** a test parses the fixture-built HTML and finds no external URL in any `src`, stylesheet, font or script reference (links in `<a href>` are fine). A `Content-Security-Policy` meta tag allows only the hashed inline script and style, same-origin fonts and images, and `connect-src 'self'` plus the research URL's origin when it is absolute.
- [x] **Contrast:** a test checks every text and background pair from the CSS variables at 4.5:1 or better in light, dark and print.
- [x] **Robust:** long words and URLs wrap; no sideways scroll at 320 px; text can be enlarged to 200%; `prefers-reduced-motion` respected; visible focus; printing opens every section.
- [x] **Weight:** page, fonts and art together within `PAGE_MAX_KB` (default 1024); over it, a warning is logged. The deploy script copies the fonts beside the page only when they changed.
- [x] [HUMAN] the operator reviews the live page on a phone in both themes
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `templates/dashboard.html` | Modify | page shell: CSP, masthead, section bar, blocks, diagnostics, footer |
| `templates/partials/` (`block`, `news`, `body`, `economy`, `dates`, `stack`, `reading`, `art`, `headlines`) | Create | one partial per block; `body` renders paragraphs, citations and the source list |
| `templates/page.css`, `templates/page.js` | Create | V2 styles and theme variables; the enhancing script (inlined, hashed in the CSP) |
| `templates/fonts/` | Create | Brief Serif WOFF2 files, `OFL.txt`, `README.md` (how they were built) |
| `src/publishers/page.py` | Create | news grouping, ids, masthead line, reading times, CSP, font sync, page weight |
| `src/publishers/html.py` | Modify | blocks in order, rendered by the partials; fonts and weight check on write |
| `src/config.py`, `src/main.py`, `src/cli.py`, `env.example` | Modify | `PAGE_MAX_KB`, `RESEARCH_URL` |
| `scripts/deploy-dashboard.sh` | Modify | copy referenced fonts and licence when changed; replace `functions/` instead of nesting it |
| `tests/test_page_v2.py` | Create | the criteria on a full and an empty fixture edition |
| existing page tests | Modify | markup that changed on purpose (server-rendered sections, "Crypto prices", category `<h3>`s) |

### Key Decisions

- **No third-party requests:** fonts and images are self-hosted because the page is meant to be shared, and visitors shouldn't be tracked.
- **`<details>` for collapsing:** it works without JS and is accessible by default.
- **Renamed font:** a subset is a modified font, and the OFL forbids a modified version to use the Reserved Font Name "Source", so the files and the CSS family are "Brief Serif".
- **Headlines block:** the per-category article lists stay, as one "Headlines" block with the categories as sub-headings, after the written sections.

## Feature: teaser-gate

**Branch:** `feature/teaser-gate`
**Depends on:** none
**Status:** Merged (#130)
**Requires:** ai

### Goal

An article whose page didn't fetch, or came back as little more than its feed teaser, is never used as a source for written, cited prose.

### Acceptance Criteria

- [ ] **Marking teaser-only:** an article is marked `teaser_only` when its fetch failed or its extracted body has fewer than `MIN_BODY_WORDS` words (config, default 150).
- [ ] **Excluded from writing:** teaser-only articles are excluded from section summaries, story updates, citations and Reading.
  - Test: a fixture run with one teaser-only article produces no sentence citing it.
  - Test: a stub Claude client records that the teaser was never in its input.
- [ ] **Headline list:** teaser-only articles render in an "Also in the headlines" list at the end of their section, showing title, source and link only, with no generated text. Turned off by a config flag (the test covers both settings).
- [ ] **One report:** `audit-sources` gains a per-feed `Teaser%` column (share of the window's stored articles marked `teaser_only`) in its table and its `data/source-audit-*.json`, so a feed that persistently fails to fetch shows up in the existing audit without a second report. The test runs `audit-sources` against a fixture database and reads both outputs.
- [ ] `signals-golden-test` passes unchanged
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/extractor.py`, `src/main.py`, `src/db.py` | Modify | record fetch outcome and body length; reuse the existing `extraction_failed` column and add `teaser_only` beside it |
| `src/processors/freshness.py` (the pre-writing gate from `freshness-gate`) | Modify | `teaser_only` filter before writing, beside the freshness filter |
| `templates/dashboard.html`, `src/publishers/html.py` | Modify | "Also in the headlines" list |
| `src/processors/source_audit.py`, `src/cli.py` | Modify | `Teaser%` column from the stored `teaser_only` flags |
| `tests/test_teaser_gate.py` | Create | criteria above |

### Key Decisions

- **Headlines, not summaries:** a teaser-only item is shown as a headline, not summarized. A teaser is too thin to cite, but the headline still tells the reader the story exists.

## Feature: qualifier-fidelity

**Branch:** `feature/qualifier-fidelity`
**Depends on:** none
**Status:** Merged (#151)
**Requires:** both

### Goal

Numbers keep their conditions (pending, already paid, estimated, proposed, if approved, per year) from extraction through to the written sentence.

### Acceptance Criteria

- [x] **Extraction field:** `qualified_numbers`, at most 5 `{number, qualifier}` items after `claims` and before `section`: the number as written, and the article's own phrase (at most 8 words) that changes what it means. One prompt rule with one fictional example; `[]` when no number has one. Required of the model like every field but `ticker_sentiment`; `numbers` and `PARSE_REQUIRED` are unchanged.
  - Parsing never fails on it: a malformed item is dropped, a malformed field becomes `[]`, and an item is kept only if its number and its qualifier both occur in the article text (case, whitespace and quote style ignored). Posts have none; stored extractions without the field load as `[]`.
- [x] **Writer rule:** the Claude section, story and local briefing prompts say to keep a number's condition with it in the same sentence, or leave the number out. `article_lines` adds a "Conditions:" list ("- $14,400: already paid") and `_briefing_text` adds "Conditions: $14,400: already paid." for the local writer, so `grounding_text` covers both.
- [x] **Validator check:** a sentence fails when it uses a qualified number (matched with its unit; plain years and unit-less numbers below 100 skipped) of an article it cites, shares no content word with the qualifier, and uses no word of the qualifier's family (`config/qualifier-families.toml`). It passes when the same number is given without the condition in another cited article or in the same article's `what_happened`.
  - Fixture: "reimbursed $14,400" with a qualifier "already paid" is dropped; "reimbursed the $14,400 she had already paid" is kept.
  - A number with no qualified entry is unaffected.
  - Runs per chunk in `check_section` (sections and stories) and per sentence in `validate_briefing` (local briefing and section fallback). Reason `qualifier` in `WriterRun.dropped`, `last_run.json` and the "dropped a chunk" log line, with the number and the condition. `QUALIFIER_CHECK` = `enforce` (default), `warn` or `off`.
- [x] **Measurement:** `morning-brief bakeoff --qualifiers [--model M]` runs the real extraction on the ten synthetic fixture articles and prints the qualifier-capture score (the share of articles whose planted qualifiers all survive extraction) and precision (the share of returned qualifiers that were planted).
  - It reports both next to a **control arm** that returns each article's own sentences as its qualifiers, scored by the same function, so a high score can't come from echoing the source (see the tech radar entry "Background shortcuts in benchmark scores"). Each fixture article also has at least 3 plain numbers with no condition.
  - Running the bakeoff CLI on the fixtures prints both arms, exit 0.
- [x] [HUMAN] review one live edition for numbers that lost their conditions
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/schema.py` | Modify | `qualified_numbers` field, parse-time cleaning |
| `src/summarizers/local.py` | Modify | extraction prompt rule; local briefing rule, "Conditions", local check |
| `src/summarizers/claude_writer.py`, `src/stories/writer.py` | Modify | prompt rule, "Conditions" lines, chunk check and drop reason |
| `src/summarizers/writer.py` | Modify | per-section drop stats include new reasons |
| `src/validators/qualifiers.py` | Create | number/qualifier check |
| `config/qualifier-families.toml` | Create | qualifier families: the closed list of conditions that count |
| `src/validators/grounding.py`, `src/config.py` | Modify | `QUALIFIER_CHECK` |
| `src/db.py` | Modify | load stored `qualified_numbers` |
| `src/summarizers/bakeoff.py`, `src/cli.py` | Modify | `bakeoff --qualifiers`: capture, precision, control arm |
| `tests/test_qualifiers.py` | Create | the criteria |
| `tests/fixtures/v2/qualifiers/` | Create | ten synthetic articles with planted qualifiers |
| `tests/test_art.py`, `tests/fixtures/section_polish_bodies.json` | Modify | pinned prompt/schema hashes and request bodies, updated on purpose |
| `README.md` | Modify | `QUALIFIER_CHECK`, `bakeoff --qualifiers` |

### Key Decisions

- **A closed list of conditions.** On 68 live articles the local model returned 138 "qualifiers", nearly all plain descriptions ("light years away", "of the vote"). Only phrases that use a family trigger, next to their number, are kept.
- **Drop, don't fix:** the validator drops a qualifier-less sentence rather than trying to repair it. That's cheap, and a missing sentence is better than a misleading one.
- **Measure the model:** qualifier capture depends on the model's behavior, so it's tracked as a bakeoff score rather than asserted as a pass/fail unit test.

## Feature: audit-quiet-verdict

**Branch:** `feature/audit-quiet-verdict`
**Depends on:** none
**Status:** Merged (#131)
**Requires:** ai

### Goal

Stop `source-audit` from calling a healthy but low-volume feed "failing".

### Acceptance Criteria

- [ ] A feed with zero items in the window, zero fetch errors, and at least one successful feed fetch in the window gets the verdict `quiet`. Its row also shows the date of the newest item ever seen, or `never`.
- [ ] Any fetch error still yields `failing`, as today. A feed with zero items whose fetches all errored is `failing`, not `quiet`.
- [ ] Fixtures: a stub feed that answers 200 with no new items gets `quiet`. A stub that answers 500 gets `failing`. Running `morning-brief audit-sources --days 7` against them exits 0 and prints both verdicts.
- [ ] The JSON output (`data/source-audit-<date>.json`) carries the new verdict and the newest-item date.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/source_audit.py` | Modify | `quiet` verdict, newest-item date |
| `tests/test_source_audit.py` | Modify | The criteria above |

## Feature: fetch-probe

**Branch:** `feature/fetch-probe`
**Depends on:** none
**Status:** Superseded by #125 (2026-11-30): the probe was run in session with these variants plus Accept, Accept-Encoding and redirects. Cause: NPR stalls any request whose User-Agent contains an email address. The table is in the #125 PR body and the private Source Audit artifact. A generic probe command is kept in FEATURE-REQUESTS.
**Requires:** both

### Goal

Find out why the pipeline's HTTP client times out on some article pages that curl fetches fine.

### Acceptance Criteria

- [ ] `morning-brief fetch-probe URL` fetches the URL once for each variant below, using the pipeline's own client, and prints one row per variant: HTTP status, protocol version, elapsed time, bytes received, and timeout or error.
  - the pipeline's current headers
  - current headers without the contact header
  - a plain User-Agent naming the tool, with no contact header
  - HTTP/1.1 forced
  - HTTP/2 enabled
- [ ] Each variant uses `PROBE_TIMEOUT_SECONDS` (default 30). The command exits 0 when it finishes, even if every variant times out. It exits non-zero only for a bad URL or a bad argument.
- [ ] Against the local stub server, the recorded requests show each variant's headers and protocol exactly as described.
- [ ] The probe is read-only: no database writes, and nothing published.
- [x] [HUMAN] The PM runs the probe on hub against two NPR article URLs taken from a current NPR feed, and records the table in the Source Audit artifact (private), not in the repo.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/fetchers/probe.py` *(confirm)* | Create | Variants and the table |
| `src/cli.py` *(confirm)* | Modify | `fetch-probe` command |
| `tests/test_fetch_probe.py` | Create | Stub server and the criteria above |

## Feature: feed-fetch-options

**Branch:** `feature/feed-fetch-options`
**Depends on:** fetch-probe
**Status:** Superseded by #125 (2026-11-30): the fix is global and honest (the contact email moves to the From header for every feed; EDGAR keeps it in the User-Agent per SEC policy), so no per-feed options are needed. NPR Politics is back in the reader since v0.6.1. Kept in FEATURE-REQUESTS in case a future site needs a per-feed setting.
**Requires:** both

### Goal

Let a single feed use the fetch settings the probe showed working, without changing any other feed.

### Acceptance Criteria

- [ ] Feed config accepts an optional `fetch` table with three keys:
  - `send_contact` (bool, default true)
  - `user_agent` (`default` or `plain`)
  - `http_version` (`default`, `1.1` or `2`)
- [ ] The settings apply to both the feed fetch and its article page fetches. They work the same in committed config and in the overlay.
- [ ] Against the stub server, a feed with no `fetch` table sends exactly today's request. A feed with each option set sends the matching headers or protocol.
- [ ] Unknown keys or values in `fetch` fail config loading with a clear error naming the feed.
- [x] [HUMAN] If the probe found a working variant, the PM sets it on the NPR feeds and moves NPR Politics back to the reader lane. The next `audit-sources` run shows NPR as `ok`. If no variant worked, the PM marks this criterion "not applicable" and the open-question default applies.
- [ ] All tests pass
- [ ] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/config.py` | Modify | `fetch` table, validation |
| `src/fetchers/` *(confirm)* | Modify | Apply per-feed options |
| `tests/test_feed_fetch_options.py` | Create | The criteria above |

### Key Decisions

- Options are per feed, not global: one site's quirks shouldn't change how every other site sees the tool.
- The options are a short fixed list instead of free-form headers, so every request change stays reviewable.

## Notes: brief-v2 PM review (2026-11-29)

- **Paths mapped** from the plan's proposed `morning_brief/...` layout to the repo's `src/...` modules; new modules sit beside their peers.
- **`section-polish` stays.** It covers titles, interest ordering, the token budget and also-covered links, not page design, so `visual-v2` depends on it rather than replacing it. Whichever of `section-polish` and `topic-routing` lands second folds its section config into the other's file.
- **TVL removal is one function**, not a file: `src/fetchers/crypto.py` also fetches CoinGecko prices and gas.
- **Art already exists:** `src/fetchers/art.py` picks a date-seeded Met artwork today. `art-of-the-day` extends it instead of adding a second museum client.

## Feature: section-merge

**Branch:** `fix/section-merge`
**Depends on:** none
**Status:** Merged (#134)
**Requires:** ai

### Goal

One page section per reader section. An operator overlay category like "US Politics (factual, non-opinion)" rendered as its own section next to "US Politics", so the same stories appeared twice with contradictory framing (2026-12-02 edition). The header counted 8 categories while 7 sections rendered.

### Acceptance Criteria

- [x] The writer groups articles by their routed reader section id (`config/sections.toml`), never by the raw feed category. Fixture: feeds with categories "US Politics" and "US Politics (factual, non-opinion)" produce one "US Politics" section citing both.
- [x] Cross-section dedupe: an article (or a `duplicate_of` group) is cited in at most one section, its routed one. Fixture: one article routed to software-dev and also present in crypto's input appears only under software-dev.
- [x] The dashboard header counts rendered sections, not article categories.
- [x] The signals golden test passes unchanged.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/writer.py` | Modify | group by section id, cross-section dedupe |
| `src/publishers/html.py`, `templates/dashboard.html` | Modify | header count |
| `tests/test_section_merge.py` | Create | criteria above |

## Feature: fallback-quality-gate

**Branch:** `feature/fallback-quality-gate`
**Depends on:** none
**Status:** Merged (#135)
**Requires:** ai

### Goal

A section written by the local fallback meets the same bar as a Claude section, or says plainly that it doesn't. On 2026-12-02, 5 of 7 sections fell back. Nearly every factual error the operator found was in those sections: sentences cut off before their citation, a paragraph opening on "This format…" after its lead sentence was dropped, the same story told three times, and filler summary sentences.

### Acceptance Criteria

- [x] **Truncation:** a sentence that does not end in terminal punctuation before its citation markers is dropped on both writer paths. Fixtures: "noting that he himself had 1,2" and "The Declaration of Independence cited 5,6".
- [x] **Dangling opener:** a paragraph whose first sentence opens with a demonstrative referring back ("This format", "These events", "This situation") is dropped when the sentence before it was dropped or there is none.
- [x] **Repeats:** within one section, a sentence whose content words overlap ≥ 70% with an earlier sentence is dropped (fixture: the same procurement story told three times).
- [x] **Filler:** the banned-filler list gains the summary-sentence patterns "These … highlight/indicate/underscore …", "… will be watching …" and "… a sustained focus on …". Fixtures from the 2026-12-02 edition.
- [x] **Banner:** a section written by the local fallback renders a visible "Local draft: not checked by the section writer" note.
- [x] **Alert:** when 3 or more sections fall back in one run, the pipeline sends one high-priority notification through the existing notifier, with the count and the main drop reasons.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/validators/rules.py` | Modify | truncation, dangling opener, repeats |
| `config/banned-phrases.txt` (or the existing filler list) | Modify | summary-sentence patterns |
| `src/summarizers/writer.py`, `templates/dashboard.html` | Modify | banner, fallback count, alert |
| `tests/test_fallback_quality.py` | Create | criteria above |

## Feature: relative-time-gate

**Branch:** `feature/relative-time-gate`
**Depends on:** none
**Status:** Merged (#136)
**Requires:** ai

### Goal

"Today", "tomorrow" and "will" mean the day the brief is read. On 2026-12-02, a pre-vote article produced "Democrats will meet today" for a vote held on 12-01, and a hearing that had already happened was listed as "Tomorrow's focus". Items from 11-03 and 11-24 also got past `freshness-gate` (4 days).

### Acceptance Criteria

- [x] For each fact, the writer input states the event date relative to the brief date ("yesterday, 2026-12-01", "on 2026-11-03"), never the article's own "today".
- [x] Validator (both paths): a sentence that uses "today", "tonight", "tomorrow", "will", "is scheduled to" or "ahead of" for a fact whose `event_date` is before the brief date is dropped. Fixture: the 12-01 caucus vote reported on 12-02.
- [x] Facts with no `event_date` are counted in run metadata and logged once per run with the article ids. Fixture: an article published 12-01 about the 11-03 vote yields `event_date` 2026-11-03 and is dropped by `freshness-gate`.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/summarizers/claude_writer.py`, `src/summarizers/local.py` | Modify | relative event dates in the writer input |
| `src/validators/rules.py` | Modify | tense check |
| `src/processors/freshness.py` | Modify | missing `event_date` reporting |
| `tests/test_relative_time.py` | Create | criteria above |

## Feature: non-news-filter

**Branch:** `feature/non-news-filter`
**Depends on:** none
**Status:** Merged (#137)
**Requires:** ai

### Goal

News sections carry news. On 2026-12-02, Art carried a membership-discount ad, US Politics stitched a history essay into the news, and Crypto carried AI-lab and government-breach stories.

### Acceptance Criteria

- [x] Extraction records `kind`: one of `news`, `promo`, `opinion`, `essay`. `promo` is routed to `drop`. `opinion` and `essay` are left out of the news sections (`us-politics`, `florida-politics`, `world-news`) and kept, labelled, only where `config/sections.toml` allows them.
- [x] Routing fixtures: an AI-lab model release routes to `software-dev`, not `crypto`, whatever the feed's category; a membership discount routes to `drop`.
- [x] The signals golden test passes unchanged.
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/extractor.py` (prompt), `src/processors/lanes.py` | Modify | `kind` and routing |
| `config/sections.toml` | Modify | which sections allow opinion or essay |
| `tests/test_non_news_filter.py` | Create | criteria above |

## Feature: dates-ahead-scan

**Branch:** `feature/dates-ahead-scan`
**Depends on:** dates-ahead
**Status:** Merged (#168)
**Requires:** ai

### Goal

Make "Dates ahead" find upcoming dates. On 2026-12-10 it showed nothing although the news named several: the local model returns the article's published date as `event_date` even when the article is about something coming up (the Women's World Cup draw "on Friday" came back as the publication day), and it skips optional schema fields, so a prompt change is not a reliable fix. Instead, find upcoming dates in code from the sentences the extraction already wrote, and keep the existing confirmation and table logic.

### Acceptance Criteria

- [x] For each qualifying extraction (same lane, section, kind and roundup rules as `dates-ahead`), scan the `what_happened` and `details` sentences saved after the validator for an upcoming date: an explicit day and month ("Dec. 11", "December 11", "11 December"), or a weekday ("on Friday", "by Friday", "Friday's deadline") resolved forward from the article's published date to the next such day within 7 days
- [x] A weekday counts only when the sentence is about the future: a future or scheduled verb form ("will", "is set to", "is scheduled", "is expected to", "faces", "deadline", "unless") and no past-tense marker ("last Friday", "on Friday said", "was held"). Tests cover both sides with synthetic sentences
- [x] The resolved date must be after the run date (UTC) and within `DATES_AHEAD_DAYS`; explicit dates still have to be confirmed in the article text as today (`confirms`). A weekday date is confirmed when the weekday word is in the article text
- [x] The scan is used alongside the model's `event_date` (either source may qualify an entry); the entry text is the sentence that named the date, cut as today
- [x] Never fatal, no model calls (the stub's call count is unchanged), the signals golden test passes unchanged
- [x] Real data, in session before merge: run the scan over the 2026-12-10 extractions on hub (77 articles; read-only copy of the database). It lists the hemp-product ban and the government funding deadline (both Friday 2026-12-11) and the Women's World Cup draw (Friday), and nothing dated in the past. Record the list in the PR
- [ ] [HUMAN] After the release: the operator reads one live "Dates ahead" list and confirms the entries are real upcoming events
- [x] All tests pass
- [x] Lint clean

### Files to Create or Modify

| File | Action | Purpose |
|------|--------|---------|
| `src/processors/dates_ahead.py` | Modify | Sentence scan (`scan_sentences`): explicit dates, forward-resolved weekdays, future/past gate; earliest date per article; read-only debug entry point (`python -m src.processors.dates_ahead --db PATH --today YYYY-MM-DD`) |
| `tests/test_dates_ahead.py` | Modify | Scan cases (explicit, weekday future and past, window, year roll, both sources) and the debug helper |

### Notes

Requested by the operator on 2026-12-10 after reviewing the first v0.7.0 brief. Supervised because the acceptance needs a run over real extractions on hub.
