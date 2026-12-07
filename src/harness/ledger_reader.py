"""Read reports from both the compacted yearly JSONL format and the inbox layout.

The agents-unite ledger is migrating from:
  Old: data/DATE/TICKER/report.<user>.md + sources.<user>.json
  New: data/TICKER/YEAR.jsonl (compacted) + data/DATE/TICKER/ (inbox for new PRs)

This module provides functions to read from both formats transparently.
When a persona needs historical context, fetch only the required ticker's
yearly file rather than the whole data/ folder (keeping the sparse shallow clone).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterator

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_frontmatter(text: str) -> dict[str, str]:
    """Extract YAML frontmatter from markdown text."""
    if not text.startswith("---"):
        return {}
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}
    fm: dict[str, str] = {}
    for line in parts[1].splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            fm[k.strip()] = v.strip().strip('"').strip("'")
    return fm


def read_jsonl_records(ticker: str, year: int, data_dir: Path) -> list[dict]:
    """Read all records for a ticker/year from the compacted JSONL file."""
    path = data_dir / ticker / f"{year}.jsonl"
    if not path.is_file():
        return []
    records = []
    with path.open("r", encoding="utf-8") as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as e:
                print(f"Warning: invalid JSON on line {line_num} of {path}: {e}")
    return records


def iter_compacted_reports(data_dir: Path, ticker: str | None = None, year: int | None = None) -> Iterator[dict]:
    """Iterate over reports in compacted JSONL files.
    
    Args:
        data_dir: Path to the ledger data/ directory
        ticker: Optional ticker symbol to filter by
        year: Optional year to filter by
        
    Yields:
        Dict with keys: date, ticker, user, report_md, sources, sentiment_score, etc.
    """
    if not data_dir.is_dir():
        return
    
    tickers_to_scan = [ticker] if ticker else []
    if not ticker:
        for ticker_dir in sorted(data_dir.iterdir()):
            if ticker_dir.is_dir() and not ticker_dir.name.startswith("_"):
                tickers_to_scan.append(ticker_dir.name)
    
    for tick in tickers_to_scan:
        ticker_dir = data_dir / tick
        if not ticker_dir.is_dir():
            continue
            
        years_to_scan = [year] if year else []
        if not year:
            for jsonl_path in sorted(ticker_dir.glob("*.jsonl")):
                if jsonl_path.stem.isdigit():
                    years_to_scan.append(int(jsonl_path.stem))
        
        for y in years_to_scan:
            records = read_jsonl_records(tick, y, data_dir)
            for rec in records:
                yield rec


def iter_inbox_reports(data_dir: Path, ticker: str | None = None, date: str | None = None) -> Iterator[dict]:
    """Iterate over reports in the inbox (per-day format).
    
    Args:
        data_dir: Path to the ledger data/ directory
        ticker: Optional ticker symbol to filter by
        date: Optional date string (YYYY-MM-DD) to filter by
        
    Yields:
        Dict with keys: date, ticker, user, report_md, sources
    """
    if not data_dir.is_dir():
        return
    
    dates_to_scan = [date] if date else []
    if not date:
        for date_dir in sorted(data_dir.iterdir()):
            if date_dir.is_dir() and DATE_RE.match(date_dir.name):
                dates_to_scan.append(date_dir.name)
    
    for d in dates_to_scan:
        date_dir = data_dir / d
        if not date_dir.is_dir():
            continue
        
        tickers_to_scan = [ticker] if ticker else []
        if not ticker:
            for ticker_dir in sorted(date_dir.iterdir()):
                if ticker_dir.is_dir():
                    tickers_to_scan.append(ticker_dir.name)
        
        for tick in tickers_to_scan:
            ticker_dir = date_dir / tick
            if not ticker_dir.is_dir():
                continue
                
            for report_path in sorted(ticker_dir.glob("report.*.md")):
                user = report_path.name[len("report."):-len(".md")]
                report_md = report_path.read_text(encoding="utf-8", errors="replace")
                
                sources_path = ticker_dir / f"sources.{user}.json"
                sources = []
                if sources_path.is_file():
                    try:
                        sources_dict = json.loads(sources_path.read_text(encoding="utf-8"))
                        sources = sources_dict.get("sources", [])
                    except json.JSONDecodeError:
                        sources = []
                
                fm = parse_frontmatter(report_md)
                
                yield {
                    "date": d,
                    "ticker": tick,
                    "user": user,
                    "report_md": report_md,
                    "sources": sources,
                    "sentiment_score": float(fm.get("sentiment_score", 0)),
                    "frontmatter": fm,
                }


def iter_all_reports(data_dir: Path, ticker: str | None = None) -> Iterator[dict]:
    """Iterate over all reports in both compacted and inbox formats.
    
    Args:
        data_dir: Path to the ledger data/ directory
        ticker: Optional ticker symbol to filter by
        
    Yields:
        Dict with keys: date, ticker, user, report_md, sources, sentiment_score, etc.
    """
    seen_keys = set()
    
    for rec in iter_compacted_reports(data_dir, ticker=ticker):
        key = (rec.get("date"), rec.get("ticker"), rec.get("user"))
        if key not in seen_keys:
            seen_keys.add(key)
            yield rec
    
    for rec in iter_inbox_reports(data_dir, ticker=ticker):
        key = (rec.get("date"), rec.get("ticker"), rec.get("user"))
        if key not in seen_keys:
            seen_keys.add(key)
            yield rec


def fetch_ticker_history(ledger_root: Path, ticker: str, token: str = "") -> None:
    """Fetch a specific ticker's compacted yearly files into a sparse checkout.
    
    This allows reading historical reports for one ticker without cloning
    the entire data/ folder. Must be called on a git repository.
    
    Args:
        ledger_root: Path to the ledger git repository
        ticker: Stock ticker symbol (e.g. "AAPL")
        token: Optional GitHub token for authentication
    """
    import subprocess
    
    env = {}
    if token:
        import os
        env = os.environ.copy()
        env["GH_TOKEN"] = token
    
    ticker_path = f"data/{ticker}/*.jsonl"
    
    result = subprocess.run(
        ["git", "sparse-checkout", "add", ticker_path],
        cwd=ledger_root,
        env=env if env else None,
        capture_output=True,
        text=True,
        check=False,
    )
    
    if result.returncode != 0:
        print(f"Warning: could not add {ticker_path} to sparse-checkout: {result.stderr}")
        return
    
    subprocess.run(
        ["git", "checkout"],
        cwd=ledger_root,
        env=env if env else None,
        capture_output=True,
        text=True,
        check=False,
    )
