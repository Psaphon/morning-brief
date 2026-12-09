# Morning Brief — Feed and Source Registry

This is the living registry of all data sources. Update status as feeds are tested.

**Status key:** `untested` → `active` → `broken` → `deprecated`

---

## RSS Feeds

### US Politics (factual, non-opinion)

| Source | Feed URL | Status | Notes |
|--------|----------|--------|-------|
| AP Politics | `https://apnews.com/politics.rss` | broken | 404 Not Found — URL may have changed |
| ProPublica | `https://www.propublica.org/feeds/propublica/main` | active | Investigative journalism |
| The Intercept | `https://theintercept.com/feed/` | active | Investigative, national security focus |
| NPR Politics | `https://feeds.npr.org/1014/rss.xml` | active | Publicly funded, factual. Article pages stall on an email-shaped User-Agent; the contact goes in `From` |
| PBS NewsHour | `https://www.pbs.org/newshour/feeds/rss/politics` | active | Publicly funded |
| PolitiFact | `https://www.politifact.com/rss/factchecks/` | active | Fact-checking (old `/rss/all/` returns 404) |
| POLITICO | `https://www.politico.com/rss/politicopicks.xml` | broken | 403 Forbidden — blocks automated access |

### Florida Politics

| Source | Feed URL | Status | Notes |
|--------|----------|--------|-------|
| Florida Politics | `https://floridapolitics.com/feed` | deprecated | Dropped 2026-11-22: a 2023 public-media review found it ran paid content without labelling it as advertising |
| Miami Herald Politics | `https://www.miamiherald.com/news/politics-government/index.rss` | broken | Server disconnected without response |
| Tampa Bay Times | `https://www.tampabay.com/news/florida-politics/?outputType=rss` | broken | 500 Internal Server Error |
| Sun Sentinel | TBD — needs RSS discovery | untested | South FL coverage |
| WUSF (Tampa NPR) | TBD — needs RSS discovery | untested | Public radio |

### World News

| Source | Feed URL | Status | Notes |
|--------|----------|--------|-------|
| BBC World | `https://feeds.bbci.co.uk/news/world/rss.xml` | active | UK public broadcaster |
| The Guardian World | `https://www.theguardian.com/world/rss` | active | UK, strong international |
| Al Jazeera | `https://www.aljazeera.com/xml/rss/all.xml` | active | Middle East + global |
| France 24 | `https://www.france24.com/en/rss` | active | French public broadcaster |
| Deutsche Welle | `https://rss.dw.com/rdf/rss-en-all` | active | German public broadcaster |

### Crypto / Web3 / ReFi

| Source | Feed URL | Status | Notes |
|--------|----------|--------|-------|
| CoinDesk | `https://www.coindesk.com/arc/outboundfeeds/rss/` | active | Major crypto news |
| Decrypt | `https://decrypt.co/feed` | active | Crypto + Web3 |
| Ethereum Foundation Blog | `https://blog.ethereum.org/en/feed.xml` | active | Official EF updates |
| The Defiant | `https://thedefiant.io/api/feed` | active | DeFi-focused |
| DL News | `https://www.dlnews.com/arc/outboundfeeds/rss/` | active | DeFi and crypto, full text (reader for The Defiant) |
| Week in Ethereum | `https://weekinethereumnews.com/feed/` | broken | SSL certificate mismatch |
| CARBON Copy (ReFi) | TBD — check paragraph.xyz | untested | ReFi-specific aggregator |
| ReFi DAO Blog | `https://blog.refidao.com/` | broken | Malformed XML — not well-formed |

### Software Dev / DevOps / AI / ML

| Source | Feed URL | Status | Notes |
|--------|----------|--------|-------|
| Hacker News (100+ pts) | `https://hnrss.org/frontpage?points=100` | active | Quality-filtered HN |
| The New Stack | `https://thenewstack.io/feed/` | active | Cloud-native, DevOps |
| Import AI | `https://importai.substack.com/feed` | active | Weekly AI newsletter |
| ArXiv CS.AI | `https://rss.arxiv.org/rss/cs.AI` | active | Academic AI papers |
| Hugging Face Blog | `https://huggingface.co/blog/feed.xml` | active | ML/AI tools and research |
| DevOps.com | `https://devops.com/feed/` | broken | 403 Forbidden: blocks automated access (The New Stack covers the area) |
| TLDR Newsletter | TBD — check for RSS | untested | Daily dev news digest |
| Changelog | `https://changelog.com/feed` | active | Dev news podcast/blog |
| Cloudflare Blog | `https://blog.cloudflare.com/rss/` | active | Edge, networking, security (reader-only) |
| Ollama Blog | `https://ollama.com/blog/rss.xml` | active | Local model runtime; ~64 entries going back years (reader-only) |

