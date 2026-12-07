"""Push one report branch and open a pull request on the ledger.

Force push is refused in code. History on the ledger is not rewritten.
Auto-merge is requested after the PR exists. A later wake merges only after
the ledger's own checks are green.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


class PushRefused(RuntimeError):
    pass


def assert_safe_push(argv: list[str]) -> None:
    banned = {"--force", "-f", "--force-with-lease", "--force-if-includes"}
    if any(arg in banned for arg in argv):
        raise PushRefused("force push is disabled")
    for arg in argv:
        if arg.startswith("+") or arg.startswith("HEAD:+"):
            raise PushRefused("force refspec is disabled")


def push_command(branch: str) -> list[str]:
    command = ["git", "push", "origin", f"HEAD:refs/heads/{branch}"]
    assert_safe_push(command)
    return command


def auto_merge_command(repo: str, number: int) -> list[str]:
    return ["gh", "pr", "merge", str(number), "--repo", repo, "--auto", "--squash"]


def update_branch_command(repo: str, number: int) -> list[str]:
    """Merge the base branch in. Never rebase and never force-push.

    ``gh pr update-branch`` calls GitHub's update-branch API, which adds a
    merge commit from the base. ``--rebase`` is omitted because it rewrites
    the contributor branch.
    """
    command = ["gh", "pr", "update-branch", str(number), "--repo", repo]
    banned = {"--force", "-f", "--force-with-lease", "--force-if-includes", "--rebase"}
    if any(part in banned or part.startswith("+") for part in command):
        raise PushRefused("update-branch must not rewrite history")
    return command


def direct_merge_command(repo: str, number: int) -> list[str]:
    return ["gh", "pr", "merge", str(number), "--repo", repo, "--squash"]


def _askpass_script() -> str:
    handle = tempfile.NamedTemporaryFile("w", delete=False, prefix="au-askpass-", suffix=".sh")
    handle.write("#!/bin/sh\n")
    handle.write('case "$1" in\n')
    handle.write('  *Username*|*username*) echo x-access-token ;;\n')
    handle.write("  *) printf '%s\\n' \"$LEDGER_TOKEN\" ;;\n")
    handle.write("esac\n")
    handle.close()
    os.chmod(handle.name, 0o700)
    return handle.name


def git_env(token: str) -> dict[str, str]:
    env = os.environ.copy()
    env["LEDGER_TOKEN"] = token
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GH_TOKEN"] = token
    return env


def redact(text: str, token: str) -> str:
    if token and text:
        return text.replace(token, "[redacted]")
    return text or ""


def _run(argv: list[str], *, cwd: Path, env: dict[str, str], token: str) -> subprocess.CompletedProcess[str]:
    assert_safe_push(argv) if argv and argv[0] == "git" and "push" in argv else None
    # One askpass script per command. A shared script leaked a file on every
    # git and gh call, and a catch-up wake makes dozens of those calls.
    command_env = dict(env)
    askpass = _askpass_script()
    command_env["GIT_ASKPASS"] = askpass
    command_env.setdefault("GIT_TERMINAL_PROMPT", "0")
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            env=command_env,
            check=False,
            capture_output=True,
            text=True,
        )
    finally:
        try:
            os.unlink(askpass)
        except OSError:
            pass
    result.stdout = redact(result.stdout, token)
    result.stderr = redact(result.stderr, token)
    return result


@dataclass
class SubmitResult:
    pr_url: str
    pr_number: int | None
    merge_outcome: str
    detail: str


def fresh_submit_dir() -> Path:
    """Path for a new ledger clone. The path itself must not exist yet.

    ``tempfile.mkdtemp`` creates a directory. Passing that directory to
    ``git clone`` is a reuse, and ``clone_ledger`` refuses it.
    """
    parent = Path(tempfile.mkdtemp(prefix="au-ledger-"))
    return parent / "repo"


def remove_submit_dir(dest: Path) -> None:
    """Delete a slot clone and the ``au-ledger-*`` directory that holds it."""
    dest = Path(dest)
    parent = dest.parent
    if dest.is_dir() and not dest.is_symlink():
        shutil.rmtree(dest, ignore_errors=True)
    elif dest.exists() or dest.is_symlink():
        dest.unlink(missing_ok=True)
    tmp = Path(tempfile.gettempdir())
    if parent.is_dir() and parent.parent == tmp and parent.name.startswith("au-ledger-"):
        shutil.rmtree(parent, ignore_errors=True)


# Historical data/ is the bulk of the ledger tree. Validation and the push
# need scripts, the agent prompts, and the ticker universe. The new report
# files are added with `git add --sparse` and are not in this list.
#
# The ledger now uses compacted yearly JSONL files (data/TICKER/YEAR.jsonl)
# plus an inbox for new PRs (data/DATE/TICKER/). The sparse checkout stays
# on scripts/agents/tickers only. If a persona needs history, fetch only
# that ticker's yearly file via ledger_reader.fetch_ticker_history().
LEDGER_SPARSE_PATHS = ("scripts", "agents", "tickers")


def _clone_command(url: str, dest: Path, ref: str, extra: list[str]) -> list[str]:
    return [
        "git",
        "clone",
        "--depth",
        "1",
        "--single-branch",
        "--no-tags",
        "--quiet",
        *extra,
        "--sparse",
        "--branch",
        ref,
        url,
        str(dest),
    ]


def sparse_clone(dest: Path, url: str, ref: str, *, token: str = "") -> None:
    """Shallow sparse clone. Historical ``data/`` is not checked out.

    ``--filter=blob:none`` is tried first. GitHub honors it. A server that
    does not is retried without the filter. Sparse checkout still skips
    ``data/`` in that case, so the working tree stays small.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise RuntimeError(f"refusing to reuse submit directory {dest}")
    last = "git clone failed"
    cloned = False
    for extra in (["--filter=blob:none"], []):
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        result = _run(
            _clone_command(url, dest, ref, extra),
            cwd=dest.parent,
            env=git_env(token),
            token=token,
        )
        if result.returncode == 0:
            cloned = True
            break
        last = redact(result.stderr or result.stdout, token)[-500:] or "git clone failed"
    if not cloned:
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError(last)
    sparse = _run(
        ["git", "sparse-checkout", "set", *LEDGER_SPARSE_PATHS],
        cwd=dest,
        env=git_env(token),
        token=token,
    )
    if sparse.returncode != 0:
        detail = redact(sparse.stderr or sparse.stdout, token)[-500:] or "sparse-checkout failed"
        raise RuntimeError(detail)
    missing = [
        relative
        for relative in (
            "scripts/validate_report.py",
            "scripts/au_common.py",
            "tickers/universe.json",
            "agents/investigation.md",
        )
        if not (dest / relative).is_file()
    ]
    if missing:
        raise RuntimeError("sparse ledger checkout missing " + ", ".join(missing))


