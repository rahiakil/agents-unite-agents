import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timezone
from pathlib import Path

import support  # noqa: F401
from support import LEDGER, fixture_gather

from harness.ledger import branch_name
from harness.personas import load_personas
from harness.provenance import Provenance, publish_provenance_git
from harness.schedule import slot_target
from harness.submit import ExistingReport, parse_existing_reports
from harness.universe import load_universe
from harness.wake import (
    WakeConfig,
    _candidates,
    apply_existing_report,
    budget_allows_start,
    run_wake,
    slot_status,
)


def _config(tmp: Path, provenance: Path) -> WakeConfig:
    return WakeConfig(
        now=datetime(2026, 12, 3, 18, 0, tzinfo=timezone.utc),
        dry_run=True,
        all_personas=False,
        persona_id="au-owen-advanced",
        session=None,
        lookback_minutes=40,
        output_dir=tmp / "out",
        provenance_path=provenance,
        ledger_root=LEDGER,
        personas_dir=None,
        ledger_repo="rahiakil/agents-unite",
        ledger_ref="main",
        provider_name="rule",
        merge_mode="off",
        token="",
        force=False,
        backfill=False,
    )


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, check=False, capture_output=True, text=True)


class WakeBudgetTests(unittest.TestCase):
    def setUp(self):
        if not (LEDGER / "scripts" / "validate_report.py").is_file():
            self.skipTest(f"ledger checkout missing at {LEDGER}")

    def test_budget_stops_before_the_margin_is_gone(self):
        fresh = WakeConfig(
            now=datetime(2026, 12, 3, 18, 0, tzinfo=timezone.utc),
            dry_run=True,
            all_personas=False,
            persona_id="",
            session=None,
            lookback_minutes=40,
            output_dir=Path("out"),
            provenance_path=Path("attempts.jsonl"),
            ledger_root=None,
            personas_dir=None,
            ledger_repo="rahiakil/agents-unite",
            ledger_ref="main",
            provider_name="rule",
            merge_mode="off",
            token="",
            force=False,
            backfill=False,
            budget_seconds=100,
            budget_margin_seconds=40,
            started_monotonic=0,
        )
        self.assertTrue(budget_allows_start(fresh, now=0))
        self.assertTrue(budget_allows_start(fresh, now=59))
        self.assertFalse(budget_allows_start(fresh, now=60))
        self.assertFalse(budget_allows_start(fresh, now=100))
        self.assertTrue(budget_allows_start(replace(fresh, budget_seconds=None), now=10_000))

    def test_wake_leaves_later_slots_and_keeps_the_finished_row(self):
        clock = {"now": 0.0}

        def paced(ticker, search, name="", sector="", getter=None):
            clock["now"] = 1000.0
            return fixture_gather(ticker, search, name=name, sector=sector)

        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            config = replace(
                _config(tmp, tmp / "attempts.jsonl"),
                budget_seconds=100,
                budget_margin_seconds=10,
                monotonic=lambda: clock["now"],
            )
            results = run_wake(config, gather_fn=paced)
            self.assertEqual(len(results), 1)
            self.assertGreaterEqual(config.deferred_slots, 1)
            row = results[0]
            self.assertEqual(row["local_validation"], "pass", msg=row.get("failure_reason"))
            text = (tmp / "attempts.jsonl").read_text(encoding="utf-8")
            self.assertEqual(text.count(row["attempt_id"]), 1)
            marker = (tmp / "out" / "wake-continue").read_text(encoding="utf-8")
            self.assertEqual(marker, f"deferred={config.deferred_slots}\n")
            clock["now"] = 0.0
            again = replace(config, budget_seconds=None, started_monotonic=None, deferred_slots=0)
            second = run_wake(again, gather_fn=fixture_gather)
            filed = [item["attempt_id"] for item in second]
            self.assertNotIn(row["attempt_id"], filed)
            self.assertGreater(len(second), 0)

    def test_provenance_publish_lands_each_row_before_the_next(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            bare = tmp / "remote.git"
            work = tmp / "work"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
            work.mkdir()
            _git(work, "init", "-b", "main")
            _git(work, "config", "user.email", "test@example.com")
            _git(work, "config", "user.name", "Test")
            (work / "README").write_text("wake\n", encoding="utf-8")
            _git(work, "add", "README")
            self.assertEqual(_git(work, "commit", "-m", "init").returncode, 0)
            _git(work, "remote", "add", "origin", str(bare))
            self.assertEqual(_git(work, "push", "-u", "origin", "main").returncode, 0)

            def publish(_record):
                error = publish_provenance_git(work, remote="origin", branch="main")
                self.assertEqual(error, "")

            provenance = Provenance(work / "data" / "attempts.jsonl", on_append=publish)
            provenance.append({"attempt_id": "au-owen-advanced|2026-12-02|midday", "persona_id": "au-owen-advanced"})
            first = _git(bare, "show", "main:data/attempts.jsonl")
            self.assertEqual(first.returncode, 0, msg=first.stderr)
            self.assertIn("au-owen-advanced|2026-12-02|midday", first.stdout)
            self.assertNotIn("afterclose", first.stdout)
            provenance.append(
                {"attempt_id": "au-owen-advanced|2026-12-02|afterclose", "persona_id": "au-owen-advanced"}
            )
            earlier = _git(bare, "show", "main~1:data/attempts.jsonl")
            latest = _git(bare, "show", "main:data/attempts.jsonl")
            self.assertIn("midday", earlier.stdout)
            self.assertNotIn("afterclose", earlier.stdout)
            self.assertIn("afterclose", latest.stdout)

    def test_orphan_pull_request_is_reconciled_instead_of_filed(self):
        owen = next(item for item in load_personas() if item.id == "au-owen-advanced")
        self.assertEqual(owen.hash8, "2ba60713")
        orphan = branch_name("2026-12-02", "SBUX", owen.hash8)
        self.assertEqual(orphan, "report/2026-12-02-SBUX-2ba60713")
        parsed = parse_existing_reports(
            json.dumps(
                [
                    {
                        "number": 1000,
                        "url": "https://github.com/rahiakil/agents-unite/pull/1000",
                        "state": "closed",
                        "mergedAt": "2026-12-03T13:42:58Z",
                    }
                ]
            ),
            orphan,
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.pr_number, 1000)
        self.assertEqual(parsed.state, "MERGED")
        applied = apply_existing_report(
            {"attempt_id": "au-owen-advanced|2026-12-02|midday", "local_validation": "fail", "dry_run": False},
            parsed,
        )
        self.assertEqual(slot_status(applied), "pass")
        self.assertEqual(applied["merge_outcome"], "merged")
        self.assertTrue(applied["reconciled"])

        ticker = _candidates(owen, load_universe(LEDGER), "2026-12-02", "midday", set())[0]
        branch = branch_name("2026-12-02", ticker, owen.hash8)
        calls = {"lookup": 0, "submit": 0}

        def lookup(item: str):
            calls["lookup"] += 1
            if item == branch:
                return ExistingReport(
                    branch=item,
                    pr_number=1000,
                    pr_url="https://github.com/rahiakil/agents-unite/pull/1000",
                    state="MERGED",
                )
            return None

        import harness.wake as wake

        def boom(*_args, **_kwargs):
            calls["submit"] += 1
            raise AssertionError("reconcile must not file another pull request")

        original = wake._submit
        wake._submit = boom
        try:
            with tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                moment = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)
                # 13:00 ET on the session day: only midday has passed. Pinning
                # the session keeps the previous trading day out of this wake.
                target = slot_target(owen.id, date(2026, 12, 2), owen.slots[0])
                self.assertEqual(owen.slots[0].id, "midday")
                self.assertLessEqual(target, moment)
                config = replace(
                    _config(tmp, tmp / "attempts.jsonl"),
                    now=moment,
                    session=date(2026, 12, 2),
                    dry_run=False,
                    token="test-token",
                    existing_lookup=lookup,
                )
                results = run_wake(config, gather_fn=fixture_gather)
                self.assertEqual(calls["submit"], 0)
                self.assertEqual(len(results), 1)
                row = results[0]
                self.assertEqual(row["attempt_id"], "au-owen-advanced|2026-12-02|midday")
                self.assertEqual(row["pr_number"], "1000")
                self.assertEqual(row["branch"], branch)
                self.assertEqual(row["merge_outcome"], "merged")
                self.assertEqual(row["slot_status"], "pass")
                self.assertEqual(calls["lookup"], 1)
                calls["lookup"] = 0
                second = run_wake(config, gather_fn=fixture_gather)
                self.assertEqual(second, [])
                self.assertEqual(calls["lookup"], 0)
                self.assertEqual(calls["submit"], 0)
        finally:
            wake._submit = original


if __name__ == "__main__":
    unittest.main()