### Art / Ceramics / Visual

| Source | Feed URL | Status | Notes |
|--------|----------|--------|-------|
| Hyperallergic | `https://hyperallergic.com/rss/` | active | Contemporary art, ~8/day |
| This is Colossal | `https://www.thisiscolossal.com/feed/` | active | Art, design, visual culture |
| Contemporary Art Daily | `https://contemporaryartdaily.com/feed/` | active | Gallery exhibitions |
| e-flux | `https://www.e-flux.com/rss/` | broken | 404 Not Found |
| Artnet News | `https://news.artnet.com/feed/` | active | Art market and culture |
| r/ceramics | `https://www.reddit.com/r/ceramics/.rss` | broken | 403 Blocked — Reddit blocks automated access |

---

## APIs (Free Tier)

### Economy (public U.S. government data, no key)

Used by the "Economy at a glance" block (`src/economy/`, `config/economy.toml`). Public domain.

| Provider | Endpoint | Limit | Key Required | Primary Use |
|----------|----------|-------|-------------|-------------|
| U.S. Treasury | `https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/<YYYY>/all?type=daily_treasury_yield_curve&field_tdr_date_value=<YYYY>&page&_format=csv` | none stated; 1–2 requests a day | No | 2-year and 10-year Treasury yields (daily) |
| Federal Reserve Board H.10 | `https://www.federalreserve.gov/datadownload/Output.aspx?rel=H10&series=122e3bcb627e8e53f1bf72a1a09cfb81&lastobs=40&from=&to=&filetype=csv&label=include&layout=seriescolumn` | none stated; 1 request a day | No | Broad dollar index `JRXWTFB_N.B` (daily, published weekly) |
| U.S. Energy Information Administration | `https://www.eia.gov/petroleum/gasdiesel/includes/gas_diesel_rss.xml` | none stated; 1 request a day | No | U.S. regular gasoline price (weekly; current week only) |
| U.S. Bureau of Labor Statistics API v2 | `https://api.bls.gov/publicAPI/v2/timeseries/data/<series>` | 25 requests a day keyless; we make at most 3 | No | CPI `CUUR0000SA0` (12-month change), `CUSR0000SA0`, unemployment `LNS14000000` (monthly) |

FRED is not used: its API terms bar storing or archiving its content, and the page is committed to
a public branch daily. Finnhub was removed with it (no key was set).

### Crypto Data

| Provider | Free Tier | Key Required | Primary Use |
|----------|-----------|-------------|-------------|
| CoinGecko Demo | 10,000 req/month, 30/min | Yes (free) | Crypto prices (small "Crypto" list when the key is set) |
| Etherscan | 100,000 req/day | Yes (free) | ETH gas prices |

### Art

| Provider | Free Tier | Key Required | Primary Use |
|----------|-----------|-------------|-------------|
| Met Museum API | 80 req/sec, no cap | No | Daily artwork (470K+ works, CC0) |
| Art Institute of Chicago | Generous, no cap | No | Alternative daily artwork |
| Cleveland Museum of Art | Generous, no cap | No | Alternative daily artwork |
| Rijksmuseum | Generous | Yes (free) | European art collections |
| Wikimedia POTD | RSS feed, no key | No | Picture of the Day |

---

## MCP Servers (for Claude Pro integration — future)

| Server | URL/Repo | Cost | Use Case |
|--------|----------|------|----------|
| Unusual Whales | `https://unusualwhales.com/public-api/mcp` | Paid | Options flow, dark pool, insider trades |
| CoinGecko MCP | `https://mcp.api.coingecko.com/mcp` | Free | Crypto data via Claude |
| Alpha Vantage MCP | `https://mcp.alphavantage.co/` | Free tier | Stock data via Claude |
| Yahoo Finance MCP | github.com/AgentX-ai/yahoo-finance-server | Free | Market data via Claude |
| feed-mcp | github.com/richardwooding/feed-mcp | Free | RSS feeds via Claude |
| Brave Search MCP | Official Brave | Free tier | News search via Claude |
