"""Disk use of a catch-up wake.

Run 47296831966 died because each slot left a full ledger checkout behind.
The historical data/ tree is the bulk of that checkout. These tests measure
a fat synthetic ledger, then check the sparse clone, the per-slot cleanup,
the free-space guard, and a later wake reconciling merged pull requests.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

import support  # noqa: F401

from harness.diskspace import reclaim_slot_space, sweep_owned_temp
from harness.personas import load_personas
from harness.provenance import Provenance
from harness.schedule import passed_slots
from harness.submit import clone_ledger, commit_and_push, fresh_submit_dir, remove_submit_dir
from harness.wake import WakeConfig, build_config, parse_args, run_wake

ROOT = Path(__file__).resolve().parents[1]


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(cwd),
        },
    )
    return result.stdout


def _disk_bytes(path: Path) -> int:
    result = subprocess.run(
        ["du", "-s", "--block-size=1", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return int(result.stdout.split()[0])


def _worktree_bytes(path: Path) -> int:
    """Bytes in the checkout, not the object store.

    A local git server ignores ``--filter``, so ``.git`` may still hold the
    blob. The working tree is what a slot used to check out and leave behind.
    """
    total = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in files:
            total += (Path(root) / name).stat().st_size
    return total


def _fat_remote(tmp: Path) -> Path:
    seed = tmp / "seed"
    (seed / "scripts").mkdir(parents=True)
    (seed / "agents").mkdir()
    (seed / "tickers").mkdir()
    (seed / "data" / "2020-01-02" / "ZZ").mkdir(parents=True)
    (seed / "scripts" / "validate_report.py").write_text("print('ok')\n", encoding="utf-8")
    (seed / "scripts" / "au_common.py").write_text("def prompt_hash(p):\n    return 'x'\n", encoding="utf-8")
    (seed / "agents" / "investigation.md").write_text("# prompt\n", encoding="utf-8")
    (seed / "tickers" / "universe.json").write_text('{"tickers":[]}\n', encoding="utf-8")
    blob = seed / "data" / "2020-01-02" / "ZZ" / "blob.bin"
    blob.write_bytes(os.urandom(8 * 1024 * 1024))
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "seed")
    bare = tmp / "remote.git"
    _git(tmp, "clone", "-q", "--bare", str(seed), str(bare))
    return bare


def _config(tmp: Path, **overrides) -> WakeConfig:
    moment = datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc)
    config = WakeConfig(
        now=moment,
        dry_run=True,
        all_personas=False,
        persona_id="au-owen-advanced",
        session=date(2026, 12, 3),
        lookback_minutes=40,
        output_dir=tmp / "out",
        provenance_path=tmp / "attempts.jsonl",
        ledger_root=tmp / "ledger",
        personas_dir=None,
        ledger_repo="rahiakil/agents-unite",
        ledger_ref="main",
        provider_name="rule",
        merge_mode="off",
        token="",
        force=False,
        backfill=False,
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def _pending(attempt_id: str, number: int) -> dict:
    persona_id, session, slot = attempt_id.split("|")
    return {
        "record_type": "attempt",
        "attempt_id": attempt_id,
        "persona_id": persona_id,
        "session_date": session,
        "slot": slot,
        "dry_run": False,
        "local_validation": "pass",
        "pr_number": str(number),
        "pr_url": f"https://github.com/rahiakil/agents-unite/pull/{number}",
        "ci_outcome": "pending",
        "merge_outcome": "auto_merge_requested",
        "branch": f"report/{session}-V-deadbeef",
    }


class DiskGuardTests(unittest.TestCase):
    def setUp(self):
        if shutil.which("git") is None:
            self.skipTest("git is not installed")

    def test_sparse_clone_skips_historical_data_and_is_deleted(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            bare = _fat_remote(tmp)
            full = tmp / "full"
            subprocess.run(
                ["git", "clone", "-q", "--depth", "1", "--branch", "main", f"file://{bare}", str(full)],
                check=True,
                capture_output=True,
            )
            full_tree = _worktree_bytes(full)
            self.assertGreater(full_tree, 8 * 1024 * 1024)
            before = set(Path(tempfile.gettempdir()).glob("au-askpass-*"))
            dest = fresh_submit_dir()
            parent = dest.parent
            clone_ledger(dest, "example/ledger", "main", "token", url=f"file://{bare}")
            sparse_tree = _worktree_bytes(dest)
            print(
                f"ledger worktree bytes full={full_tree} sparse={sparse_tree} "
                f"du_full={_disk_bytes(full)} du_sparse={_disk_bytes(dest)}"
            )
            self.assertFalse((dest / "data" / "2020-01-02" / "ZZ" / "blob.bin").exists())
            self.assertTrue((full / "data" / "2020-01-02" / "ZZ" / "blob.bin").is_file())
            self.assertTrue((dest / "scripts" / "validate_report.py").is_file())
            self.assertTrue((dest / "agents" / "investigation.md").is_file())
            self.assertLess(sparse_tree, 64 * 1024, msg=f"sparse={sparse_tree} full={full_tree}")

            report = dest / "data" / "2026-12-03" / "V"
            report.mkdir(parents=True)
            (report / "report.au.md").write_text("report\n", encoding="utf-8")
            (report / "sources.au.json").write_text("{}\n", encoding="utf-8")
            import harness.submit as submit

            original = submit.remote_branch_exists
            submit.remote_branch_exists = lambda repo, branch, token: False
            try:
                detail = commit_and_push(
                    dest,
                    repo="example/ledger",
                    branch="report/2026-12-03-V-abcdef12",
                    message="sentiment: V 2026-12-03",
                    author_name="Test",
                    author_email="t@example.com",
                    token="token",
                    paths=[
                        "data/2026-12-03/V/report.au.md",
                        "data/2026-12-03/V/sources.au.json",
                    ],
                )
            finally:
                submit.remote_branch_exists = original
            self.assertEqual(detail, "")
            names = set(
                _git(
                    bare,
                    "diff-tree",
                    "--no-commit-id",
                    "--name-only",
                    "-r",
                    "refs/heads/report/2026-12-03-V-abcdef12",
                ).split()
            )
            self.assertEqual(
                names,
                {
                    "data/2026-12-03/V/report.au.md",
                    "data/2026-12-03/V/sources.au.json",
                },
            )
            remove_submit_dir(dest)
            self.assertFalse(parent.exists())
            after = set(Path(tempfile.gettempdir()).glob("au-askpass-*"))
            self.assertEqual(before, after)

    def test_repeated_clones_do_not_accumulate(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            bare = _fat_remote(tmp)
            full = tmp / "full"
            subprocess.run(
                ["git", "clone", "-q", "--depth", "1", "--branch", "main", f"file://{bare}", str(full)],
                check=True,
                capture_output=True,
            )
            full_tree = _worktree_bytes(full)
            peak = 0
            parents: list[Path] = []
            for _ in range(3):
                dest = fresh_submit_dir()
                parents.append(dest.parent)
                clone_ledger(dest, "example/ledger", "main", "token", url=f"file://{bare}")
                peak = max(peak, _worktree_bytes(dest))
                self.assertFalse((dest / "data" / "2020-01-02" / "ZZ" / "blob.bin").exists())
                remove_submit_dir(dest)
            for parent in parents:
                self.assertFalse(parent.exists(), msg=str(parent))
            self.assertGreater(full_tree, 8 * 1024 * 1024)
            self.assertLess(peak, 64 * 1024, msg=f"peak={peak} full={full_tree}")

    def test_submit_deletes_the_clone_when_clone_fails(self):
        import harness.wake as wake

        persona = next(item for item in load_personas() if item.id == "au-owen-advanced")
        parents: list[Path] = []

        def boom(dest, repo, ref, token, **kwargs):
            parents.append(Path(dest).parent)
            Path(dest).mkdir(parents=True)
            (Path(dest) / "fat.bin").write_bytes(b"x" * 4096)
            raise RuntimeError("clone failed")

        original = wake.clone_ledger
        wake.clone_ledger = boom
        try:
            with tempfile.TemporaryDirectory() as raw:
                config = _config(Path(raw), token="token", dry_run=False)
                with self.assertRaises(RuntimeError):
                    wake._submit(config, persona, {})
        finally:
            wake.clone_ledger = original
        self.assertTrue(parents)
        self.assertFalse(parents[0].exists())

    def test_sweep_removes_only_owned_temp_names(self):
        tmp = Path(tempfile.gettempdir())
        keep = tmp / f"keep-unrelated-{os.getpid()}"
        owned = tmp / f"au-ledger-sweep-{os.getpid()}"
        keep.mkdir()
        owned.mkdir()
        (owned / "fat.bin").write_text("x", encoding="utf-8")
        try:
            removed = sweep_owned_temp()
            self.assertGreaterEqual(removed, 1)
            self.assertTrue(keep.is_dir())
            self.assertFalse(owned.exists())
        finally:
            shutil.rmtree(keep, ignore_errors=True)
            shutil.rmtree(owned, ignore_errors=True)

    def test_reclaim_clears_cursor_caches_and_keeps_the_install(self):
        with tempfile.TemporaryDirectory() as raw:
            home = Path(raw)
            transcript = home / ".cursor" / "projects" / "slot" / "t.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text("transcript", encoding="utf-8")
            install = home / ".local" / "share" / "cursor-agent" / "agent"
            install.parent.mkdir(parents=True)
            install.write_text("binary", encoding="utf-8")
            pip = home / ".cache" / "pip" / "http"
            pip.mkdir(parents=True)
            (pip / "wheel").write_text("cache", encoding="utf-8")
            scratch = Path(tempfile.gettempdir()) / f"au-ledger-reclaim-{os.getpid()}"
            scratch.mkdir()
            try:
                reclaim_slot_space(clear_cursor=False, home=home)
                self.assertTrue(transcript.is_file())
                self.assertTrue(pip.is_dir())
                self.assertFalse(scratch.exists())
                scratch.mkdir()
                reclaim_slot_space(clear_cursor=True, home=home)
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
            self.assertFalse(transcript.exists())
            self.assertFalse((home / ".cache" / "pip").exists())
            self.assertTrue(install.is_file())
            self.assertFalse(scratch.exists())

    def test_workflow_logs_disk_and_publishes_after_a_failed_wake(self):
        text = (ROOT / ".github" / "workflows" / "wake.yml").read_text(encoding="utf-8")
        self.assertIn("df -h", text)
        self.assertIn('WAKE_MIN_FREE_BYTES: "4294967296"', text)
        self.assertIn('WAKE_CLEAR_CURSOR_CACHE: "1"', text)
        publish = text.split("Publish provenance", 1)[1][:400]
        self.assertIn("if: always()", publish)

    def test_build_config_reads_the_disk_floor(self):
        os.environ["WAKE_MIN_FREE_BYTES"] = "4294967296"
        os.environ["WAKE_CLEAR_CURSOR_CACHE"] = "1"
        try:
            config = build_config(parse_args(["--dry-run"]))
        finally:
            os.environ.pop("WAKE_MIN_FREE_BYTES", None)
            os.environ.pop("WAKE_CLEAR_CURSOR_CACHE", None)
        self.assertEqual(config.min_free_bytes, 4294967296)
        self.assertTrue(config.clear_cursor_cache)


class DiskAndReconcileTests(unittest.TestCase):
    def test_low_disk_defers_slots_and_still_reconciles_merged_prs(self):
        import harness.wake as wake

        moment = datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc)
        day = date(2026, 12, 3)
        owen = next(item for item in load_personas() if item.id == "au-owen-advanced")
        due = passed_slots(owen, moment, day)
        self.assertGreaterEqual(len(due), 1)
        seen: list[tuple[int, str]] = []

        def fake_advance(repo, number, token, mode, prior_outcome=""):
            seen.append((number, prior_outcome))
            return "merged", "already merged"

        def boom(**kwargs):
            raise AssertionError("low disk must not start a slot")

        original_advance = wake.advance_open_pull_request
        original_slot = wake.run_slot
        wake.advance_open_pull_request = fake_advance
        wake.run_slot = boom
        try:
            with tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                log = Provenance(tmp / "attempts.jsonl")
                log.append(_pending("au-elena-fund|2026-12-03|premarket", 1023))
                log.append(_pending("au-nina-advanced|2026-12-03|open", 1024))
                before = log.jsonl_path.read_text(encoding="utf-8")
                config = _config(
                    tmp,
                    dry_run=False,
                    token="test-token",
                    backfill=True,
                    min_free_bytes=1000,
                    disk_free=lambda: 1,
                    provenance_path=log.jsonl_path,
                )
                results = run_wake(config)
                text = log.jsonl_path.read_text(encoding="utf-8")
                latest = log.latest()
                marker = tmp / "out" / "wake-continue"
        finally:
            wake.advance_open_pull_request = original_advance
            wake.run_slot = original_slot
        self.assertEqual(results, [])
        self.assertEqual(config.deferred_slots, len(due))
        self.assertFalse(marker.exists())
        self.assertTrue(text.startswith(before))
        self.assertEqual(text.count('"record_type": "status"'), 2)
        for attempt_id in ("au-elena-fund|2026-12-03|premarket", "au-nina-advanced|2026-12-03|open"):
            self.assertEqual(latest[attempt_id]["merge_outcome"], "merged")
            self.assertEqual(latest[attempt_id]["ci_outcome"], "success")
        self.assertCountEqual(seen, [(1023, "auto_merge_requested"), (1024, "auto_merge_requested")])

    def test_reclaim_allows_the_next_slot_and_a_later_drop_defers(self):
        import harness.wake as wake

        moment = datetime(2026, 12, 3, 23, 30, tzinfo=timezone.utc)
        owen = next(item for item in load_personas() if item.id == "au-owen-advanced")
        due = passed_slots(owen, moment, date(2026, 12, 3))
        self.assertGreaterEqual(len(due), 2)
        answers = [100, 5000, 5000]
        seen: list[int] = []

        def free() -> int:
            value = answers.pop(0) if answers else 5000
            seen.append(value)
            return value

        calls: list[str] = []

        def fake_run_slot(**kwargs):
            calls.append(kwargs["slot"].id)
            return {"slot_status": "pass", "attempt_id": "x", "dry_run": True, "slot": kwargs["slot"].id}

        original = wake.run_slot
        wake.run_slot = fake_run_slot
        try:
            with tempfile.TemporaryDirectory() as raw:
                tmp = Path(raw)
                config = _config(tmp, min_free_bytes=1000, disk_free=free)
                results = run_wake(config)
                self.assertEqual(len(results), len(due))
                self.assertEqual(config.deferred_slots, 0)
                self.assertFalse((tmp / "out" / "wake-continue").exists())

                answers.extend([5000, 100, 50])
                seen.clear()
                calls.clear()
                again = _config(
                    tmp,
                    min_free_bytes=1000,
                    disk_free=free,
                    provenance_path=tmp / "attempts-2.jsonl",
                    output_dir=tmp / "out2",
                )
                second = run_wake(again)
                marker = (tmp / "out2" / "wake-continue").read_text(encoding="utf-8")
        finally:
            wake.run_slot = original
        self.assertEqual(calls, [due[0][0].id])
        self.assertEqual(len(second), 1)
        self.assertEqual(again.deferred_slots, len(due) - 1)
        self.assertEqual(marker, f"deferred={len(due) - 1}\n")
        self.assertEqual(seen, [5000, 100, 50])


if __name__ == "__main__":
    unittest.main()
