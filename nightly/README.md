# Zero-token nightly collector

`collect_nightly.py` is a deterministic Python script. It makes no LLM call, so a
nightly run costs nothing beyond free GitHub Actions minutes on this public repo.

What each report contains, per S&P 500 ticker and session:

- Up to 10 dated headlines from a Google News RSS search, each with its link and
  publish date, filtered to the 72 hours before the close (1:00 pm ET on early
  close days). Date-only items dated on the session day are dropped because they
  may have appeared after the close.
- Close, change, volume and 52-week range from Yahoo Finance daily bars.
- SEC EDGAR 8-K, 10-Q and 10-K filings dated in the window. The User-Agent is a
  name plus email (default `Parag Paul parag@rigai.co`). Override with the
  `SEC_CONTACT` secret, which should be written as `Name email@domain`.
- A word-list score (VADER plus a finance lexicon). Front matter says
  `harness: agents-unite-nightly-script`, `score_source: lexicon`, `llm_tokens: 0`.

It does not scrape google.com search pages or AI Overviews.

## Coverage

`sp500.csv` is the S&P 500 constituent list (503 share classes) taken from
Wikipedia on 2026-11-27 and committed so every run uses the same list. Edit
the file to change coverage. `aliases.json` holds the search names used in
the Google News query and the relevance filter.

A full run measured 4.5 minutes for 503 tickers at 4 workers (about 1,400 HTTP
requests, 14 Google 503s retried with backoff, 0 failures). Google News is
spaced at roughly 2 requests a second with jitter.

## Schedule

`.github/workflows/nightly.yml` runs at 01:30 UTC Tuesday to Saturday (5:30 pm
PT in winter), with catch-up runs at 03:45 and 13:15 UTC because Actions drops
some scheduled runs. Each run collects the most recent completed sessions
(up to three) that have no batch from this contributor on the ledger yet, skips
NYSE holidays, and lands one `batch/DATE-5cd8be5d` PR per session with
auto-merge. Run it by hand from the Actions tab with `sessions` set to dates.

## Cost log

Every run appends a row to `data/runs/` (see `src/harness/costs.py`), and the
Cost page workflow publishes it to GitHub Pages.

Each nightly shard writes `data/runs/nightly/summary-YYYY-MM-DD.shard-I.json`
and rebuilds `summary-YYYY-MM-DD.json` from every shard file for that session.
Cost rows use a run id that includes the shard index, so the three shards never
overwrite one JSON file. The publish step refuses to commit conflict markers or
invalid JSON.

## History backfill

`backfill_history.py` and `.github/workflows/backfill.yml` walk NYSE sessions
backward from 2026-11-27, newest first, one `batch/DATE-5cd8be5d` PR per
session, all S&P 500 tickers, zero tokens. Rules:

- Point in time: only news at or before the session close (1:00 pm ET on early
  close days), Yahoo bars dated on or before the session, SEC filings dated in
  the 72 hours before it. Reports carry `backfill: true`, `as_of`,
  `news_cutoff`, `generated_at`, `llm_tokens: 0` and `score_source: lexicon`.
- Tickers with no dated news still get a report with `preliminary: true` (price,
  volume, 52-week range, filings, a 0.00 placeholder score) so a later run can
  update it. Tickers with no price bar that day (not yet listed) are skipped.
- Tickers already in the ledger for that day are left alone, so the earlier
  100-ticker days are topped up to the full list.
- The cursor is `data/backfill/progress.json`. Runs are hourly, about 50 minutes
  each, in their own concurrency group so they never block the nightly run.
- A run stops cleanly when Google News throttles (more than 3% of fetches fail);
  nothing is written for that day and the next run retries it. A day that fails
  three runs in a row is skipped and recorded.
- The backfill finishes when Google News has no dated headline for any ticker
  on 10 sessions in a row, or pauses if the ledger repo passes 2.5 GB
  (`BACKFILL_MAX_REPO_KB`). `BACKFILL_FLOOR` can set a hard oldest date.

Progress is shown on the cost page.

## Universe tiers (Nov 29 2026)

`nightly/universe/build_universe.py` builds the ticker lists from public sources and
commits them as CSVs (columns `ticker,name,sector,sub_industry,cik,tier`):

| Tier | File | Count | Source |
| --- | --- | --- | --- |
| S&P 500 | `nightly/sp500.csv` (also `universe/sp500.csv`) | 503 | Wikipedia constituents |
| Nasdaq-100 not in the S&P 500 | `universe/ndx.csv` | 15 | Wikipedia constituents |
| S&P MidCap 400 | `universe/sp400.csv` | 400 | Wikipedia constituents |
| S&P SmallCap 600 | `universe/sp600.csv` | 599 | Wikipedia constituents |
| Other NYSE and Nasdaq common stock | `universe/us_other.csv` | 4,776 | SEC company_tickers_exchange.json |

`universe/core.csv` (1,517 tickers, the first four tiers) is what the nightly collects.
`universe/all.csv` adds the last tier; pick it with the `universe: all` dispatch input.
CIKs come from SEC company_tickers_exchange.json. The history backfill stays on the S&P 500.

## Extra facts per report (`nightly/market_data.py`)

Each report now carries a `# Fundamentals and Filings` table and a `market_data` object in
its sources file. All of it is point-in-time (only data dated or filed on or before the
session date) and every block has its source URL:

* SEC XBRL companyfacts: revenue and net income (latest quarter and TTM, Q4 derived as FY minus
  9M), diluted EPS TTM, shares outstanding, cash, long-term debt. Derived: market cap = close x
  shares, P/E = close / TTM EPS.
* SEC submissions: SIC code and industry, exchange, fiscal year end, last 10-Q and 10-K, last
  earnings 8-K (item 2.02), Form 4 counts over 30 and 90 days.
* Form 4 XML filed in the 7 days to the session: open-market buys and sells (codes P and S), net shares and value.
* Yahoo chart events: last dividend, TTM dividends and yield, last split; volume vs 20-session
  average; 5 and 20 session returns.

The compact XBRL facts are kept in an Actions cache and refetched only when a newer 10-Q or 10-K appears.

## Runtime (measured Nov 29 2026, GitHub-hosted runners, dry runs)

* 1,517 tickers on one runner: 918 s of collection, but Google News throttled the runner near
  the end while the history backfill was also running, so the nightly is sharded.
* Three shards of about 506 tickers, one after another on fresh runners: shard 0 took 499 s
  (2,400 requests, 18 throttled and retried, 0 SEC errors), so the whole core universe takes
  about 25 minutes plus one batch PR per shard. Per tier that is roughly 8 minutes per 500
  tickers; the S&P 500 alone is about 8 minutes, the all-US tier (6,293) would be about
  105 minutes and needs more shards.
* After 40 throttled Google News responses a shard stops fetching news and ends as throttled;
  the catch-up crons treat a session under 97% complete as unfinished and fetch only what is missing.
