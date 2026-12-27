# Feature Requests

Backlog ideas, not scheduled features.

## From plan brief-quality (2026-11-18)

- **Roundup splitting:** break newsletter-style roundups into separate items instead of leaving them out.
- **Story threads:** link an item to earlier coverage of the same entities ("previously: …"), so ongoing stories keep their context.
- **Model eval command:** run extraction over the synthetic fixtures with any local model and report the JSON-valid rate and validator drop rate, for the planned model audit.
- **Scorer spread:** scores bunch between 0.44 and 0.61. Fixing this is a contract change, to be planned jointly with atrade.
- **Feed review:** replace or narrow the arXiv cs.AI firehose.

## From plan filings-lane (2026-11-21)

- **Alias matching false positives:** alias-in-text matching produces false matches (for example, a carmaker's results article matched a search company). Consider word-boundary and context checks.
- **Contact footer fleet-wide:** every other repo with a public page should get the same contact footer as `fetch-contact`, built from runtime config.

## Filings: use a stated year-over-year percent when the prior figure is absent (2026-11-22)

The live backfill (720 earnings 8-Ks, 2016–2026) left `rev_yoy` empty for many issuers that state growth only as a percent ("Net Sales +4%", "reported sales growth of 2.3%") without the prior-year figure: prior-year revenue was missing on 214 of 720 releases. A stated percent is an original value too. Extract it as `rev_yoy_stated` and verify it in code the same way as guidance percents (number followed by "%" near a revenue term), then use it when the computed `rev_yoy` is null. Measure the effect with the event study before and after.

## From plan brief-v2 (2026-11-29)

- **Music, video and poetry pairings:** pair the day's theme with music, video or poetry alongside art-of-the-day. Embeds bring in third-party trackers, so these would be link-only at most.

## From plan feed-health (2026-11-30)

- **fetch-probe command:** `morning-brief fetch-probe URL` prints status, protocol, time and bytes for a fixed set of request variants. The NPR diagnosis was done by hand (#125); build this if another feed times out where curl succeeds.
- **Per-feed fetch options:** an optional `fetch` table per feed (`send_contact`, `user_agent`, `http_version`) from a short fixed list. Not needed after #125's global fix; revisit only if one site needs a setting no other site should get.
- **Quarterly local-model audit** (from the radar, 2026-08-26 entry "Local model audit", overdue: the last one was August 2026): benchmark candidate local models against the current default on the real extraction and scoring prompts, using `bakeoff`. A related radar entry (2026-12-19) watches tools that run large mixture-of-experts models on a single GPU. Include one such candidate if it fits hub's GPU. Re-extract live articles with the real model before changing the default (optional schema fields get skipped otherwise).