def clone_ledger(dest: Path, repo: str, ref: str, token: str, *, url: str = "") -> None:
    """Clone ``ref`` into ``dest``. ``dest`` must not already exist.

    The checkout is shallow and sparse so a catch-up wake does not keep a
    full copy of historical ``data/`` for every slot. The caller deletes
    ``dest`` when the push finishes.
    """
    source = url or f"https://github.com/{repo}.git"
    sparse_clone(dest, source, ref, token=token)


def remote_branch_exists(repo: str, branch: str, token: str) -> bool:
    env = git_env(token)
    result = _run(
        ["git", "ls-remote", f"https://github.com/{repo}.git", f"refs/heads/{branch}"],
        cwd=Path("."),
        env=env,
        token=token,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def commit_and_push(
    work: Path,
    *,
    repo: str,
    branch: str,
    message: str,
    author_name: str,
    author_email: str,
    token: str,
    paths: list[str],
) -> str:
    env = git_env(token)
    env["GIT_AUTHOR_NAME"] = author_name
    env["GIT_AUTHOR_EMAIL"] = author_email
    env["GIT_COMMITTER_NAME"] = author_name
    env["GIT_COMMITTER_EMAIL"] = author_email
    if remote_branch_exists(repo, branch, token):
        return "branch-exists"
    checkout = _run(["git", "checkout", "-B", branch, f"origin/{_base_ref()}"], cwd=work, env=env, token=token)
    if checkout.returncode != 0:
        checkout = _run(["git", "checkout", "-B", branch], cwd=work, env=env, token=token)
        if checkout.returncode != 0:
            return f"checkout failed: {checkout.stderr[-300:]}"
    # --sparse adds the new report files, which live outside the cone
    # (scripts, agents, tickers). On a full checkout the flag is a no-op.
    add = _run(["git", "add", "--sparse", "--", *paths], cwd=work, env=env, token=token)
    if add.returncode != 0:
        return f"git add failed: {add.stderr[-300:]}"
    commit = _run(["git", "commit", "-m", message], cwd=work, env=env, token=token)
    if commit.returncode != 0:
        return f"git commit failed: {commit.stderr[-300:]}"
    push = _run(push_command(branch), cwd=work, env=env, token=token)
    if push.returncode != 0:
        return f"git push failed: {(push.stderr or push.stdout)[-300:]}"
    return ""


def _base_ref() -> str:
    return os.environ.get("LEDGER_BASE", "main")


@dataclass(frozen=True)
class ExistingReport:
    """A ledger pull request that already carries this report branch."""

    branch: str
    pr_number: int
    pr_url: str
    state: str


def parse_existing_reports(payload: str, branch: str) -> ExistingReport | None:
    """Pick one PR from `gh pr list --json`. Merged wins over open, then closed."""
    try:
        rows = json.loads(payload or "[]")
    except json.JSONDecodeError:
        return None
    if not isinstance(rows, list):
        return None
    found = [row for row in rows if isinstance(row, dict) and row.get("number")]
    if not found:
        return None

    def rank(row: dict) -> int:
        state = str(row.get("state") or "").upper()
        if row.get("mergedAt") or state == "MERGED":
            return 0
        if state == "OPEN":
            return 1
        return 2

    found.sort(key=rank)
    row = found[0]
    state = str(row.get("state") or "OPEN").upper()
    if row.get("mergedAt"):
        state = "MERGED"
    return ExistingReport(
        branch=branch,
        pr_number=int(row["number"]),
        pr_url=str(row.get("url") or ""),
        state=state,
    )


def find_pull_request(repo: str, branch: str, token: str) -> ExistingReport | None:
    """Look up an open, merged, or closed PR whose head is `branch`.

    Merged report branches are often deleted, so a ref check is not enough.
    The PR list still names the head branch.
    """
    env = git_env(token)
    result = _run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repo,
            "--head",
            branch,
            "--state",
            "all",
            "--limit",
            "10",
            "--json",
            "number,url,state,mergedAt",
        ],
        cwd=Path("."),
        env=env,
        token=token,
    )
    if result.returncode != 0:
        return None
    return parse_existing_reports(result.stdout, branch)


