"""Nightly collection must treat sealed daily shards as already collected."""
from __future__ import annotations

import csv
import gzip
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from support import ROOT

sys.path.insert(0, str(ROOT / "nightly"))
import ledger_presence as LP  # noqa: E402

SLUG = "rahiakil-grokbot"
DAY = "2026-12-15"


def _write_tickers(path: Path, tickers: list[str]) -> None:
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["ticker", "name"])
        writer.writeheader()
        for ticker in tickers:
            writer.writerow({"ticker": ticker, "name": ticker})


def _write_inbox(root: Path, day: str, ticker: str, slug: str) -> None:
    dest = root / "data" / day / ticker
    dest.mkdir(parents=True, exist_ok=True)
    (dest / f"report.{slug}.md").write_text(f"# {ticker}\n", encoding="utf-8")


def _write_shard(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = "".join(json.dumps(rec, separators=(",", ":")) + "\n" for rec in records).encode("utf-8")
    with path.open("wb") as handle:
        with gzip.GzipFile(filename="", mode="wb", fileobj=handle, mtime=0) as gz:
            gz.write(raw)


def _record(day: str, ticker: str, user: str) -> dict:
    return {
        "date": day,
        "ticker": ticker,
        "user": user,
        "report_md": f"# {ticker}\n",
        "sources": [],
        "frontmatter": {"ticker": ticker, "date": day},
        "inbox_path": f"data/{day}/{ticker}/report.{user}.md",
    }


def _shard_path(root: Path, day: str) -> Path:
    year, month, dd = day.split("-")
    return root / "data" / "days" / year / month / f"{dd}.jsonl.gz"


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    return tmp_path


def test_resolve_skips_session_sealed_above_97_percent(ledger: Path, tmp_path: Path):
    tickers = [f"T{i:03d}" for i in range(100)]
    csv_path = tmp_path / "tickers.csv"
    _write_tickers(csv_path, tickers)
    sealed = [_record(DAY, ticker, SLUG) for ticker in tickers[:97]]
    sealed += [_record(DAY, "AAPL", "au-nina-advanced")]
    _write_shard(_shard_path(ledger, DAY), sealed)

    now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    todo = LP.sessions_needing_collection(ledger, SLUG, csv_path, now=now)
    assert DAY not in todo
    assert LP.coverage_count(ledger, DAY, SLUG) == 97
    assert LP.session_needs_collection(ledger, DAY, SLUG, want=100) is False


def test_resolve_still_collects_when_sealed_coverage_is_under_97_percent(ledger: Path, tmp_path: Path):
    tickers = [f"T{i:03d}" for i in range(100)]
    csv_path = tmp_path / "tickers.csv"
    _write_tickers(csv_path, tickers)
    _write_shard(_shard_path(ledger, DAY), [_record(DAY, ticker, SLUG) for ticker in tickers[:96]])

    now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    todo = LP.sessions_needing_collection(ledger, SLUG, csv_path, now=now)
    assert DAY in todo


def test_partial_shard_and_inbox_only_collects_missing_tickers(ledger: Path, tmp_path: Path):
    universe = ["AAPL", "MSFT", "NVDA", "AMZN", "GOOG"]
    _write_shard(
        _shard_path(ledger, DAY),
        [_record(DAY, "AAPL", SLUG), _record(DAY, "MSFT", SLUG)],
    )
    out = tmp_path / "out"
    _write_inbox(ledger, DAY, "NVDA", SLUG)
    _write_inbox(out, DAY, "NVDA", SLUG)

    missing = LP.missing_universe_tickers(universe, DAY, SLUG, out, ledger)
    assert missing == ["AMZN", "GOOG"]
    assert LP.present_tickers(DAY, SLUG, ledger) == {"AAPL", "MSFT", "NVDA"}


def test_other_slugs_in_sealed_shard_do_not_count_for_target_slug(ledger: Path, tmp_path: Path):
    tickers = [f"T{i:03d}" for i in range(100)]
    csv_path = tmp_path / "tickers.csv"
    _write_tickers(csv_path, tickers)
    others = [_record(DAY, ticker, "au-nina-advanced") for ticker in tickers]
    others += [_record(DAY, ticker, "au-leo-quant") for ticker in tickers]
    _write_shard(_shard_path(ledger, DAY), others)

    now = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)
    todo = LP.sessions_needing_collection(ledger, SLUG, csv_path, now=now)
    assert DAY in todo
    assert LP.coverage_count(ledger, DAY, SLUG) == 0
    assert LP.missing_universe_tickers(tickers, DAY, SLUG, ledger) == tickers


def test_part_shard_counts_target_slug_when_primary_has_other_users(ledger: Path):
    year, month, dd = DAY.split("-")
    primary = _shard_path(ledger, DAY)
    _write_shard(primary, [_record(DAY, "AAPL", "au-nina-advanced")])
    part = ledger / "data" / "days" / year / month / dd / "p0002.jsonl.gz"
    _write_shard(part, [_record(DAY, "AAPL", SLUG), _record(DAY, "MSFT", SLUG)])

    assert LP.tickers_for_slug(ledger, DAY, SLUG) == {"AAPL", "MSFT"}


def test_inbox_and_shard_are_deduped_by_ticker(ledger: Path):
    _write_shard(_shard_path(ledger, DAY), [_record(DAY, "AAPL", SLUG)])
    _write_inbox(ledger, DAY, "AAPL", SLUG)
    _write_inbox(ledger, DAY, "MSFT", SLUG)
    assert LP.coverage_count(ledger, DAY, SLUG) == 2


def test_year_file_counts_when_present(ledger: Path):
    year_path = ledger / "data" / "AAPL" / "2026.jsonl"
    year_path.parent.mkdir(parents=True)
    year_path.write_text(json.dumps(_record(DAY, "AAPL", SLUG)) + "\n", encoding="utf-8")
    assert LP.tickers_for_slug(ledger, DAY, SLUG) == {"AAPL"}


def test_sparse_checkout_includes_inbox_and_daily_shards():
    patterns = LP.sparse_checkout_patterns(["2026-12-15", "2026-12-16"])
    assert "/data/2026-12-15/" in patterns
    assert "/data/days/2026/12/15.jsonl.gz" in patterns
    assert "/data/days/2026/12/15/" in patterns
    assert "/data/2026-12-16/" in patterns
    assert "/data/days/2026/12/16.jsonl.gz" in patterns
    assert all(not p.startswith("/data/AAPL") for p in patterns)


def test_unpublished_skips_tickers_already_sealed(ledger: Path, tmp_path: Path):
    _write_shard(_shard_path(ledger, DAY), [_record(DAY, "AAPL", SLUG)])
    out = tmp_path / "out"
    _write_inbox(out, DAY, "AAPL", SLUG)
    _write_inbox(out, DAY, "MSFT", SLUG)
    assert LP.unpublished_tickers(ledger, out, DAY, SLUG) == ["MSFT"]


def test_cli_count_reports_sealed_tickers(ledger: Path, tmp_path: Path, capsys):
    tickers = [f"T{i:03d}" for i in range(10)]
    csv_path = tmp_path / "tickers.csv"
    _write_tickers(csv_path, tickers)
    _write_shard(_shard_path(ledger, DAY), [_record(DAY, ticker, SLUG) for ticker in tickers])
    rc = LP.main(["count", str(ledger), SLUG, DAY])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "10"


def test_cli_sparse_paths_prints_shard_files(capsys):
    rc = LP.main(["sparse-paths", "2026-12-15"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "/data/days/2026/12/15.jsonl.gz" in out
    assert "/data/2026-12-15/" in out
