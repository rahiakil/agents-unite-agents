"""Append-only attempt log plus a CSV and SQLite projection.

JSONL is never rewritten. Status updates are new lines. The CSV and SQLite
files are rebuilt from the log so a later wake can fill in CI and merge.
"""

from __future__ import annotations

import csv
import json
import os
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

COLUMNS = [
    "attempt_id",
    "timestamp",
    "scheduled_for",
    "persona_id",
    "archetype",
    "display_name",
    "github_username",
    "is_ai_agent",
    "contributor_kind",
    "assigned_provider",
    "provider",
    "model",
    "assigned_model",
    "fell_back",
    "fallback_note",
    "writer",
    "prompt_version",
    "persona_prompt_sha",
    "voice_sha",
    "ledger_prompt_file",
    "ledger_prompt_hash",
    "ticker",
    "session_date",
    "slot",
    "focus",
    "source_count",
    "sources_json",
    "tape_json",
    "local_validation",
    "slot_status",
    "branch",
    "pr_url",
    "pr_number",
    "ci_outcome",
    "merge_outcome",
    "branch_update_sha",
    "failure_reason",
    "dry_run",
    "disclosure",
    "prompt_tokens",
    "completion_tokens",
    "tokens_source",
]

TERMINAL_MERGE = {"merged", "closed_unmerged"}


def now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def repair_rebase_jsonl(path: str | Path = "data/attempts.jsonl") -> None:
    """Replace a conflicted JSONL with the union of the two rebase stages."""
    import subprocess

    def stage(number: int) -> str:
        result = subprocess.run(
            ["git", "show", f":{number}:{path}"],
            check=False,
            capture_output=True,
            text=True,
        )
        return result.stdout if result.returncode == 0 else ""

    target = Path(path)
    left = stage(2)
    right = stage(3)
    if left and right:
        text = union_jsonl(left, right)
    elif left or right:
        text = left or right
        if text and not text.endswith("\n"):
            text += "\n"
    else:
        return
    target.write_text(text, encoding="utf-8")
    Provenance(target).rebuild()


def union_jsonl(left: str, right: str) -> str:
    """Keep every unique JSON line from two logs. Drop conflict markers."""
    seen: set[str] = set()
    lines: list[str] = []
    for source in (left, right):
        for line in source.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(("<<<<<<<", "=======", ">>>>>>>")):
                continue
            if stripped in seen:
                continue
            seen.add(stripped)
            lines.append(stripped)
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


class Provenance:
    def __init__(self, jsonl_path: Path | str, *, on_append=None):
        self.jsonl_path = Path(jsonl_path)
        self.csv_path = self.jsonl_path.with_suffix(".csv")
        self.sqlite_path = self.jsonl_path.with_name("provenance.sqlite")
        self.on_append = on_append
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.jsonl_path.exists():
            self.jsonl_path.write_text("", encoding="utf-8")

    def append(self, record: dict) -> None:
        payload = dict(record)
        payload.setdefault("timestamp", now_stamp())
        payload.setdefault("record_type", "attempt")
        with self.jsonl_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        self.rebuild()
        if self.on_append is not None:
            self.on_append(payload)

    def has_attempt(self, persona_id: str, session: str, slot_id: str) -> bool:
        attempt_id = f"{persona_id}|{session}|{slot_id}"
        return attempt_id in self.latest()

    def latest(self) -> dict[str, dict]:
        rows: dict[str, dict] = {}
        if not self.jsonl_path.is_file():
            return rows
        for line in self.jsonl_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if item.get("record_type") == "status":
                current = rows.get(item.get("attempt_id") or "")
                if current is None:
                    continue
                for key in (
                    "ci_outcome",
                    "merge_outcome",
                    "pr_url",
                    "pr_number",
                    "failure_reason",
                    "branch_update_sha",
                ):
                    if item.get(key) not in (None, ""):
                        current[key] = item[key]
                continue
            attempt_id = item.get("attempt_id")
            if attempt_id:
                rows[attempt_id] = item
        return rows

    def open_for_backfill(self, *, max_age_days: int = 14) -> list[dict]:
        cutoff = datetime.now(timezone.utc).timestamp() - max_age_days * 86400
        pending = []
        for row in self.latest().values():
            if row.get("dry_run") in {True, "true", "1"}:
                continue
            if not row.get("pr_number") and not row.get("pr_url"):
                continue
            if str(row.get("merge_outcome") or "") in TERMINAL_MERGE:
                continue
            stamp = str(row.get("timestamp") or "")
            try:
                seen = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
            except ValueError:
                seen = cutoff
            if seen >= cutoff:
                pending.append(row)
        return pending

    def rebuild(self) -> None:
        rows = list(self.latest().values())
        with self.csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=COLUMNS, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({column: row.get(column, "") for column in COLUMNS})
        if self.sqlite_path.exists():
            self.sqlite_path.unlink()
        connection = sqlite3.connect(self.sqlite_path)
        try:
            definitions = ", ".join(
                f"{column} TEXT PRIMARY KEY" if column == "attempt_id" else f"{column} TEXT"
                for column in COLUMNS
            )
            connection.execute(f"CREATE TABLE attempts ({definitions})")
            for row in rows:
                values = ["" if row.get(column) is None else str(row.get(column)) for column in COLUMNS]
                placeholders = ", ".join("?" for _ in COLUMNS)
                connection.execute(
                    f"INSERT INTO attempts ({', '.join(COLUMNS)}) VALUES ({placeholders})",
                    values,
                )
            connection.commit()
        finally:
            connection.close()


