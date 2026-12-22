"""Shard summaries must not collide, and conflicted JSON must never be committed."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from support import ROOT

sys.path.insert(0, str(ROOT / "nightly"))
import summaries as S  # noqa: E402


def _summary(**overrides):
    base = {
        "status": "ok",
        "as_of": "2026-12-16",
        "generated_at": "2026-12-17T10:36:10Z",
        "harness": "agents-unite-nightly-script",
        "method": "lexicon-vader-fin-v1+nightly-script-v1",
        "backfill": True,
        "early_close": False,
        "tickers_requested": 506,
        "already_present": 0,
        "tickers_written": 499,
        "skipped_thin": 0,
        "preliminary": 23,
        "headlines_kept": 100,
        "headlines_raw": 200,
        "news_errors": 0,
        "sec_filings": 10,
        "sec_errors": 0,
        "bullish": 10,
        "bearish": 5,
        "neutral": 484,
        "avg_sentiment": 0.1,
        "market_context": {"S&P 500": {"close": 1.0, "change_pct": 0.5}},
        "http": {"requests": 10, "throttled": 1, "cache_hits": 2, "errors": 0},
        "runtime_s": 10.0,
        "llm_tokens": 0,
        "failures": ["AAA: skipped"],
        "shard": "0/3",
    }
    base.update(overrides)
    return base


def _conflicted(ours: dict, theirs: dict) -> str:
    left = json.dumps(ours, indent=2).splitlines()
    right = json.dumps(theirs, indent=2).splitlines()
    # Keep the shared first lines, then conflict on generated_at like the real files.
    head = left[:3]
    tail_left = left[3:]
    tail_right = right[3:]
    lines = head + ["<<<<<<< HEAD", *tail_left, "=======", *tail_right, ">>>>>>> shard"]
    return "\n".join(lines) + "\n"


class MergeTests(unittest.TestCase):
    def test_merge_sums_shard_counts_and_weights_sentiment(self):
        a = _summary(tickers_written=10, bullish=2, bearish=0, neutral=8, avg_sentiment=0.2,
                     runtime_s=4.0, failures=["A: skip"], generated_at="2026-12-17T10:00:00Z")
        b = _summary(tickers_requested=505, tickers_written=20, bullish=0, bearish=5, neutral=15,
                     avg_sentiment=0.0, runtime_s=6.5, failures=["B: skip"],
                     generated_at="2026-12-17T11:00:00Z",
                     http={"requests": 7, "throttled": 0, "cache_hits": 1, "errors": 1})
        merged = S.merge_summaries([a, b])
        self.assertEqual(merged["tickers_requested"], 1011)
        self.assertEqual(merged["tickers_written"], 30)
        self.assertEqual(merged["bullish"], 2)
        self.assertEqual(merged["runtime_s"], 10.5)
        self.assertEqual(merged["http"]["requests"], 17)
        self.assertEqual(merged["generated_at"], "2026-12-17T11:00:00Z")
        self.assertEqual(merged["failures"], ["A: skip", "B: skip"])
        self.assertAlmostEqual(merged["avg_sentiment"], 0.067)
        self.assertNotIn("shard", merged)
        json.loads(S.dump_json(merged))

    def test_nested_conflict_recovers_three_shard_summaries(self):
        s0 = _summary(generated_at="2026-12-17T10:00:00Z", tickers_written=499, shard="0/3")
        s1 = _summary(generated_at="2026-12-17T10:10:00Z", tickers_written=500, shard="1/3")
        nested = (
            "{\n"
            '  "status": "ok",\n'
            '  "as_of": "2026-12-16",\n'
            "<<<<<<< HEAD\n"
            "<<<<<<< HEAD\n"
            '  "generated_at": "2026-12-17T10:00:00Z",\n'
            "=======\n"
            '  "generated_at": "2026-12-17T10:10:00Z",\n'
            ">>>>>>> shard-1\n"
            "=======\n"
            '  "generated_at": "2026-12-17T10:20:00Z",\n'
            ">>>>>>> shard-2\n"
            '  "tickers_written": 1\n'
            "}\n"
        )
        leaves = S.conflict_leaves(nested)
        self.assertEqual(len(leaves), 3)
        for leaf in leaves:
            self.assertFalse(S.has_conflict_markers(leaf))
            json.loads(leaf)
        recovered = S.recover_summary_text(_conflicted(s0, s1))
        self.assertEqual(recovered["tickers_written"], 999)
        self.assertFalse(S.has_conflict_markers(S.dump_json(recovered)))
        json.loads(S.dump_json(recovered))


class PublishTests(unittest.TestCase):
    def test_shards_write_distinct_files_and_rebuild_canonical_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            src0 = dest / "shard0.json"
            src1 = dest / "shard1.json"
            src0.write_text(S.dump_json(_summary(shard="0/3", tickers_written=499)), encoding="utf-8")
            src1.write_text(
                S.dump_json(_summary(shard="1/3", tickers_written=500, generated_at="2026-12-17T11:00:00Z")),
                encoding="utf-8",
            )
            S.publish_summary(src0, dest / "nightly", "0/3")
            S.publish_summary(src1, dest / "nightly", "1/3")
            shard0 = dest / "nightly" / "summary-2026-12-16.shard-0.json"
            shard1 = dest / "nightly" / "summary-2026-12-16.shard-1.json"
            canonical = dest / "nightly" / "summary-2026-12-16.json"
            self.assertTrue(shard0.is_file())
            self.assertTrue(shard1.is_file())
            merged = json.loads(canonical.read_text(encoding="utf-8"))
            self.assertEqual(merged["tickers_written"], 999)
            self.assertNotIn("<<<<<<<", canonical.read_text(encoding="utf-8"))
            S.validate_json_file(canonical)

    def test_unsharded_publish_keeps_canonical_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "backfill"
            src = Path(tmp) / "summary.json"
            payload = _summary()
            payload.pop("shard")
            src.write_text(S.dump_json(payload), encoding="utf-8")
            path = S.publish_summary(src, dest, None)
            self.assertEqual(path.name, "summary-2026-12-16.json")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["as_of"], "2026-12-16")


class RepairAndValidateTests(unittest.TestCase):
    def test_repair_conflicted_summary_and_cost_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            nightly = runs / "nightly"
            cost = runs / "cost"
            nightly.mkdir()
            cost.mkdir()
            s0 = _summary(tickers_written=499)
            s1 = _summary(tickers_written=500, generated_at="2026-12-17T11:00:00Z")
            (nightly / "summary-2026-12-16.json").write_text(_conflicted(s0, s1), encoding="utf-8")
            sys.path.insert(0, str(ROOT / "src"))
            from harness.costs import make_row

            row = make_row(
                run_id="nightly-script-2026-12-16-gh1-1",
                harness="nightly-script",
                date="2026-12-16",
                tickers_requested=506,
                tickers_written=499,
                llm_provider="lexicon",
                model="lexicon-vader-fin-v1",
                runtime_s=10,
                timestamp="2026-12-17T10:40:39Z",
            )
            row2 = make_row(
                run_id="nightly-script-2026-12-16-gh1-1",
                harness="nightly-script",
                date="2026-12-16",
                tickers_requested=506,
                tickers_written=500,
                llm_provider="lexicon",
                model="lexicon-vader-fin-v1",
                runtime_s=11,
                timestamp="2026-12-17T10:48:51Z",
            )
            cost_text = _conflicted({"rows": [row]}, {"rows": [row2]})
            (cost / "nightly-script-2026-12-16-gh1-1.json").write_text(cost_text, encoding="utf-8")
            S.resolve_run_conflicts(runs)
            summary = json.loads((nightly / "summary-2026-12-16.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["tickers_written"], 999)
            cost_payload = json.loads((cost / "nightly-script-2026-12-16-gh1-1.json").read_text(encoding="utf-8"))
            self.assertEqual(len(cost_payload["rows"]), 2)
            self.assertEqual(cost_payload["rows"][0]["run_id"], "nightly-script-2026-12-16-gh1-1-shard-0")
            S.validate_runs(runs)

    def test_validate_rejects_conflict_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            runs = Path(tmp)
            nightly = runs / "nightly"
            nightly.mkdir()
            (nightly / "summary-2026-12-16.json").write_text("<<<<<<< HEAD\n{}\n=======\n{}\n>>>>>>>\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                S.validate_runs(runs)

    def test_committed_nightly_summaries_are_valid_json(self):
        nightly = ROOT / "data" / "runs" / "nightly"
        files = sorted(nightly.glob("summary-*.json"))
        self.assertTrue(files)
        for path in files:
            text = path.read_text(encoding="utf-8")
            self.assertFalse(S.has_conflict_markers(text), path.name)
            payload = json.loads(text)
            self.assertEqual(payload["as_of"], path.name[len("summary-"):-len(".json")][:10])


class CommitGuardTests(unittest.TestCase):
    def test_commit_runs_refuses_invalid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "data" / "runs" / "nightly"
            runs.mkdir(parents=True)
            (runs / "summary-2026-12-16.json").write_text("<<<<<<< HEAD\n{}\n", encoding="utf-8")
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
                "COMMIT_RUNS_ROOT": str(root),
            }
            subprocess.run(["git", "init", "-b", "main"], cwd=root, check=True, capture_output=True)
            proc = subprocess.run(
                [sys.executable, str(ROOT / "nightly" / "commit_runs.py"), "--message", "costs: test"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            head = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=root, capture_output=True, text=True)
            self.assertNotEqual(head.returncode, 0)


if __name__ == "__main__":
    unittest.main()
