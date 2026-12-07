"""Integration tests verifying the harness works with both ledger layouts.

Tests that the persona harness can read from both:
- Compacted format: data/TICKER/YEAR.jsonl
- Inbox format: data/DATE/TICKER/report.<user>.md + sources.<user>.json
"""

import json
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401

from harness.ledger_reader import iter_all_reports, iter_compacted_reports, iter_inbox_reports


class DualLayoutIntegrationTests(unittest.TestCase):
    """Test that both old inbox and new compacted layouts can be read."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.ledger_root = Path(self.temp_dir)
        self.data_dir = self.ledger_root / "data"
        self.data_dir.mkdir()

    def _create_compacted_data(self):
        """Create sample compacted yearly JSONL files."""
        aapl_2024 = [
            {
                "date": "2024-01-02",
                "ticker": "AAPL",
                "user": "au-mira-retail",
                "report_md": "---\nsentiment_score: 0.65\n---\n\n# Apple Report\n\nPositive outlook.",
                "sources": [
                    {"type": "news", "url": "https://example.com/aapl", "title": "Apple News"}
                ],
                "sentiment_score": 0.65,
                "frontmatter": {"sentiment_score": "0.65"},
                "commit": "abc123",
                "inbox_path": "data/2024-01-02/AAPL/report.au-mira-retail.md",
            },
            {
                "date": "2024-06-15",
                "ticker": "AAPL",
                "user": "au-jordan-retail",
                "report_md": "---\nsentiment_score: 0.45\n---\n\n# Apple Mid-Year\n\nNeutral stance.",
                "sources": [
                    {"type": "filing", "url": "https://sec.gov/8k", "title": "8-K Filing"}
                ],
                "sentiment_score": 0.45,
                "frontmatter": {"sentiment_score": "0.45"},
                "commit": "def456",
                "inbox_path": "data/2024-06-15/AAPL/report.au-jordan-retail.md",
            },
        ]
        
        msft_2024 = [
            {
                "date": "2024-03-20",
                "ticker": "MSFT",
                "user": "au-priya-quant",
                "report_md": "---\nsentiment_score: 0.80\n---\n\n# Microsoft Analysis\n\nStrong performance.",
                "sources": [
                    {"type": "news", "url": "https://example.com/msft", "title": "MSFT News"}
                ],
                "sentiment_score": 0.80,
                "frontmatter": {"sentiment_score": "0.80"},
                "commit": "ghi789",
                "inbox_path": "data/2024-03-20/MSFT/report.au-priya-quant.md",
            },
        ]
        
        aapl_dir = self.data_dir / "AAPL"
        aapl_dir.mkdir()
        with (aapl_dir / "2024.jsonl").open("w") as f:
            for record in aapl_2024:
                f.write(json.dumps(record) + "\n")
        
        msft_dir = self.data_dir / "MSFT"
        msft_dir.mkdir()
        with (msft_dir / "2024.jsonl").open("w") as f:
            for record in msft_2024:
                f.write(json.dumps(record) + "\n")

    def _create_inbox_data(self):
        """Create sample inbox format reports."""
        date1 = self.data_dir / "2024-12-05"
        date1.mkdir()
        
        aapl_inbox = date1 / "AAPL"
        aapl_inbox.mkdir()
        (aapl_inbox / "report.au-leo-quant.md").write_text(
            "---\nsentiment_score: 0.55\nticker: AAPL\ndate: 2024-12-05\n---\n\n# Latest AAPL\n\nRecent update.",
            encoding="utf-8"
        )
        (aapl_inbox / "sources.au-leo-quant.json").write_text(
            json.dumps({
                "ticker": "AAPL",
                "date": "2024-12-05",
                "sources": [
                    {"type": "social", "url": "https://reddit.com/r/stocks", "title": "Reddit Discussion"}
                ]
            }),
            encoding="utf-8"
        )
        
        date2 = self.data_dir / "2024-12-06"
        date2.mkdir()
        
        msft_inbox = date2 / "MSFT"
        msft_inbox.mkdir()
        (msft_inbox / "report.au-nina-advanced.md").write_text(
            "---\nsentiment_score: 0.70\nticker: MSFT\ndate: 2024-12-06\n---\n\n# MSFT Update\n\nContinued strength.",
            encoding="utf-8"
        )
        (msft_inbox / "sources.au-nina-advanced.json").write_text(
            json.dumps({
                "ticker": "MSFT",
                "date": "2024-12-06",
                "sources": [
                    {"type": "news", "url": "https://example.com/msft2", "title": "Latest MSFT News"}
                ]
            }),
            encoding="utf-8"
        )

    def test_read_compacted_only(self):
        """Verify reading from compacted JSONL files works."""
        self._create_compacted_data()
        
        reports = list(iter_compacted_reports(self.data_dir))
        self.assertEqual(len(reports), 3)
        
        tickers = {r["ticker"] for r in reports}
        self.assertEqual(tickers, {"AAPL", "MSFT"})
        
        users = {r["user"] for r in reports}
        self.assertIn("au-mira-retail", users)
        self.assertIn("au-jordan-retail", users)
        self.assertIn("au-priya-quant", users)

    def test_read_inbox_only(self):
        """Verify reading from inbox format works."""
        self._create_inbox_data()
        
        reports = list(iter_inbox_reports(self.data_dir))
        self.assertEqual(len(reports), 2)
        
        dates = {r["date"] for r in reports}
        self.assertEqual(dates, {"2024-12-05", "2024-12-06"})

    def test_read_both_layouts_combined(self):
        """Verify reading from both layouts simultaneously works."""
        self._create_compacted_data()
        self._create_inbox_data()
        
        all_reports = list(iter_all_reports(self.data_dir))
        self.assertEqual(len(all_reports), 5)
        
        aapl_reports = [r for r in all_reports if r["ticker"] == "AAPL"]
        self.assertEqual(len(aapl_reports), 3)
        
        msft_reports = [r for r in all_reports if r["ticker"] == "MSFT"]
        self.assertEqual(len(msft_reports), 2)

    def test_inbox_reports_have_required_fields(self):
        """Verify inbox reports are normalized to match compacted format."""
        self._create_inbox_data()
        
        reports = list(iter_inbox_reports(self.data_dir))
        for report in reports:
            self.assertIn("date", report)
            self.assertIn("ticker", report)
            self.assertIn("user", report)
            self.assertIn("report_md", report)
            self.assertIn("sources", report)
            self.assertIn("sentiment_score", report)
            self.assertIn("frontmatter", report)

    def test_compacted_reports_maintain_all_metadata(self):
        """Verify compacted reports keep their full metadata."""
        self._create_compacted_data()
        
        reports = list(iter_compacted_reports(self.data_dir, ticker="AAPL"))
        for report in reports:
            self.assertIn("commit", report)
            self.assertIn("inbox_path", report)

    def test_filter_by_ticker_works_on_both_layouts(self):
        """Verify ticker filtering works across both formats."""
        self._create_compacted_data()
        self._create_inbox_data()
        
        aapl_only = list(iter_all_reports(self.data_dir, ticker="AAPL"))
        tickers = {r["ticker"] for r in aapl_only}
        self.assertEqual(tickers, {"AAPL"})
        self.assertEqual(len(aapl_only), 3)

    def test_no_duplicate_reports_when_both_present(self):
        """Verify deduplication when same report exists in both formats."""
        self._create_compacted_data()
        
        date1 = self.data_dir / "2024-01-02"
        date1.mkdir()
        aapl_inbox = date1 / "AAPL"
        aapl_inbox.mkdir()
        (aapl_inbox / "report.au-mira-retail.md").write_text(
            "---\nsentiment_score: 0.65\n---\n\nDuplicate report (should be ignored).",
            encoding="utf-8"
        )
        (aapl_inbox / "sources.au-mira-retail.json").write_text(
            json.dumps({"ticker": "AAPL", "date": "2024-01-02", "sources": []}),
            encoding="utf-8"
        )
        
        all_reports = list(iter_all_reports(self.data_dir, ticker="AAPL"))
        
        jan2_reports = [r for r in all_reports if r["date"] == "2024-01-02" and r["user"] == "au-mira-retail"]
        self.assertEqual(len(jan2_reports), 1)
        self.assertIn("Apple Report", jan2_reports[0]["report_md"])
        self.assertNotIn("Duplicate", jan2_reports[0]["report_md"])

    def test_sparse_checkout_paths_unchanged(self):
        """Verify LEDGER_SPARSE_PATHS still excludes historical data."""
        from harness.submit import LEDGER_SPARSE_PATHS
        
        self.assertEqual(LEDGER_SPARSE_PATHS, ("scripts", "agents", "tickers"))
        self.assertNotIn("data", LEDGER_SPARSE_PATHS)

    def test_empty_data_dir_returns_no_reports(self):
        """Verify empty data directory returns empty results."""
        reports = list(iter_all_reports(self.data_dir))
        self.assertEqual(reports, [])

    def test_missing_sources_file_handled_gracefully(self):
        """Verify missing sources.json is handled without error."""
        date1 = self.data_dir / "2024-12-07"
        date1.mkdir()
        ticker_dir = date1 / "NVDA"
        ticker_dir.mkdir()
        
        (ticker_dir / "report.test-user.md").write_text(
            "---\nsentiment_score: 0.5\n---\n\nReport without sources file.",
            encoding="utf-8"
        )
        
        reports = list(iter_inbox_reports(self.data_dir, date="2024-12-07"))
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["sources"], [])

    def test_malformed_jsonl_line_skipped(self):
        """Verify malformed JSONL lines are skipped with warning."""
        ticker_dir = self.data_dir / "TSLA"
        ticker_dir.mkdir()
        
        with (ticker_dir / "2024.jsonl").open("w") as f:
            f.write('{"date": "2024-01-02", "ticker": "TSLA", "user": "test"}\n')
            f.write('this is not json\n')
            f.write('{"date": "2024-01-03", "ticker": "TSLA", "user": "test2"}\n')
        
        reports = list(iter_compacted_reports(self.data_dir, ticker="TSLA"))
        self.assertEqual(len(reports), 2)


if __name__ == "__main__":
    unittest.main()
