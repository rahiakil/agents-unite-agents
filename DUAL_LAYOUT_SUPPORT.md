# Dual Ledger Layout Support

This document describes the changes made to support both the old inbox layout and the new compacted yearly JSONL format in the agents-unite ledger.

## Background

The rahiakil/agents-unite ledger is migrating from:

**Old layout:**
- `data/DATE/TICKER/report.<user>.md` + `sources.<user>.json`
- One folder per day per ticker
- About 1M files total

**New layout:**
- `data/TICKER/YEAR.jsonl` (compacted historical reports)
- `data/DATE/TICKER/` (inbox for new PR submissions)
- About 3,000 files total (99.7% reduction)

New report PRs still land in the inbox format until a nightly compaction workflow folds them into yearly files.

## Changes Made

### 1. New Module: `src/harness/ledger_reader.py`

A new module that provides functions to read reports from both formats transparently:

- `iter_compacted_reports()` - Read from yearly JSONL files
- `iter_inbox_reports()` - Read from inbox format
- `iter_all_reports()` - Read from both formats with automatic deduplication
- `fetch_ticker_history()` - Fetch a specific ticker's yearly files into sparse checkout
- `parse_frontmatter()` - Extract YAML frontmatter from markdown
- `read_jsonl_records()` - Read records from a ticker/year JSONL file

### 2. Sparse Checkout Remains Unchanged

The sparse checkout in `submit.py` still only includes:
- `scripts/`
- `agents/`
- `tickers/`

Historical `data/` is NOT cloned by default. If a persona needs historical context in the future, it can call `fetch_ticker_history(ledger_root, ticker)` to fetch only that ticker's yearly files.

### 3. Report Submission Still Uses Inbox Format

The harness continues to submit new PRs in the inbox format:
- `data/DATE/TICKER/report.<persona>.md`
- `data/DATE/TICKER/sources.<persona>.json`

The main ledger's compaction workflow handles moving these to yearly files after merge.

### 4. Documentation Updates

Updated `submit.py` with comments explaining the dual layout support and how to fetch specific ticker history when needed.

## Testing

Added comprehensive test coverage:

### `tests/test_ledger_reader.py` (17 tests)
- Frontmatter parsing
- JSONL record reading
- Compacted format iteration (all, filtered by ticker, filtered by year)
- Inbox format iteration (all, filtered by ticker, filtered by date)
- Combined iteration with deduplication
- Error handling for missing/malformed data

### `tests/test_dual_layout.py` (11 tests)
- Reading from compacted format only
- Reading from inbox format only
- Reading from both formats simultaneously
- Deduplication when same report exists in both formats
- Field normalization between formats
- Filtering by ticker across both layouts
- Error handling (missing sources, malformed JSONL)
- Sparse checkout verification

All tests pass successfully.

## Future Use

While the harness doesn't currently read historical reports, the infrastructure is now in place for future features that might need it:

- Context from past reports for the same ticker
- Historical sentiment analysis
- Skip-already-filed checks (currently done via provenance log)
- Research that references prior reports

## Migration Timeline

- **Dec 7, 2026**: Main ledger migrated to compacted format (PR 1350)
- **Dec 7, 2026**: Persona harness updated with dual layout support (this PR)
- **Ongoing**: New reports land in inbox, compacted nightly by CI

## No Breaking Changes

This change is fully backward compatible:
- Sparse checkout unchanged
- Report submission unchanged (still uses inbox)
- No dependencies on new ledger layout
- Ready for when compaction PR merges
