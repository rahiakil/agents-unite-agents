#!/usr/bin/env python3
"""Offline stand-in for nightly/collect_nightly.py used by publish.sh tests.

Opens --tickers the same way the real collector does, so a relative path still
fails if publish.sh has left the process in the ledger clone. Writes one dummy
report per ticker and a summary JSON. Set PUBLISH_STUB_FAIL=1 to exit nonzero
without writing a summary.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    if os.environ.get("PUBLISH_STUB_FAIL") == "1":
        print("stub collector: forced failure", file=sys.stderr)
        return 2
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--ledger", default="")
    ap.add_argument("--tickers", required=True)
    ap.add_argument("--summary")
    ap.add_argument("--slug", default="rahiakil-grokbot")
    ap.add_argument("--github-user", default="rahiakil")
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--preliminary", action="store_true")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--workers", type=int)
    ap.add_argument("--shard")
    args = ap.parse_args(argv)

    tickers_path = Path(args.tickers)
    with tickers_path.open(newline="", encoding="utf-8") as fh:
        tickers = [row["ticker"].strip().upper() for row in csv.DictReader(fh)]
    if args.limit:
        tickers = tickers[: args.limit]

    out_root = Path(args.out)
    written = []
    for ticker in tickers:
        dest = out_root / "data" / args.session / ticker
        dest.mkdir(parents=True, exist_ok=True)
        (dest / f"report.{args.slug}.md").write_text(f"# {ticker} {args.session}\n", encoding="utf-8")
        (dest / f"sources.{args.slug}.json").write_text("{}\n", encoding="utf-8")
        written.append(ticker)

    summary = {
        "status": "ok",
        "as_of": args.session,
        "generated_at": "2026-12-19T00:00:00Z",
        "backfill": bool(args.backfill),
        "early_close": False,
        "tickers_requested": len(tickers),
        "already_present": 0,
        "tickers_written": len(written),
        "headlines_kept": len(written),
        "headlines_raw": len(written),
        "sec_filings": 0,
        "bullish": 0,
        "bearish": 0,
        "neutral": len(written),
        "avg_sentiment": 0.0,
        "market_context": {},
        "runtime_s": 0.1,
        "http": {"requests": 0, "throttled": 0},
        "failures": [],
        "llm_tokens": 0,
    }
    if args.summary:
        path = Path(args.summary)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: v for k, v in summary.items() if k != "failures"}))
    log_path = os.environ.get("PUBLISH_STUB_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(args.session + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
