#!/usr/bin/env python3
"""Find reports already stored for a slug and session on the ledger.

The nightly collector writes inbox files at data/YYYY-MM-DD/TICKER/report.<slug>.md.
Compact Inbox then seals those reports into daily shards and deletes the inbox:

  data/days/YYYY/MM/DD.jsonl.gz
  data/days/YYYY/MM/DD/pNNNN.jsonl.gz   (later seals of the same day)

Frozen history can also live in data/TICKER/YEAR.jsonl. A ticker is present
for a slug when any of those layouts has a matching (date, ticker, user) row.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
COVERAGE = 0.97


def _is_date_dir(name: str) -> bool:
    return len(name) == 10 and name[4] == "-" and name[7] == "-" and name.replace("-", "").isdigit()


def _day_parts(day: str) -> tuple[str, str, str]:
    year, month, dd = day.split("-")
    return year, month, dd


def shard_paths_for_day(ledger_root: Path, day: str) -> list[Path]:
    """Primary daily gzip first, then any numbered part shards."""
    year, month, dd = _day_parts(day)
    root = Path(ledger_root) / "data" / "days" / year / month
    paths: list[Path] = []
    primary = root / f"{dd}.jsonl.gz"
    if primary.is_file():
        paths.append(primary)
    part_dir = root / dd
    if part_dir.is_dir():
        paths.extend(sorted(p for p in part_dir.glob("p*.jsonl.gz") if p.is_file()))
    return paths


def sparse_checkout_patterns(days: list[str]) -> list[str]:
    """Sparse-checkout paths for inbox folders and sealed shards of these sessions."""
    patterns: list[str] = []
    for day in days:
        day = day.strip()
        if not day:
            continue
        year, month, dd = _day_parts(day)
        patterns.append(f"/data/{day}/")
        patterns.append(f"/data/days/{year}/{month}/{dd}.jsonl.gz")
        patterns.append(f"/data/days/{year}/{month}/{dd}/")
    return patterns


def _open_jsonl(path: Path):
    if path.name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open("r", encoding="utf-8")


def _iter_jsonl(path: Path):
    try:
        handle = _open_jsonl(path)
    except OSError:
        return
    with handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                yield rec


def _inbox_tickers(ledger_root: Path, day: str, slug: str) -> set[str]:
    date_dir = Path(ledger_root) / "data" / day
    if not date_dir.is_dir():
        return set()
    found: set[str] = set()
    for report in date_dir.glob(f"*/report.{slug}.md"):
        found.add(report.parent.name)
    return found


def _shard_tickers(ledger_root: Path, day: str, slug: str) -> set[str]:
    found: set[str] = set()
    for path in shard_paths_for_day(ledger_root, day):
        for rec in _iter_jsonl(path):
            if rec.get("user") != slug:
                continue
            rec_day = rec.get("date")
            if rec_day not in (None, "", day):
                continue
            ticker = rec.get("ticker")
            if ticker:
                found.add(str(ticker))
    return found


def _year_tickers(ledger_root: Path, day: str, slug: str) -> set[str]:
    """Read frozen year files when they are present in the checkout."""
    data_dir = Path(ledger_root) / "data"
    if not data_dir.is_dir() or len(day) < 4:
        return set()
    year = day[:4]
    found: set[str] = set()
    for ticker_dir in data_dir.iterdir():
        if not ticker_dir.is_dir():
            continue
        name = ticker_dir.name
        if name == "days" or name.startswith("_") or _is_date_dir(name):
            continue
        path = ticker_dir / f"{year}.jsonl"
        if not path.is_file():
            continue
        for rec in _iter_jsonl(path):
            if rec.get("date") == day and rec.get("user") == slug:
                ticker = rec.get("ticker") or name
                found.add(str(ticker))
                break
    return found


def tickers_for_slug(ledger_root: Path | str, day: str, slug: str) -> set[str]:
    """Tickers that already have a report for this slug and session."""
    root = Path(ledger_root)
    found = set()
    found |= _inbox_tickers(root, day, slug)
    found |= _shard_tickers(root, day, slug)
    found |= _year_tickers(root, day, slug)
    return found


def present_tickers(day: str, slug: str, *roots: Path | str | None) -> set[str]:
    found: set[str] = set()
    for root in roots:
        if root:
            found |= tickers_for_slug(root, day, slug)
    return found


def ticker_is_present(day: str, ticker: str, slug: str, *roots: Path | str | None) -> bool:
    return ticker in present_tickers(day, slug, *roots)


def coverage_count(ledger_root: Path | str, day: str, slug: str) -> int:
    return len(tickers_for_slug(ledger_root, day, slug))


def session_needs_collection(ledger_root: Path | str, day: str, slug: str, want: int,
                             threshold: float = COVERAGE) -> bool:
    if want <= 0:
        return True
    return coverage_count(ledger_root, day, slug) < threshold * want


def universe_size(tickers_csv: Path | str) -> int:
    with open(tickers_csv, newline="") as fh:
        return sum(1 for _ in csv.DictReader(fh))


def recent_completed_sessions(n: int = 3, now: datetime | None = None) -> list[date]:
    sys.path.insert(0, str(HERE))
    import collect_nightly as C  # noqa: WPS433

    now = now or datetime.now(timezone.utc)
    d, out = now.astimezone(C.NY).date(), []
    while len(out) < n:
        if C.is_trading_day(d) and C.close_dt(d) <= now:
            out.append(d)
        d -= timedelta(days=1)
    return out


def sessions_needing_collection(ledger_root: Path | str, slug: str, tickers_csv: Path | str,
                                days: list[date] | None = None, now: datetime | None = None,
                                threshold: float = COVERAGE) -> list[str]:
    want = universe_size(tickers_csv)
    candidates = days if days is not None else recent_completed_sessions(3, now=now)
    todo = [d for d in candidates if session_needs_collection(ledger_root, d.isoformat(), slug, want, threshold)]
    return [d.isoformat() for d in sorted(todo)]


def missing_universe_tickers(universe: list[str], day: str, slug: str, *roots: Path | str | None) -> list[str]:
    """Universe tickers that still need a report for this slug and session."""
    present = present_tickers(day, slug, *roots)
    return [ticker for ticker in universe if ticker not in present]


def unpublished_tickers(ledger_root: Path | str, out_root: Path | str, day: str, slug: str) -> list[str]:
    """Tickers written under out_root that are not already stored on the ledger."""
    out_dir = Path(out_root) / "data" / day
    if not out_dir.is_dir():
        return []
    written = {p.parent.name for p in out_dir.glob(f"*/report.{slug}.md")}
    already = tickers_for_slug(ledger_root, day, slug)
    return sorted(written - already)


def _parse_days(raw: str) -> list[str]:
    return [part for part in raw.replace(",", " ").split() if part]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    resolve = sub.add_parser("resolve", help="print sessions that still need collection")
    resolve.add_argument("ledger")
    resolve.add_argument("slug")
    resolve.add_argument("tickers")

    sparse = sub.add_parser("sparse-paths", help="print sparse-checkout patterns for session dates")
    sparse.add_argument("days", nargs="*")

    unpublished = sub.add_parser("unpublished", help="print collected tickers not already on the ledger")
    unpublished.add_argument("--ledger", required=True)
    unpublished.add_argument("--out", required=True)
    unpublished.add_argument("--session", required=True)
    unpublished.add_argument("--slug", required=True)

    count = sub.add_parser("count", help="print how many tickers are already stored for a slug and session")
    count.add_argument("ledger")
    count.add_argument("slug")
    count.add_argument("session")

    args = ap.parse_args(argv)
    if args.cmd == "resolve":
        print(" ".join(sessions_needing_collection(args.ledger, args.slug, args.tickers)))
        return 0
    if args.cmd == "sparse-paths":
        days: list[str] = []
        for item in args.days:
            days.extend(_parse_days(item))
        print(" ".join(sparse_checkout_patterns(days)))
        return 0
    if args.cmd == "unpublished":
        for ticker in unpublished_tickers(args.ledger, args.out, args.session, args.slug):
            print(ticker)
        return 0
    if args.cmd == "count":
        print(coverage_count(args.ledger, args.session, args.slug))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