def _pr_list(repo: str, branch: str, token: str) -> tuple[int | None, str]:
    env = git_env(token)
    result = _run(
        [
            "gh",
            "pr",
            "list",
            "--repo",
            repo,
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,url",
        ],
        cwd=Path("."),
        env=env,
        token=token,
    )
    if result.returncode != 0:
        return None, ""
    try:
        rows = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return None, ""
    if not rows:
        return None, ""
    return int(rows[0]["number"]), str(rows[0]["url"])


def open_pr(repo: str, branch: str, title: str, body: str, token: str) -> tuple[int | None, str, str]:
    env = git_env(token)
    result = _run(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            repo,
            "--base",
            _base_ref(),
            "--head",
            branch,
            "--title",
            title,
            "--body",
            body,
        ],
        cwd=Path("."),
        env=env,
        token=token,
    )
    text = (result.stdout or "") + "\n" + (result.stderr or "")
    for line in text.splitlines():
        if line.startswith("https://") and "/pull/" in line:
            number = line.rstrip("/").rsplit("/", 1)[-1]
            if number.isdigit():
                return int(number), line.strip(), ""
    number, url = _pr_list(repo, branch, token)
    if number:
        return number, url, ""
    return None, "", text[-400:]


def request_auto_merge(repo: str, number: int, token: str, mode: str) -> tuple[str, str]:
    if mode in {"off", "0", "false"}:
        return "merge_disabled", "HARNESS_MERGE is off"
    env = git_env(token)
    result = _run(auto_merge_command(repo, number), cwd=Path("."), env=env, token=token)
    detail = ((result.stdout or "") + " " + (result.stderr or "")).strip()[-400:]
    if result.returncode == 0:
        return "auto_merge_requested", detail
    return "auto_merge_rejected", detail


