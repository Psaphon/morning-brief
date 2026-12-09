# AI Development Prompt — economy-glance

**Branch:** `feature/economy-glance` (already checked out)
**Base:** `develop`

Read `CLAUDE.md` and `docs/DEVPLAN.md` (Feature: economy-glance). This file replaces that plan's data source and its model-written read.
Do NOT push — the host workflow handles push and PR.

## Context (verified by the PM on 2026-12-08)

- **FRED is out.** Its API terms bar storing, caching or archiving its content, and the page is committed to a public branch daily. Its S&P 500, VIX and Bitcoin series need their owners' permission. Remove the unused FRED and Finnhub fetchers and their config as well; no key for either is set.
- These U.S. government sources answer from the host without a key, and their data is public domain:
  - **Treasury yields** (daily): `https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/<YYYY>/all?type=daily_treasury_yield_curve&field_tdr_date_value=<YYYY>&page&_format=csv`. Header `Date,"1 Mo",...,"2 Yr",...,"10 Yr",...`, newest first, `MM/DD/YYYY`. One file per year: early in January the previous year is needed too.
  - **Broad dollar index** (daily, published weekly): `https://www.federalreserve.gov/datadownload/Output.aspx?rel=H10&series=122e3bcb627e8e53f1bf72a1a09cfb81&lastobs=40&from=&to=&filetype=csv&label=include&layout=seriescolumn`. Six header rows, then `2026-10-13,121.4433,...`, oldest first, `ND` for no data. Use column `JRXWTFB_N.B`.
  - **Gasoline**, U.S. regular (weekly): `https://www.eia.gov/petroleum/gasdiesel/includes/gas_diesel_rss.xml`. One item titled "Data For MM/DD/YY" with the prices in HTML inside the description. Only the current week, so keep our own history.
  - **CPI** (`CUSR0000SA0`, plus `CUUR0000SA0` for the 12-month change) and **unemployment** (`LNS14000000`), monthly: `https://api.bls.gov/publicAPI/v2/timeseries/data/<series>`, JSON, newest first, `year`, `period` `M01`–`M12`, `value` (may be `-`). Keyless use is limited to 25 requests a day.
- The current "Markets" block shows only DeFi totals. CoinGecko prices and gas are not configured on the live host.

## What to build

1. **`src/economy/sources.py`**: one async fetcher per source, 20 s, 2 MB, https and the same host only after redirects. Each is independent: a failure, changed format or implausible value (outside a range per series in `config/economy.toml`) drops that indicator with a warning. Parse strictly by column or series name, never by position.
2. **Store:** an `economy_observations` table (series, date, value), upgrading an existing database in place, kept 400 days. Gasoline history builds up from it. A source that fails today shows its stored value while it is no older than its limit (10 days daily, 14 weekly, 50 monthly).
3. **`src/economy/glance.py`** (pure functions, no model call):
   - 10-year and 2-year Treasury: level, and change over 1 week and 1 month **in percentage points**, never percent.
   - Dollar and gasoline: 1-week and 1-month change in percent; gasoline also shows the price. Compare with the observation nearest to 7 and 30 days before the latest one, within 4 days; otherwise there is no change figure.
   - Inflation (12-month change of `CUUR0000SA0`) and unemployment: level and the previous month's figure. Shown every day with their month, and marked "new" for 3 days after a new observation first arrives.
   - A direction is up, down or flat, with a flat band per series in the config.
   - Every indicator carries its date. One with no valid data is left out, and the block is hidden with fewer than 2.
4. **The read:** 2 or 3 plain sentences from templates in code, for example "Borrowing costs rose: the 10-year Treasury yields 5.01%, up 0.12 points in a month." Say what it means in everyday terms only where that is always true (a higher Treasury yield tends to push mortgage rates up). No advice, no forecasts, no causes. Lead with a new release, then the largest move relative to its flat band. A quiet week says so.
5. **Sparklines:** inline SVG of the last 30 days (daily series) or last 12 points (weekly, monthly), with at least 5 points, no scripts and an accessible label.
6. **Render:** an "Economy at a glance" block where "Markets" is now, on the page and terminal. Direction is shown by arrow and word, never by colour alone. A source line credits the U.S. Treasury, Federal Reserve, EIA and BLS.
7. **Remove** the DeFi total and chain fetcher, its rows and tests. If CoinGecko or gas data exists, keep showing it as a small "Crypto" list; otherwise nothing.
8. `ECONOMY_ENABLED` (default true). `last_run.json` gets `economy: {shown, failed}`. Never fatal. README and `docs/FEEDS.md` API tables updated. Do not open or edit any `.env*` file.

## Tests (`tests/test_economy.py`)

Small fixtures in each real format, including `ND`, `-`, empty cells and a renamed column. Cover every rule above, plus: early January; a holiday week; points against percent; the flat band; 5 observations missing; an implausible value (a yield of 501); a stale stored value; HTML or an error page with status 200; a redirect to another host; a 3 MB reply; a same-day re-run; BLS called at most once per series a day; every template sentence agreeing with its computed sign (check all combinations of direction and series); the block hidden with one indicator. The signals golden test passes unchanged and no generate calls are added. If the sandbox has network, run the fetchers once against the live sources and report what came back.

## Rules

- Run `ruff check . && ruff format --check .` and `pytest tests/ -q` before EVERY commit. hub runs Python 3.14 and the sandbox 3.11.
- Regular expressions on fetched text must run in linear time, and URL checks must compare the parsed host (CodeQL blocks the merge otherwise).
- Do NOT push. Do NOT touch other features' DEVPLAN entries or unrelated files.
- DEVPLAN: set economy-glance `Status:` to `Complete`, rewrite its goal, criteria, Files table and decisions to what you built (no FRED key is needed), and remove the [HUMAN] key item.
- Commit message: `feat: economy at a glance from public government data (economy-glance)`
