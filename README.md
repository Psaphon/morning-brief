# Morning Brief

Automated morning news and intelligence dashboard. Pulls news from RSS feeds and free APIs, summarizes with a local LLM, and publishes a mobile-friendly dashboard you can read over coffee.

## Features

- **News aggregation** — RSS feeds across 7 categories (US politics, Florida, world, crypto, dev/AI, art)
- **Economy at a glance** — Treasury yields, the dollar, gasoline, inflation and unemployment from public U.S. government data (no keys), with a plain-language read built in code
- **LLM summarization** — Per-article summaries via a local model (gemma4:e4b by default, via Ollama)
- **Endpoint monitoring** — Health checks for your deployed projects
- **Art of the day** — One public-domain artwork from The Met or the Art Institute of Chicago, themed on the day's news, hosted with the page
- **Multiple outputs** — Mobile-friendly HTML dashboard, Rich terminal UI, email (future)
- **Deployment** — Cloudflare Pages with Cloudflare Access authentication

## Quick Start

```bash
# Local development
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # edit with your API keys

# Run the pipeline
python -m src.main

# Terminal dashboard
python -m src.cli
```

## Docker

```bash
docker compose up --build
```

## Configuration

Copy `.env.example` to `.env` and fill in your values. See `CLAUDE.md` for full configuration reference.

**On hub** the scheduled pipeline runs from `~/.local/share/morning-brief-pipeline` (set up by
`scripts/install-user-units.sh`). Its `.env` holds one secret, `DASHBOARD_HMAC_KEY` (a copy lives on
the SECRETS USB), plus three plain settings to recreate after a rebuild:

| Setting | Value on hub |
|---|---|
| `OLLAMA_HOST` | `http://100.124.149.0:11435` (hub-only TCP route to Ollama for containers) |
| `OLLAMA_MODEL` | the model pulled on hub (see `scripts/pull-model.sh`) |
| `DEPLOY_ENABLED` | `true` (the unit publishes the dashboard from the host) |

Signals for atrade are on by default (`SIGNALS_ENABLED`, set in `docker-compose.yml`) and land in
`data/signals/`. The last run's full output is `~/.local/state/morning-brief-last-run.log`.

Each signal record (contract 1.2.0) also has an optional `direction`: the mean of a per-ticker
news sentiment (-1 bad, 0 neutral, +1 good for that company) over the contributing articles, with
`direction_n` counting them. It comes from the existing extraction call (no extra model call), so
it is sparse: only signal articles that were extracted this run contribute, and the rest give
`direction: null`, `direction_n: 0`. Signals are written after extraction for that reason. `score`
is unchanged.

### Claude section writer (optional)

By default (`SUMMARY_WRITER=local`) the briefing is one local-model call, as before. With
`SUMMARY_WRITER=claude` each reader section gets one Claude Messages API call. The request holds
extractions only (id, title, source, `what_happened`, `details`): no full text and no URLs. The reply
is split at `[[id]]` citations and every chunk is checked in code against the articles it cites;
chunks with no citation, an unknown id or an ungrounded number or name are dropped. A section that
loses more than `WRITER_MAX_DROP_SHARE` of its chunks, errors or times out is written by the local
model instead, and is marked `"writer": "local fallback"` in the segment map (`cited_text` keeps the
markers for the page).

| Setting | Default |
|---|---|
| `SUMMARY_WRITER` | `local` (`local` or `claude`; anything else means `local`, with a warning) |
| `WRITER_MODEL` | `claude-sonnet-5-5` |
| `WRITER_API_URL` | `https://api.anthropic.com/v1/messages` |
| `WRITER_MIN_WORDS` / `WRITER_MAX_WORDS` | `250` / `450` per section |
| `WRITER_MAX_DROP_SHARE` | `0.3` |
| `WRITER_TIMEOUT_S` | `120` |
| `WRITER_MONTHLY_CAP_USD` | `10` |
| `WRITER_PRICE_IN_PER_MTOK` / `WRITER_PRICE_OUT_PER_MTOK` | unset: with either unset the writer logs one warning and runs local |
| `WRITER_MAX_INPUT_TOKENS` | `12000` estimated input tokens per Claude section or story request (see below) |