def _item_state(item: dict) -> str:
    if "conclusion" in item or "status" in item and "state" not in item:
        status = str(item.get("status") or "").upper()
        conclusion = str(item.get("conclusion") or "").upper()
        if status and status != "COMPLETED":
            return "pending"
        if conclusion in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
            return "success"
        if conclusion:
            return "failure"
        return "pending"
    state = str(item.get("state") or item.get("conclusion") or "").upper()
    if state in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
        return "success"
    if state in {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT"}:
        return "failure"
    return "pending"


def interpret_checks(rollup: list | None) -> str:
    if not rollup:
        return "pending"
    states = []
    for item in rollup:
        if not isinstance(item, dict):
            states.append("pending")
            continue
        states.append(_item_state(item))
    if any(item == "failure" for item in states):
        return "failure"
    if any(item == "pending" for item in states):
        return "pending"
    if any(item == "success" for item in states):
        return "success"
    return "pending"


def _check_name(item: dict) -> str:
    return str(item.get("name") or item.get("context") or "").strip().lower()


def _is_scope_check(name: str) -> bool:
    return name == "scope-and-validate" or name.endswith("/scope-and-validate")


def _is_validate_check(name: str) -> bool:
    # The Validate Report job is named "validate". The Contributor Guard job
    # is "scope-and-validate" and must not count as that pass.
    return name == "validate" or name.endswith("/validate")


def scope_failed_validate_passed(rollup: list | None) -> bool:
    """True when Contributor Guard failed and Validate Report succeeded.

    A stale base makes ``scope-and-validate`` fail on the pull_request event
    (the diff includes another persona's files) while ``validate`` still
    passes. The push-event run of the same job can be green on that commit,
    so any failing scope run counts.
    """
    if not isinstance(rollup, list):
        return False
    scope_states: list[str] = []
    validate_states: list[str] = []
    for item in rollup:
        if not isinstance(item, dict):
            continue
        name = _check_name(item)
        state = _item_state(item)
        if _is_validate_check(name):
            validate_states.append(state)
        elif _is_scope_check(name):
            scope_states.append(state)
    if "failure" not in scope_states or "failure" in validate_states:
        return False
    return "success" in validate_states


def _owned_report_head(snapshot: dict) -> bool:
    head = str(snapshot.get("headRefName") or "")
    if not head:
        return True
    return head.startswith("report/")


def needs_branch_update(snapshot: dict, *, prior_outcome: str = "") -> str:
    """Return why this open report PR should get ``gh pr update-branch``.

    ``behind`` means GitHub says the head is behind the base. ``stale_scope``
    means Contributor Guard failed while Validate Report passed, which is
    what a stale base looks like when the merge state is BLOCKED rather than
    BEHIND. After one refresh, a still-failing scope check is left alone
    until the base moves and the PR is BEHIND again.
    """
    if snapshot.get("error"):
        return ""
    if snapshot.get("mergedAt") or str(snapshot.get("state") or "").upper() in {"MERGED", "CLOSED"}:
        return ""
    if not _owned_report_head(snapshot):
        return ""
    state = str(snapshot.get("mergeStateStatus") or "").upper()
    if state == "DIRTY":
        return ""
    if state == "BEHIND":
        return "behind"
    if prior_outcome == "branch_updated":
        return ""
    if scope_failed_validate_passed(snapshot.get("statusCheckRollup")):
        return "stale_scope"
    return ""


def branch_update_sha(detail: str) -> str:
    marker = "sha="
    start = detail.find(marker)
    if start < 0:
        return ""
    token = detail[start + len(marker) :].split()[0].strip().rstrip(":;,.")
    if len(token) < 7:
        return ""
    if any(char not in "0123456789abcdefABCDEF" for char in token):
        return ""
    return token


def pull_request_snapshot(repo: str, number: int, token: str) -> dict:
    env = git_env(token)
    result = _run(
        [
            "gh",
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "state,mergedAt,statusCheckRollup,url,mergeable,mergeStateStatus,headRefName,headRefOid,autoMergeRequest",
        ],
        cwd=Path("."),
        env=env,
        token=token,
    )
    if result.returncode != 0:
        return {"error": (result.stderr or result.stdout)[-300:]}
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return {"error": "pr view returned non-JSON"}


def _merge_open_snapshot(repo: str, number: int, token: str, mode: str, snapshot: dict) -> tuple[str, str]:
    if mode not in {"auto", "1", "true", ""}:
        return "checks_pending", "direct merge is only used when HARNESS_MERGE=auto"
    if snapshot.get("error"):
        return "checks_pending", str(snapshot["error"])
    if snapshot.get("mergedAt") or str(snapshot.get("state") or "").upper() == "MERGED":
        return "merged", "already merged"
    if str(snapshot.get("state") or "").upper() == "CLOSED":
        return "closed_unmerged", "pull request closed"
    checks = interpret_checks(snapshot.get("statusCheckRollup"))
    if checks == "failure":
        return "checks_failed", "a ledger check failed"
    if checks != "success":
        return "checks_pending", "ledger checks still running"
    if str(snapshot.get("mergeable") or "").upper() not in {"MERGEABLE", "UNKNOWN", ""}:
        return "merge_failed", f"mergeable={snapshot.get('mergeable')}"
    env = git_env(token)
    result = _run(direct_merge_command(repo, number), cwd=Path("."), env=env, token=token)
    detail = ((result.stdout or "") + " " + (result.stderr or "")).strip()[-400:]
    if result.returncode == 0:
        return "merged", detail
    return "merge_failed", detail


def maybe_merge_green(repo: str, number: int, token: str, mode: str) -> tuple[str, str]:
    return _merge_open_snapshot(repo, number, token, mode, pull_request_snapshot(repo, number, token))


def update_pr_branch(repo: str, number: int, token: str) -> tuple[str, str]:
    env = git_env(token)
    result = _run(update_branch_command(repo, number), cwd=Path("."), env=env, token=token)
    detail = ((result.stdout or "") + " " + (result.stderr or "")).strip()[-400:]
    if result.returncode == 0:
        return "updated", detail
    lowered = detail.lower()
    if "up to date" in lowered or "up-to-date" in lowered:
        return "current", detail
    return "failed", detail


def advance_open_pull_request(
    repo: str,
    number: int,
    token: str,
    mode: str,
    prior_outcome: str = "",
) -> tuple[str, str]:
    """Update a behind report PR, otherwise merge it once checks are green."""
    snapshot = pull_request_snapshot(repo, number, token)
    if snapshot.get("error"):
        return "checks_pending", str(snapshot["error"])
    reason = needs_branch_update(snapshot, prior_outcome=prior_outcome)
    if reason:
        status, detail = update_pr_branch(repo, number, token)
        sha = str(snapshot.get("headRefOid") or "")
        if status == "updated":
            note = f"update-branch ({reason})"
            if sha:
                note += f" sha={sha}"
            if detail:
                note += f": {detail}"
            return "branch_updated", note[:500]
        if status == "current":
            return "checks_pending", "pull request branch is up to date; waiting for checks to rerun"
        return "branch_update_failed", f"update-branch ({reason}) failed: {detail}"[:500]
    return _merge_open_snapshot(repo, number, token, mode, snapshot)