def _git(root: Path, args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=root, env=env, check=False, capture_output=True, text=True)


def publish_provenance_git(root: Path | str, *, remote: str = "origin", branch: str = "") -> str:
    """Commit the attempt log and push it.

    Called after each attempt so a later timeout still leaves the row on the
    remote. An empty string means the push landed, or there was nothing to commit.
    """
    repo = Path(root)
    _git(repo, ["git", "config", "user.name", "github-actions[bot]"])
    _git(repo, ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"])
    paths = [
        item
        for item in ("data/attempts.jsonl", "data/attempts.csv", "data/runs")
        if (repo / item).exists()
    ]
    if not paths:
        return "provenance paths are missing"
    added = _git(repo, ["git", "add", "--", *paths])
    if added.returncode != 0:
        return (added.stderr or added.stdout or "git add failed")[-300:]
    if _git(repo, ["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return ""
    committed = _git(repo, ["git", "commit", "-m", "provenance: append wake log and cost row"])
    if committed.returncode != 0:
        return (committed.stderr or committed.stdout or "git commit failed")[-300:]
    if not remote:
        return ""
    if not branch:
        branch = os.environ.get("GITHUB_REF_NAME", "").strip()
    if not branch:
        shown = _git(repo, ["git", "rev-parse", "--abbrev-ref", "HEAD"])
        branch = shown.stdout.strip()
    if not branch or branch == "HEAD":
        return "provenance publish has no branch"
    editor = os.environ.copy()
    editor["GIT_EDITOR"] = "true"
    def rebasing() -> bool:
        return (repo / ".git" / "rebase-merge").exists() or (repo / ".git" / "rebase-apply").exists()

    def abort_rebase() -> None:
        if rebasing():
            _git(repo, ["git", "rebase", "--abort"])

    pull = _git(repo, ["git", "pull", "--rebase", remote, branch], editor)
    tries = 0
    while pull.returncode != 0:
        tries += 1
        if tries > 5:
            abort_rebase()
            return "provenance rebase failed"
        if not rebasing():
            return (pull.stderr or pull.stdout or "provenance pull failed")[-300:]
        previous = os.getcwd()
        try:
            os.chdir(repo)
            repair_rebase_jsonl("data/attempts.jsonl")
            harness_root = Path(__file__).resolve().parents[2]
            if repo.resolve() == harness_root:
                from harness import costs

                costs.rebuild()
        finally:
            os.chdir(previous)
        _git(repo, ["git", "add", "--", *paths])
        pull = _git(repo, ["git", "rebase", "--continue"], editor)
    pushed = _git(repo, ["git", "push", remote, f"HEAD:refs/heads/{branch}"])
    if pushed.returncode != 0:
        return (pushed.stderr or pushed.stdout or "git push failed")[-300:]
    return ""
