"""publish.sh must collect every session in a multi-session run.

The nightly workflow sets TICKERS to a path relative to the repo root. After the
first session is published, later sessions still have to find that file and run
the collector. A collector crash must fail the job instead of looking like a
missing session.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from support import ROOT

SESSIONS = ("2026-12-16", "2026-12-17", "2026-12-18")
SUMMARY_DIR = "publish-cwd-test"


def _write_exec(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class PublishMultiSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="publish-test-"))
        self.ledger_src = self.tmp / "ledger-src"
        self.work = self.tmp / "work"
        self.stub_log = self.tmp / "collected.txt"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.work.mkdir()
        self._init_ledger()
        self._write_python_wrapper()
        self._cleanup_repo_outputs()

    def tearDown(self):
        self._cleanup_repo_outputs()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cleanup_repo_outputs(self):
        summary_dir = ROOT / "data" / "runs" / SUMMARY_DIR
        if summary_dir.exists():
            shutil.rmtree(summary_dir)
        cost_dir = ROOT / "data" / "runs" / "cost"
        if cost_dir.is_dir():
            for path in cost_dir.glob("nightly-script-2026-12-1*-ghpublishcwdtest-1.json"):
                path.unlink()
        subprocess.run(
            [sys.executable, "-m", "harness.costs", "rebuild"],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": "src"},
            check=False,
            capture_output=True,
        )

    def _init_ledger(self):
        data = self.ledger_src / "data"
        scripts = self.ledger_src / "scripts"
        data.mkdir(parents=True)
        scripts.mkdir()
        (data / "README.md").write_text("ledger\n", encoding="utf-8")
        (scripts / "validate_report.py").write_text(
            "import sys\nprint('Validated', len(sys.argv) - 1, 'directory(ies).')\n",
            encoding="utf-8",
        )
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "init", "-b", "main"], cwd=self.ledger_src, check=True, capture_output=True)
        subprocess.run(["git", "add", "."], cwd=self.ledger_src, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.ledger_src, check=True, capture_output=True, env=env)

    def _write_python_wrapper(self):
        stub = ROOT / "tests" / "publish_stub_collector.py"
        wrapper = self.bin / "python-wrapper"
        _write_exec(
            wrapper,
            textwrap.dedent(
                f"""\
                #!{sys.executable}
                import os
                import sys
                real = {sys.executable!r}
                stub = {str(stub)!r}
                args = sys.argv[1:]
                if args and args[0].endswith("collect_nightly.py"):
                    os.execv(real, [real, stub, *args[1:]])
                os.execv(real, [real, *args])
                """
            ),
        )
        self.python = wrapper

    def _run_publish(self, extra_env=None):
        env = {
            **os.environ,
            "LEDGER_REPO": str(self.ledger_src),
            "LEDGER_TOKEN": "test-token",
            "NIGHTLY_WORK": str(self.work),
            "SESSIONS": " ".join(SESSIONS),
            "BACKFILL": "false",
            "DRY_RUN": "true",
            "TICKERS": "nightly/universe/core.csv",
            "PRELIMINARY": "true",
            "LIMIT": "1",
            "PYTHON": str(self.python),
            "SUMMARY_DIR": SUMMARY_DIR,
            "GITHUB_RUN_ID": "publishcwdtest",
            "GITHUB_RUN_ATTEMPT": "1",
            "PUBLISH_STUB_LOG": str(self.stub_log),
            "PATH": f"{self.bin}:{os.environ.get('PATH', '')}",
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", str(ROOT / "nightly" / "publish.sh")],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )

    def test_later_sessions_are_collected_after_the_first_is_published(self):
        proc = self._run_publish()
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, output)
        self.assertIn("sessions: 2026-12-16 2026-12-17 2026-12-18", output)
        collected = self.stub_log.read_text(encoding="utf-8").split()
        self.assertEqual(collected, list(SESSIONS), output)
        for day in SESSIONS:
            self.assertTrue((self.work / f"summary-{day}.json").is_file(), output)
            self.assertIn(f"{day}: 1 new reports", output)
            self.assertIn(f"dry run: would push batch/{day}-", output)
            self.assertNotIn(f"{day}: no summary (not a session?)", output)
            self.assertTrue((ROOT / "data" / "runs" / SUMMARY_DIR / f"summary-{day}.json").is_file())

    def test_collector_crash_fails_the_run(self):
        proc = self._run_publish({"PUBLISH_STUB_FAIL": "1"})
        output = proc.stdout + proc.stderr
        self.assertNotEqual(proc.returncode, 0, output)
        self.assertIn("2026-12-16: collector failed with exit 2", output)
        self.assertNotIn("2026-12-16: no summary (not a session?)", output)
        self.assertFalse(self.stub_log.exists())
        self.assertNotIn("2026-12-17:", output)


if __name__ == "__main__":
    unittest.main()
