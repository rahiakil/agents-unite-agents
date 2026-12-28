#!/usr/bin/env python3
"""Commit data/runs and push, repairing rebuildable conflicts.

The nightly and backfill publishers write cost rows and collector summaries.
When git pull --rebase conflicts, this script rebuilds those files instead of
staging unresolved markers. It refuses to continue a rebase while conflict
markers or invalid JSON remain.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("COMMIT_RUNS_ROOT", HERE.parent))
RUNS = ROOT / "data" / "runs"


def git(*args: str, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=check,
        capture_output=capture,
        text=True,
    )


def git_out(*args: str) -> str:
    return git(*args).stdout.strip()


def in_rebase() -> bool:
    git_dir = Path(git_out("rev-parse", "--git-dir"))
    if not git_dir.is_absolute():
        git_dir = ROOT / git_dir
    return (git_dir / "rebase-merge").is_dir() or (git_dir / "rebase-apply").is_dir()


def unmerged_paths() -> list[str]:
    out = git_out("diff", "--name-only", "--diff-filter=U")
    return [line for line in out.splitlines() if line]


def current_ref() -> str:
    return os.environ.get("GITHUB_REF_NAME") or git_out("rev-parse", "--abbrev-ref", "HEAD")


def validate_runs() -> None:
    proc = subprocess.run(
        [sys.executable, str(HERE / "summaries.py"), "validate", "--runs", str(RUNS)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "run file validation failed")


def resolve_conflicts(paths: list[str]) -> None:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    proc = subprocess.run(
        [sys.executable, str(HERE / "summaries.py"), "resolve", "--runs", str(RUNS)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "conflict resolve failed")
    # Rewritten files stay unmerged until they are staged. Markers and invalid
    # JSON must already be gone before that add.
    validate_runs()
    git("add", *paths)
    still = unmerged_paths()
    if still:
        raise RuntimeError("unmerged paths remain after resolve: " + ", ".join(still))


def staged_quiet() -> bool:
    proc = git("diff", "--cached", "--quiet", check=False)
    return proc.returncode == 0


def push_with_rebase(ref: str, paths: list[str], attempts: int = 5) -> None:
    for i in range(1, attempts + 1):
        pull = git("pull", "--rebase", "origin", ref, check=False)
        if pull.returncode == 0:
            push = git("push", check=False)
            if push.returncode == 0:
                return
            time.sleep(i * 5)
            continue
        if not in_rebase():
            raise RuntimeError(pull.stderr.strip() or pull.stdout.strip() or "git pull failed")
        try:
            resolve_conflicts(paths)
            if unmerged_paths():
                raise RuntimeError("unmerged paths remain: " + ", ".join(unmerged_paths()))
            validate_runs()
            cont = git("-c", "core.editor=true", "rebase", "--continue", check=False)
        except Exception:
            git("rebase", "--abort", check=False)
            raise
        if cont.returncode != 0:
            if in_rebase():
                time.sleep(i * 5)
                continue
            raise RuntimeError(cont.stderr.strip() or cont.stdout.strip() or "rebase --continue failed")
        push = git("push", check=False)
        if push.returncode == 0:
            return
        time.sleep(i * 5)
    raise RuntimeError("cost log push failed")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--message", required=True)
    ap.add_argument("--paths", nargs="+", default=["data/runs"])
    args = ap.parse_args(argv)

    git("add", *args.paths)
    if staged_quiet():
        print("Nothing to commit.")
        return 0
    validate_runs()
    git("commit", "-q", "-m", args.message)
    try:
        push_with_rebase(current_ref(), args.paths)
    except Exception as exc:  # noqa: BLE001
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
