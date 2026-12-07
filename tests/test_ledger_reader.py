"""Tests for reading reports from both compacted and inbox ledger layouts."""

import json
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401

from harness.ledger_reader import (
    fetch_ticker_history,
    iter_all_reports,
    iter_compacted_reports,
    iter_inbox_reports,
    parse_frontmatter,
    read_jsonl_records,
)


class LedgerReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.data_dir = Path(self.temp_dir) / "data"
        self.data_dir.mkdir()

    def _make_inbox_report(self, date: str, ticker: str, user: str, score: float = 0.5):
        """Create a report in the inbox layout."""
        date_dir = self.data_dir / date
        date_dir.mkdir(exist_ok=True)
        ticker_dir = date_dir / ticker
        ticker_dir.mkdir(exist_ok=True)
        
        report_md = f"""---
sentiment_score: {score}
ticker: {ticker}
date: {date}
---

# Analysis for {ticker}

This is a test report for {ticker} on {date}.
"""
        (ticker_dir / f"report.{user}.md").write_text(report_md, encoding="utf-8")
        
        sources_json = {
            "ticker": ticker,
            "date": date,
            "sources": [
                {"type": "news", "url": "https://example.com/news", "title": "Test News"}
            ]
        }
        (ticker_dir / f"sources.{user}.json").write_text(
            json.dumps(sources_json), encoding="utf-8"
        )

    def _make_compacted_report(self, ticker: str, year: int, records: list[dict]):
        """Create a compacted JSONL file."""
        ticker_dir = self.data_dir / ticker
        ticker_dir.mkdir(exist_ok=True)
        
        jsonl_path = ticker_dir / f"{year}.jsonl"
        with jsonl_path.open("w", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec) + "\n")

    def test_parse_frontmatter(self):
        text = """---
sentiment_score: 0.75
ticker: AAPL
---

Body text here.
"""
        fm = parse_frontmatter(text)
        self.assertEqual(fm["sentiment_score"], "0.75")
        self.assertEqual(fm["ticker"], "AAPL")

    def test_parse_frontmatter_no_frontmatter(self):
        text = "Just body text."
        fm = parse_frontmatter(text)
        self.assertEqual(fm, {})

    def test_read_jsonl_records_missing_file(self):
        records = read_jsonl_records("AAPL", 2024, self.data_dir)
        self.assertEqual(records, [])

    def test_read_jsonl_records_valid(self):
        self._make_compacted_report("AAPL", 2024, [
            {"date": "2024-01-02", "ticker": "AAPL", "user": "test", "report_md": "Report text"},
            {"date": "2024-01-03", "ticker": "AAPL", "user": "test2", "report_md": "Report 2"},
        ])
        
        records = read_jsonl_records("AAPL", 2024, self.data_dir)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["date"], "2024-01-02")
        self.assertEqual(records[1]["date"], "2024-01-03")

    def test_iter_compacted_reports_all(self):
        self._make_compacted_report("AAPL", 2024, [
            {"date": "2024-01-02", "ticker": "AAPL", "user": "test1", "report_md": "R1"},
        ])
        self._make_compacted_report("MSFT", 2024, [
            {"date": "2024-01-02", "ticker": "MSFT", "user": "test2", "report_md": "R2"},
        ])
        
        reports = list(iter_compacted_reports(self.data_dir))
        self.assertEqual(len(reports), 2)
        tickers = {r["ticker"] for r in reports}
        self.assertEqual(tickers, {"AAPL", "MSFT"})

    def test_iter_compacted_reports_filtered_by_ticker(self):
        self._make_compacted_report("AAPL", 2024, [
            {"date": "2024-01-02", "ticker": "AAPL", "user": "test1", "report_md": "R1"},
        ])
        self._make_compacted_report("MSFT", 2024, [
            {"date": "2024-01-02", "ticker": "MSFT", "user": "test2", "report_md": "R2"},
        ])
        
        reports = list(iter_compacted_reports(self.data_dir, ticker="AAPL"))
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["ticker"], "AAPL")

    def test_iter_compacted_reports_filtered_by_year(self):
        self._make_compacted_report("AAPL", 2023, [
            {"date": "2023-12-31", "ticker": "AAPL", "user": "test1", "report_md": "R1"},
        ])
        self._make_compacted_report("AAPL", 2024, [
            {"date": "2024-01-02", "ticker": "AAPL", "user": "test2", "report_md": "R2"},
        ])
        
        reports = list(iter_compacted_reports(self.data_dir, ticker="AAPL", year=2024))
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["date"], "2024-01-02")

    def test_iter_inbox_reports_all(self):
        self._make_inbox_report("2024-12-01", "AAPL", "user1", 0.6)
        self._make_inbox_report("2024-12-02", "MSFT", "user2", 0.3)
        
        reports = list(iter_inbox_reports(self.data_dir))
        self.assertEqual(len(reports), 2)
        dates = {r["date"] for r in reports}
        self.assertEqual(dates, {"2024-12-01", "2024-12-02"})

    def test_iter_inbox_reports_filtered_by_ticker(self):
        self._make_inbox_report("2024-12-01", "AAPL", "user1", 0.6)
        self._make_inbox_report("2024-12-01", "MSFT", "user2", 0.3)
        
        reports = list(iter_inbox_reports(self.data_dir, ticker="AAPL"))
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["ticker"], "AAPL")

    def test_iter_inbox_reports_filtered_by_date(self):
        self._make_inbox_report("2024-12-01", "AAPL", "user1", 0.6)
        self._make_inbox_report("2024-12-02", "AAPL", "user2", 0.3)
        
        reports = list(iter_inbox_reports(self.data_dir, date="2024-12-01"))
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["date"], "2024-12-01")

    def test_iter_inbox_reports_extracts_frontmatter(self):
        self._make_inbox_report("2024-12-01", "AAPL", "user1", 0.75)
        
        reports = list(iter_inbox_reports(self.data_dir))
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["sentiment_score"], 0.75)
        self.assertIn("sentiment_score", reports[0]["frontmatter"])

    def test_iter_all_reports_combines_both_formats(self):
        self._make_compacted_report("AAPL", 2024, [
            {"date": "2024-01-02", "ticker": "AAPL", "user": "user1", "report_md": "R1"},
        ])
        self._make_inbox_report("2024-12-07", "AAPL", "user2", 0.5)
        
        reports = list(iter_all_reports(self.data_dir, ticker="AAPL"))
        self.assertEqual(len(reports), 2)
        dates = {r["date"] for r in reports}
        self.assertEqual(dates, {"2024-01-02", "2024-12-07"})

    def test_iter_all_reports_deduplicates(self):
        self._make_compacted_report("AAPL", 2024, [
            {"date": "2024-01-02", "ticker": "AAPL", "user": "user1", "report_md": "Compacted"},
        ])
        self._make_inbox_report("2024-01-02", "AAPL", "user1", 0.5)
        
        reports = list(iter_all_reports(self.data_dir, ticker="AAPL"))
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["report_md"], "Compacted")

    def test_iter_all_reports_no_data_dir(self):
        missing = Path(self.temp_dir) / "missing"
        reports = list(iter_all_reports(missing))
        self.assertEqual(reports, [])

    def test_compacted_ignores_non_digit_jsonl(self):
        ticker_dir = self.data_dir / "AAPL"
        ticker_dir.mkdir()
        (ticker_dir / "metadata.jsonl").write_text('{"info": "not a year"}\n', encoding="utf-8")
        
        reports = list(iter_compacted_reports(self.data_dir, ticker="AAPL"))
        self.assertEqual(reports, [])

    def test_inbox_ignores_non_date_dirs(self):
        (self.data_dir / "README.md").write_text("readme", encoding="utf-8")
        (self.data_dir / "_archive").mkdir()
        
        reports = list(iter_inbox_reports(self.data_dir))
        self.assertEqual(reports, [])


class FetchTickerHistoryTests(unittest.TestCase):
    def test_fetch_ticker_history_missing_git(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            ledger_root = Path(temp_dir)
            fetch_ticker_history(ledger_root, "AAPL", "")


if __name__ == "__main__":
    unittest.main()
