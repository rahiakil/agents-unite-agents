#!/usr/bin/env python3
"""Nightly summary files: per-shard writes, merged daily JSON, conflict repair.

Each matrix shard used to copy its collector summary onto the same
data/runs/nightly/summary-YYYY-MM-DD.json path. The next shard then conflicted
on rebase, and the publish loop staged the unresolved markers. Shards now write
summary-YYYY-MM-DD.shard-I.json and rebuild the canonical daily file from every
shard file present. Conflicted JSON is recovered by reconstructing each side of
the git markers and merging the shard objects.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

CANONICAL_RE = re.compile(r"^summary-(\d{4}-\d{2}-\d{2})\.json$")
SHARD_RE = re.compile(r"^summary-(\d{4}-\d{2}-\d{2})\.shard-(\d+)\.json$")
MARKER_PREFIXES = ("<<<<<<<", "=======", ">>>>>>>")

SUM_KEYS = (
    "tickers_requested",
    "already_present",
    "tickers_written",
    "skipped_thin",
    "preliminary",
    "headlines_kept",
    "headlines_raw",
    "news_errors",
    "sec_filings",
    "sec_errors",
    "bullish",
    "bearish",
    "neutral",
    "llm_tokens",
)
HTTP_KEYS = ("requests", "throttled", "cache_hits", "errors")
KEY_ORDER = (
    "status",
    "as_of",
    "generated_at",
    "harness",
    "method",
    "backfill",
    "early_close",
    "tickers_requested",
    "already_present",
    "tickers_written",
    "skipped_thin",
    "preliminary",
    "headlines_kept",
    "headlines_raw",
    "news_errors",
    "sec_filings",
    "sec_errors",
    "bullish",
    "bearish",
    "neutral",
    "avg_sentiment",
    "market_context",
    "http",
    "runtime_s",
    "llm_tokens",
    "failures",
)


def has_conflict_markers(text: str) -> bool:
    return any(line.startswith(MARKER_PREFIXES) for line in text.splitlines())


def _parse_conflict(lines: list[str], i: int) -> tuple[str, str, int]:
    if not lines[i].startswith("<<<<<<<"):
        raise ValueError("expected conflict start")
    i += 1
    ours: list[str] = []
    theirs: list[str] = []
    depth = 1
    target = ours
    while i < len(lines):
        line = lines[i]
        if line.startswith("<<<<<<<"):
            depth += 1
            target.append(line)
        elif line.startswith(">>>>>>>") and depth > 1:
            depth -= 1
            target.append(line)
        elif line.startswith("=======") and depth == 1:
            target = theirs
        elif line.startswith(">>>>>>>") and depth == 1:
            return "".join(ours), "".join(theirs), i + 1
        else:
            target.append(line)
        i += 1
    raise ValueError("unclosed conflict marker")


def extract_side(text: str, side: str) -> str:
    """Rebuild one side of every conflict, leaving nested markers intact."""
    if side not in {"ours", "theirs"}:
        raise ValueError(side)
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    i = 0
    while i < len(lines):
        if lines[i].startswith("<<<<<<<"):
            ours, theirs, i = _parse_conflict(lines, i)
            out.append(ours if side == "ours" else theirs)
        else:
            out.append(lines[i])
            i += 1
    return "".join(out)


def conflict_leaves(text: str) -> list[str]:
    """Return every fully resolved leaf text from nested conflict markers."""
    if not has_conflict_markers(text):
        return [text]
    leaves: list[str] = []
    seen: set[str] = set()
    for part in (extract_side(text, "ours"), extract_side(text, "theirs")):
        for leaf in conflict_leaves(part):
            if leaf not in seen:
                seen.add(leaf)
                leaves.append(leaf)
    return leaves


def load_json_text(text: str):
    if has_conflict_markers(text):
        raise ValueError("JSON contains git conflict markers")
    return json.loads(text)


def dump_json(obj) -> str:
    return json.dumps(obj, indent=2) + "\n"


def ordered_summary(summary: dict) -> dict:
    out = {k: summary[k] for k in KEY_ORDER if k in summary}
    for k, v in summary.items():
        if k not in out and k != "shard":
            out[k] = v
    return out


def merge_summaries(summaries: list[dict]) -> dict:
    """Combine shard summaries for one session into one daily summary."""
    if not summaries:
        raise ValueError("no summaries to merge")
    cleaned = []
    for item in summaries:
        row = dict(item)
        row.pop("shard", None)
        cleaned.append(row)
    if len(cleaned) == 1:
        return ordered_summary(cleaned[0])
    ordered = sorted(cleaned, key=lambda s: s.get("generated_at") or "")
    latest = ordered[-1]
    merged = dict(latest)
    for key in SUM_KEYS:
        if any(key in s for s in cleaned):
            merged[key] = sum(int(s.get(key) or 0) for s in cleaned)
    merged["runtime_s"] = round(sum(float(s.get("runtime_s") or 0) for s in cleaned), 1)
    http: dict = {}
    for key in HTTP_KEYS:
        if any(key in (s.get("http") or {}) for s in cleaned):
            http[key] = sum(int((s.get("http") or {}).get(key) or 0) for s in cleaned)
    if http:
        merged["http"] = http
    scored = []
    for s in cleaned:
        n = int(s.get("bullish") or 0) + int(s.get("bearish") or 0) + int(s.get("neutral") or 0)
        scored.append((s, n))
    total_scored = sum(n for _, n in scored)
    if total_scored:
        merged["avg_sentiment"] = round(
            sum(float(s.get("avg_sentiment") or 0) * n for s, n in scored) / total_scored, 3
        )
    failures: list[str] = []
    seen: set[str] = set()
    for s in ordered:
        for item in s.get("failures") or []:
            if item not in seen:
                seen.add(item)
                failures.append(item)
    merged["failures"] = failures
    statuses = {s.get("status") for s in cleaned}
    if "throttled" in statuses:
        merged["status"] = "throttled"
    elif statuses == {"ok"}:
        merged["status"] = "ok"
    merged["generated_at"] = latest.get("generated_at")
    merged["market_context"] = latest.get("market_context") or {}
    as_of = {s.get("as_of") for s in cleaned}
    if len(as_of) != 1:
        raise ValueError(f"cannot merge summaries for different sessions: {sorted(as_of)}")
    return ordered_summary(merged)


def recover_summary_text(text: str) -> dict:
    leaves = conflict_leaves(text)
    parsed = [json.loads(leaf) for leaf in leaves]
    return merge_summaries(parsed)


def recover_cost_text(text: str) -> dict:
    rows = []
    seen: set[str] = set()
    for leaf in conflict_leaves(text):
        payload = json.loads(leaf)
        for row in payload.get("rows") or []:
            key = json.dumps(row, sort_keys=True)
            if key not in seen:
                seen.add(key)
                rows.append(row)
    rows.sort(key=lambda r: (r.get("timestamp") or "", r.get("run_id") or ""))
    # The three shards of one workflow run shared a run id, so give each
    # recovered row a stable shard suffix.
    if len(rows) > 1:
        ids = {r.get("run_id") for r in rows}
        if len(ids) == 1:
            base = rows[0].get("run_id") or "run"
            for i, row in enumerate(rows):
                row["run_id"] = f"{base}-shard-{i}"
    return {"rows": rows}


def shard_index(shard: str) -> int:
    return int(str(shard).split("/", 1)[0])


def shard_filename(as_of: str, shard: str | int) -> str:
    idx = shard if isinstance(shard, int) else shard_index(shard)
    return f"summary-{as_of}.shard-{idx}.json"


def canonical_filename(as_of: str) -> str:
    return f"summary-{as_of}.json"


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_json(obj), encoding="utf-8")


def read_summary(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if has_conflict_markers(text):
        return recover_summary_text(text)
    return json.loads(text)


def shard_files_for(directory: Path, as_of: str) -> list[Path]:
    return sorted(directory.glob(f"summary-{as_of}.shard-*.json"))


def rebuild_date(directory: Path, as_of: str) -> Path | None:
    shards = shard_files_for(directory, as_of)
    canonical = directory / canonical_filename(as_of)
    if shards:
        merged = merge_summaries([read_summary(p) for p in shards])
        write_json(canonical, merged)
        return canonical
    if canonical.is_file():
        text = canonical.read_text(encoding="utf-8")
        if has_conflict_markers(text):
            write_json(canonical, recover_summary_text(text))
        else:
            json.loads(text)
        return canonical
    return None


def dates_in(directory: Path) -> list[str]:
    dates: set[str] = set()
    if not directory.is_dir():
        return []
    for path in directory.glob("summary-*.json"):
        m = CANONICAL_RE.match(path.name) or SHARD_RE.match(path.name)
        if m:
            dates.add(m.group(1))
    return sorted(dates)


def rebuild_dir(directory: Path) -> list[Path]:
    written = []
    for as_of in dates_in(directory):
        path = rebuild_date(directory, as_of)
        if path is not None:
            written.append(path)
    return written


def publish_summary(src: Path, dest_dir: Path, shard: str | None = None) -> Path:
    summary = json.loads(src.read_text(encoding="utf-8"))
    as_of = summary["as_of"]
    dest_dir.mkdir(parents=True, exist_ok=True)
    if shard:
        summary = dict(summary)
        summary["shard"] = shard
        write_json(dest_dir / shard_filename(as_of, shard), summary)
        rebuilt = rebuild_date(dest_dir, as_of)
        assert rebuilt is not None
        return rebuilt
    dest = dest_dir / canonical_filename(as_of)
    write_json(dest, ordered_summary(summary))
    return dest


def repair_cost_file(path: Path) -> bool:
    text = path.read_text(encoding="utf-8")
    if not has_conflict_markers(text):
        json.loads(text)
        return False
    write_json(path, recover_cost_text(text))
    return True


def repair_runs(runs_dir: Path) -> dict:
    repaired = {"summaries": [], "costs": []}
    nightly = runs_dir / "nightly"
    if nightly.is_dir():
        for path in sorted(nightly.glob("summary-*.json")):
            text = path.read_text(encoding="utf-8")
            if has_conflict_markers(text):
                write_json(path, recover_summary_text(text))
                repaired["summaries"].append(str(path))
        rebuild_dir(nightly)
    cost_dir = runs_dir / "cost"
    if cost_dir.is_dir():
        for path in sorted(cost_dir.glob("*.json")):
            if repair_cost_file(path):
                repaired["costs"].append(str(path))
    return repaired


def validate_json_file(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    if has_conflict_markers(text):
        raise ValueError(f"{path} contains git conflict markers")
    json.loads(text)


def validate_runs(runs_dir: Path) -> None:
    if not runs_dir.is_dir():
        return
    errors = []
    for path in sorted(runs_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix not in {".json", ".jsonl"}:
            text = path.read_text(encoding="utf-8", errors="ignore")
            if has_conflict_markers(text):
                errors.append(f"{path} contains git conflict markers")
            continue
        try:
            if path.suffix == ".jsonl":
                text = path.read_text(encoding="utf-8")
                if has_conflict_markers(text):
                    raise ValueError("conflict markers")
                for line in text.splitlines():
                    if line.strip():
                        json.loads(line)
            else:
                validate_json_file(path)
        except (ValueError, json.JSONDecodeError) as exc:
            errors.append(f"{path}: {exc}")
    if errors:
        raise ValueError("invalid run files:\n" + "\n".join(errors))


def resolve_run_conflicts(runs_dir: Path) -> None:
    """Repair conflicted summaries and cost rows, rebuild views, then validate."""
    repair_runs(runs_dir)
    nightly = runs_dir / "nightly"
    if nightly.is_dir():
        rebuild_dir(nightly)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from harness import costs  # noqa: WPS433

    costs.rebuild(runs_dir)
    validate_runs(runs_dir)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    pub = sub.add_parser("publish", help="write a collector summary into data/runs")
    pub.add_argument("--src", required=True)
    pub.add_argument("--dir", required=True)
    pub.add_argument("--shard", default="")

    reb = sub.add_parser("rebuild", help="rebuild canonical daily summaries from shard files")
    reb.add_argument("--dir", required=True)

    rep = sub.add_parser("repair", help="repair conflicted summary and cost JSON")
    rep.add_argument("--runs", required=True)

    val = sub.add_parser("validate", help="fail if any run file has markers or invalid JSON")
    val.add_argument("--runs", required=True)

    res = sub.add_parser("resolve", help="repair conflicts, rebuild cost views, validate")
    res.add_argument("--runs", required=True)

    args = ap.parse_args(argv)
    if args.cmd == "publish":
        publish_summary(Path(args.src), Path(args.dir), args.shard or None)
        return 0
    if args.cmd == "rebuild":
        rebuild_dir(Path(args.dir))
        return 0
    if args.cmd == "repair":
        repair_runs(Path(args.runs))
        return 0
    if args.cmd == "validate":
        validate_runs(Path(args.runs))
        return 0
    if args.cmd == "resolve":
        resolve_run_conflicts(Path(args.runs))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
