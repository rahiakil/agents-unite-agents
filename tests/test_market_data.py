import sys
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "nightly"))
import collect_nightly  # noqa: E402,F401  (sets market_data.C)
import market_data as MD  # noqa: E402


def f(start, end, val, filed, concept="us-gaap:Revenues"):
    return [start, end, val, filed, "10-Q", concept]


class TTMTest(unittest.TestCase):
    rows = [
        f("2024-01-01", "2024-12-31", 400.0, "2025-02-10"),
        f("2024-01-01", "2024-09-30", 290.0, "2024-11-01"),
        f("2025-01-01", "2025-03-31", 110.0, "2025-05-01"),
        f("2024-01-01", "2024-03-31", 95.0, "2024-05-01"),
        f("2025-01-01", "2025-12-31", 470.0, "2026-02-10"),
        f("2025-01-01", "2025-09-30", 340.0, "2025-11-01"),
    ]

    def test_ttm_uses_only_facts_filed_by_date(self):
        m = MD.duration_metrics([list(r) for r in self.rows], "2025-06-01")
        self.assertEqual(m["ttm"], 400.0 + 110.0 - 95.0)
        self.assertEqual(m["latest_quarter"], 110.0)

    def test_q4_derived_from_fy_minus_nine_months(self):
        m = MD.duration_metrics([list(r) for r in self.rows], "2026-03-01")
        self.assertEqual(m["ttm"], 470.0)
        self.assertEqual(m["latest_quarter"], 130.0)
        self.assertEqual(m["latest_quarter_end"], "2025-12-31")

    def test_pe_and_market_cap(self):
        facts = {"eps_diluted": [["2025-01-01", "2025-12-31", 5.0, "2026-02-10", "10-K", "us-gaap:EPS"]],
                 "shares_outstanding": [["", "2026-01-31", 100.0, "2026-02-10", "10-K", "dei:Shares"]]}
        fu = MD.fundamentals(facts, date(2026, 3, 1), 50.0, "1")
        self.assertEqual(fu["pe_ttm"], 10.0)
        self.assertEqual(fu["market_cap"], 5000)
        self.assertEqual(MD.fundamentals(facts, date(2026, 1, 1), 50.0, "1").get("pe_ttm"), None)


if __name__ == "__main__":
    unittest.main()
