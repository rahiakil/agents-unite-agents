"""Disk headroom for a long wake.

A catch-up wake files many slots in one job. Each slot used to leave a full
checkout of the ledger in the temp directory. That tree is hundreds of
megabytes of historical reports, so the GitHub-hosted runner ran out of
space and the Actions worker crashed while writing its own diagnostic log.
Publish provenance never started.

Shallow sparse clones, deleted after each slot, are the fix. This module is
the guard around that: log ``df -h``, reclaim leftovers, and tell the wake
to defer when free space is still under the floor.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

OWNED_TEMP_PREFIXES = ("au-ledger-", "au-askpass-", "cursor-persona-")


def free_bytes(path: Path | str | None = None) -> int:
    target = Path(path) if path else Path(tempfile.gettempdir())
    return shutil.disk_usage(target).free


def format_df() -> str:
    """``df -h`` text. A short error line when the command cannot run."""
    try:
        result = subprocess.run(["df", "-h"], check=False, capture_output=True, text=True)
    except OSError as exc:
        return f"df failed: {exc}"
    return (result.stdout or result.stderr or "").strip()


def log_disk(label: str, *, free: int | None = None, injected: bool = False) -> str:
    """Print free bytes and, unless a test injected the value, ``df -h``."""
    if free is None:
        free = free_bytes()
    if injected:
        line = f"disk {label}: free_bytes={free}"
    else:
        line = f"disk {label}: free_bytes={free}\n{format_df()}"
    print(line)
    return line


def sweep_owned_temp(root: Path | None = None) -> int:
    """Delete temp dirs and askpass scripts this harness created.

    Returns how many entries were removed. Only names with our prefixes,
    directly under the temp directory, are touched.
    """
    base = root or Path(tempfile.gettempdir())
    if not base.is_dir():
        return 0
    removed = 0
    try:
        children = list(base.iterdir())
    except OSError:
        return 0
    for child in children:
        if not any(child.name.startswith(prefix) for prefix in OWNED_TEMP_PREFIXES):
            continue
        try:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
        except OSError:
            continue
        removed += 1
    return removed


def reclaim_slot_space(*, clear_cursor: bool = False, home: Path | None = None) -> None:
    """Drop slot leftovers. Cursor and pip caches are cleared only when asked.

    ``home`` lets tests point at a fake home. The default is the real home,
    and only when ``clear_cursor`` is true, so a local wake does not delete
    an operator's Cursor project history.
    """
    sweep_owned_temp()
    if not clear_cursor:
        return
    from harness.providers import clear_cursor_slot_caches

    clear_cursor_slot_caches(home, force=True)
    pip = (home or Path.home()) / ".cache" / "pip"
    if pip.is_dir() and not pip.is_symlink():
        shutil.rmtree(pip, ignore_errors=True)
