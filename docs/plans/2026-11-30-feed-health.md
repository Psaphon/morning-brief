# Plan: feed-health

**Plan type:** features
**Target repo:** morning-brief
**Part:** 1 of 1
**Created:** 2026-11-30

## PM Kickoff

- **First action:** Add the three features below to morning-brief's `docs/DEVPLAN.md`, after the source-audit follow-ups in #121. Paths marked *(confirm)* are guesses; map them to the real ones before queuing.
- **Run mode:** mixed.
  - Overnight: `audit-quiet-verdict`.
  - Supervised: `fetch-probe`, because its [HUMAN] step makes live requests to a third-party site. `feed-fetch-options` is also supervised, because it changes what the pipeline sends to every site.
- **Operator setup:** none. The PM runs the probe on hub and records the result.
- **Supersedes / overlaps:** Extends `source-audit` (#74). Builds on `fetch-contact` (#86): the contact header it added is a suspect in the NPR stall.

## Open Questions

- {default: if no probe variant fetches the NPR article pages, drop NPR from the reader for good and close this out. Don't attempt TLS fingerprint impersonation.} What happens if headers and HTTP version aren't the cause?
- {default: no} Should `feed-fetch-options` also allow arbitrary extra headers per feed? The default limits it to the three options below, so the request surface stays small and reviewable.

## Constraints

- **Defaults unchanged.** With no per-feed fetch options set, every request is byte-for-byte the same as today. The signals golden test passes unchanged in every PR.
- **Contact header stays the default.** It identifies the tool to sites. A feed may turn it off only through an explicit option, and the reason goes in a config comment.
- **No live network in CI.** Tests use a local stub HTTP server bound to 127.0.0.1 that records the headers and protocol of each request it receives.

## Features

## Feature: audit-quiet-verdict

**Branch:** `feature/audit-quiet-verdict`
**Depends on:** none
**Status:** Not Started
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
**Status:** Not Started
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
- [ ] [HUMAN] The PM runs the probe on hub against two NPR article URLs taken from a current NPR feed, and records the table in the Source Audit artifact (private), not in the repo.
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
**Status:** Not Started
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
- [ ] [HUMAN] If the probe found a working variant, the PM sets it on the NPR feeds and moves NPR Politics back to the reader lane. The next `audit-sources` run shows NPR as `ok`. If no variant worked, the PM marks this criterion "not applicable" and the open-question default applies.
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