Token budget: before sending, every writer request that carries article text (Claude section,
story, local section fallback, the whole-brief local call and `bakeoff`) estimates its whole input
(system text, instructions and articles) at `CHARS_PER_TOKEN` characters a token. Claude requests
may use `WRITER_MAX_INPUT_TOKENS`; local ones `BRIEFING_NUM_CTX` minus their output allowance;
`bakeoff` the smaller of the two, so every model sees the same articles. Over the budget, the
lowest-interest articles (ties: the last in today's order) leave that request until it fits, keeping
at least one; a single article that is still too big has its details, then its summary, cut at a
sentence end. One warning names the request and the count. Left-out articles stay on the page and
in the headline list, are not used to validate that reply, and a story's go back to its section.
The default is well above a normal day's largest section, so normally nothing changes.

Set these in the optional host-only file `~/.config/morning-brief/writer.env` (compose reads it after `.env`, like `contact.env`; never in git). Without it the brief keeps the local writer.

**The API key is never in `.env` or the environment.** It is read from the file
`$CREDENTIALS_DIRECTORY/anthropic_api_key` (systemd `LoadCredential=`). If the variable, file or its
content is missing the run uses the local writer and logs one line naming the credential, never its
value. `scripts/run-pipeline.sh` adds `docker-compose.credentials.yml` (a read-only mount at
`/run/credentials`) only when that file exists on the host.

The host side lives in the hub repo: a system unit loads the key from the host's secrets store and
copies it to a user-readable tmpfs directory, and a `morning-brief.service` drop-in points
`CREDENTIALS_DIRECTORY` at it. Without that drop-in the brief keeps the local writer.

Spend guard: each call's tokens are priced from the settings above and stored in the `api_usage`
table. When the UTC month-to-date total reaches `WRITER_MONTHLY_CAP_USD`, the remaining sections use
the local writer until the month rolls over. The run logs one warning and puts
`"alerts": ["writer spend cap reached YYYY-MM"]` in `data/last_run.json` the first time that month;
`scripts/health-check.sh` forwards each alert once through `/usr/local/sbin/hub-alert` (skipped if
it is not executable). With the writer on, `last_run.json` also has a `writer` block (sections,
claude, fallback, dropped by reason, tokens, cost).

The old whole-brief path keyed by `ANTHROPIC_API_KEY` in the environment was removed.

### Number conditions

Extraction lists up to five `qualified_numbers`: a figure and the article's own short phrase
that changes what it means ("$14,400: already paid", "$5 million: proposed"). An item is kept
only if both its number and its phrase occur in the article. The writers see them as a
"Conditions" list and are told to keep a number's condition in the same sentence or leave the
number out. A written sentence that uses such a number from an article it cites, with no shared
word and no word from the qualifier's family (`config/qualifier-families.toml`), fails the
check, unless another cited article (or the same article's summary) gives the number without
the condition. Claude chunks are dropped and counted as `qualifier` in the `writer.dropped`
block of `last_run.json`; local briefing sentences are dropped and logged.

| Setting | Default |
|---|---|
| `QUALIFIER_CHECK` | `enforce` (`enforce` drops, `warn` logs and keeps, `off` skips; anything else means `enforce`). `VALIDATOR_MODE=off` turns it off too |

`morning-brief bakeoff --qualifiers [--model MODEL]` runs the real extraction on the ten synthetic
articles in `tests/fixtures/v2/qualifiers/` and prints the qualifier capture (articles whose
planted qualifiers all came back) and precision (returned items that were planted), next to a
control arm that returns each article's own sentences.

### Story threads

Multi-week stories (a trial, a strike, a bill) become persistent threads stored in the `stories`
and `story_items` tables, outside the 2-day article retention. Extraction adds
3–6 `topic_keys` naming the story itself. An article is compared with
a known story when they share two keys, or one specific phrase, and joins it if the local model
confirms. A new story needs at least two articles from two sources sharing two keys, in a
configured section, and the local model's yes that they report one event still unfolding. Any
Ollama error counts as "no". With `SUMMARY_WRITER=claude` each story with items today
gets one Claude call (a cited `today` update plus a background of at most 120 words, checked so it
cannot drift); the page shows it at the top of its section with a "Day N" badge and a collapsed
"The story so far". A story that is not written (cap, error, failed validation) hands its articles
back to the section summary. With the local writer, matching and the lifecycle still run but no
story block is written. `last_run.json` reports `stories: {active, new, written, fallback}`.

| Setting | Default |
|---|---|
| `STORY_THREADS_ENABLED` | `true` |
| `STORY_SECTIONS` | `world-news,us-politics,crypto` (section ids that may start a story) |
| `STORY_NEW_PER_DAY` | `2` new stories per day |
| `STORY_MAX_CALLS` | `5` Claude story calls per run (pinned first, then most items today) |
| `STORY_DORMANT_DAYS` | `10` days with no item before a story goes dormant |
| `STORY_CLOSE_DAYS` | `60` days dormant before it closes |
| `STORY_MAX_CONFIRMS` | `20` local-model confirm calls per run |

Manage stories with `python -m src.cli stories list [--all]`, `stories close <slug>`,
`stories pin <slug> [--unpin]` and `stories rename <slug> "<title>"` (an unknown slug exits 1). A pinned story never goes
dormant or closes by age; a new match reactivates a dormant story, while a closed one stays closed.

### Sections

`config/sections.toml` is the closed list of reader sections. Each `name` is the key the pipeline
uses (feed categories, routing, stories, stored briefings) and never changes. An optional `title`
is the heading readers see instead (page and terminal), for example `title = "Tech and AI"` for
`Software Dev / DevOps / AI / ML`; without one the name is shown. Titles apply only when
rendering, so models still get the name and briefings stored before a title was set show it too. An
empty or non-string `title` is a config error.

Sections follow the order of `config/sections.toml` (`SECTION_ORDER=fixed`, the default).
With `SECTION_ORDER=interest` they are ordered by the highest interest score
(`MORNING_BRIEF_INTERESTS`) among their articles, counting those written as stories; ties, and
every section when there are no keywords, keep the order they had before. Reading stays in place
either way. The order is fixed when the brief is written, so
the page, the terminal and a same-day re-run agree. In each section's "Sources (N)" list, a source
with duplicate coverage (`duplicate_of`, followed through chains) lists the other outlets as "also
covered by" links.

### Art of the day

One public-domain artwork a day replaces the old art-news section. With the Claude writer
(`SUMMARY_WRITER=claude`, a key and prices set), one call reads the day's written sections and
returns a theme (a general human idea, at most 8 words; never a named victim, a specific tragedy or
a political side) and 3–5 search terms. The Met and the Art Institute of Chicago are searched for
those terms (no keys; at most 30 requests and 60 seconds), keeping only public-domain works with an
image and skipping any work shown in the last 60 days. A second call picks one of up to 8 candidates
and writes a 2–3 sentence note, checked in code so every name and number comes from the work's
metadata or the theme. At most 2 calls a day, each after the monthly spend-cap check; a same-day
re-run reuses the stored work with no calls. Without Claude, or with no usable theme, the page shows a
date-seeded public-domain Met work with no theme or note.

The image is downloaded only from the two museums' image hosts (https, also after redirects),
re-encoded as a metadata-free JPEG within the size caps below, and written as
`data/output/art-<hash>.jpg` next to the page; `scripts/deploy-dashboard.sh` publishes only the
image the page references. The page never loads a museum URL. Art never stops the brief: on any
failure the page is built without it. `last_run.json` reports
`art: {status, museum, calls, reason}` (`themed`, `plain` or `none`), and three `none` runs in a row
log an ERROR.

| Setting | Default |
|---|---|
| `ART_ENABLED` | `true` |
| `ART_MAX_EDGE` | `1200` px, the image's long edge |
| `ART_MAX_KB` | `200` KB per image (the `gh-pages` branch keeps every image in its history) |

Art-news feeds now feed the Reading list (lane `reading`), and articles whose extraction names the
`art` section join the Reading pool (`into = "reading"` in `config/sections.toml`), so art is never
a news section, a story or a headline group.

### Dates ahead

A compact "Dates ahead" list after the written sections, built in code with no model calls. Dates
come from the article's extracted `event_date` and from a scan of the extraction's own sentences:
a day and month, or a weekday ("on Friday", "by Friday") in a sentence about the future, counted
forward from the published date. The earliest date is used when it falls after the run date (UTC)
and within the window, the status is `scheduled` or `ongoing`, it is a news article in a reader
section, and the article text itself names that day and month (a year written with the date must
match), or the weekday for a date scanned from one. Entries are kept in their own table, outside
the 2-day article retention, until
their date passes. Each shows as `Dec 12 — <sentence naming the date, or the title>`, linked to its
source; the same event from a second source is listed as an extra link. `last_run.json` reports
`dates_ahead: {new, shown}`; on any failure the page is built without the list.

| Setting | Default |
|---|---|
| `DATES_AHEAD_DAYS` | `30` days ahead of the run date (`0` turns the list off) |
| `DATES_AHEAD_MAX` | `10` entries shown, nearest first |

### Economy at a glance

An "Economy at a glance" block near the top of the page and terminal: six indicators from public-
domain U.S. government data, fetched without a key, and 2 or 3 plain sentences built in code from
fixed templates (no model call). Treasury yields change in percentage points, the dollar and
gasoline in percent, each over 1 week and 1 month (against the observation nearest 7 and 30 days
earlier, within 4 days). Inflation (the 12-month change of the unadjusted CPI) and unemployment show
their month and the previous month's, and are marked "new" for 3 days after a release. Direction is
shown by arrow and word (up, down, flat, with a flat band per series in `config/economy.toml`),
never by colour alone, with an inline SVG sparkline (no scripts) and a source line. The read leads
with a new release, then the largest move against its band, and says so when the week is quiet; it
gives no advice, forecasts or causes.

| Source | Series | Frequency | Request |
|---|---|---|---|
| U.S. Treasury, daily par yield curve | 2-year and 10-year (`2 Yr`, `10 Yr`) | daily | one CSV per year (two early in January) |
| Federal Reserve Board, H.10 | broad dollar index (`JRXWTFB_N.B`) | daily, published weekly | one CSV, last 40 observations |
| U.S. Energy Information Administration | regular gasoline, U.S. average | weekly | RSS; only the current week, so history builds up in the database |
| U.S. Bureau of Labor Statistics, API v2 | `CUUR0000SA0`, `CUSR0000SA0`, `LNS14000000` | monthly | one per series a day at most (keyless limit: 25 a day) |

Each request is limited to 20 s and 2 MB, https and the same host (redirects included). Parsing is
by column or series name. A failure, a changed format or a value outside the series' range in
`config/economy.toml` drops that series for the day with a warning; its stored value is shown while
it is no older than 10 days (daily), 14 (weekly) or 50 (monthly, from the end of the month).
Observations are kept 400 days in `economy_observations`; the CPI 12-month change is computed when
the index is fetched and stored as `cpi_12m`. With fewer than 2 indicators the block is hidden.
`last_run.json` reports `economy: {shown, failed}`; the block is never fatal. CoinGecko prices and
Etherscan gas, when their keys are set, are shown as a small "Crypto" list.

| Setting | Default |
|---|---|
| `ECONOMY_ENABLED` | `true` (`false` fetches nothing and hides the block) |

### For the stack

A compact "For the stack" block after Dates ahead lists new GitHub releases of the tools the fleet
runs (Ollama, Claude Code, Tailscale, ntfy, Ruff, ComfyUI; edit `config/stack-releases.toml`). Each
repo's `releases.atom` is fetched along with the other feeds (15 s and 2 MB per repo, https to
github.com only; a renamed repo's redirect within github.com is followed). No model calls: each line
shows the name, the newest version (linked), a security mark, one highlight taken from the notes in
code (at most 20 words) and the age. New means published since that repo's last shown release and at
most 3 days old (a repo's first run: the last 24 hours); several new releases become one line with
"+N more". Prerelease tags are skipped, and `major_minor_only = true` skips patch releases. A release
whose notes mention a CVE or GHSA id, a security fix or release, or a vulnerability is marked
security, listed first and never skipped or cut by the cap. Releases are never stored as articles,
so signals, stories, Reading and Dates ahead never see them. What was shown is saved only after the
page is built; a same-day re-run shows the same list. `last_run.json` reports
`releases: {repos, failed, shown, security}`.

| Setting | Default |
|---|---|
| `STACK_RELEASES_FILE` | `config/stack-releases.toml` (`[[repo]]` entries: `repo`, optional `name`, `major_minor_only`) |
| `STACK_RELEASES_MAX` | `8` lines (`0` turns the block off and nothing is fetched) |

The Cloudflare and Ollama blogs are ordinary feeds in `docs/FEEDS.md`, in the `reader` lane only.

### Feed lanes

Each feed has lanes in `config/feed_lanes.toml`: `reader` (briefing and page), `signals` (per-ticker
signals for atrade) and `rnd` (stored only, never shown). A feed with no entry gets
`["reader", "signals"]`. Override or add feeds per host with an overlay file, named by
`MORNING_BRIEF_FEEDS_OVERLAY` (in Docker: `~/.config/morning-brief/feeds-overlay.toml`). It uses the same
shape; an entry replaces that feed's `lanes`, and an entry with `url` and `category` adds a new feed.
A missing overlay file is skipped. See the commented example in `interests.example.toml`.

### Flags for a downstream triage tool

The brief can cast a cheap keyword net for a downstream triage tool; the judging happens there.
The two share one host directory, named by `MORNING_BRIEF_LINK_DIR`:

- `interests/*.toml`: flag files, written by the host and read by the brief (read-only).
- `flags/YYYY-MM-DD.jsonl`: flag records, written by the brief.

`scripts/run-pipeline.sh` adds `docker-compose.link.yml` only when the variable is set and both
subdirectories exist; it mounts just those two at `/app/link`. Otherwise nothing changes.

A flag file reads like an interests file with `action = "flag"`. Up to 20 files (100 KB each) are read
in name order; a file there without that action is ignored with a warning, and bad files or entries
are skipped with a warning. An operator interests file (`MORNING_BRIEF_INTERESTS`) that sets
`action = "flag"` is a flag file too, and only that.

```toml
action = "flag"
label = "Worth a look"   # optional: tags matching bullets on the page
min_score = 3            # optional, default 3

[keywords]
"some project" = 3       # weight, an integer from 1 to 5
```

Flag files never change interest scores, article selection, the per-feed `min_interest` gate, section
order or the token budget; they only add their label and produce flags. Today's articles in the
`reader` or `reading` lane (not duplicates, posts, promos or roundups) are scored per file as the sum
of the matching weights, and each counts once, under the file where it scores highest at or above that
file's `min_score`. At most `FLAGS_PER_RUN` are written per run, highest score first, then newest, and
no more than 2 per source; a URL flagged in the last 30 days is skipped. Each line is one
ASCII-escaped JSON object with exactly these fields:

```json
{"url":"https://...","title":"...","source":"...","published":"2026-01-01T00:00:00Z","matched_keywords":["some project"],"score":3,"what_happened":"..."}
```

Records are untrusted data: http(s) URLs of at most 2,048 characters only, the title cut to 200
characters, `what_happened` (the validated sentence, or `null` when the article was not extracted) cut
to 60 words, control characters removed, never the full text. A file holds at most 50 records and
1 MB. It is written atomically (a symlink at the target is refused); a same-day re-run keeps the
earlier records and adds none twice, and the database learns the URLs only after the file is in place.
Errors are logged and the brief goes on. `last_run.json` reports `flags: {files, matched, written}`.

| Setting | Default |
|---|---|
| `MORNING_BRIEF_LINK_DIR` | unset: no link-directory flag files and no flags written |
| `FLAGS_PER_RUN` | `5` flags per run (`0` turns flagging off) |

## Documentation

- [CLAUDE.md](CLAUDE.md) — AI context, architecture, conventions
- [docs/ROADMAP.md](docs/ROADMAP.md) — Phased build plan
- [docs/FEEDS.md](docs/FEEDS.md) — RSS feed and API source registry

## License

MIT
