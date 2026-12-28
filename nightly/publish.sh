#!/usr/bin/env bash
# Zero-token nightly publisher. Collects one or more US sessions with
# nightly/collect_nightly.py (no LLM) and lands each as a batch PR on the ledger.
#
#   SESSIONS="auto" | "2026-11-23 2026-11-24"   (default auto)
#   BACKFILL=auto|true|false                    (auto: true when run more than 12h after the close)
#   LIMIT=N                                     (optional, first N tickers)
#   DRY_RUN=true                                (collect and validate, no push)
#   MAX_PER_PR=N                                (split very large batches; default 600)
#   TICKERS=path.csv                            (default nightly/sp500.csv; nightly uses nightly/universe/core.csv)
#   WORKERS=N, SHARD=I/N                        (collector threads; optional shard of the ticker list)
#   PRELIMINARY=true                            (write price and fundamentals reports for tickers with no dated news)
#   LEDGER_TOKEN, SEC_CONTACT                   (secrets)
#
# The ledger's main requires an up-to-date branch, so every batch is built on
# the latest main and refreshed with update-branch until it merges.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
cd "$ROOT"
R="${LEDGER_REPO:-rahiakil/agents-unite}"
SLUG="${NIGHTLY_SLUG:-rahiakil-grokbot}"
GH_USER="${NIGHTLY_GH_USER:-rahiakil}"
HASH8="$(printf '%s' "$GH_USER" | tr 'A-Z' 'a-z' | sha256sum | cut -c1-8)"
WORK="${NIGHTLY_WORK:-$(mktemp -d)}"
MAX_PER_PR="${MAX_PER_PR:-600}"
PY="${PYTHON:-python3}"
export GH_TOKEN="${LEDGER_TOKEN:-${GH_TOKEN:-}}"
log() { echo "[$(date -u '+%H:%M:%SZ')] $*"; }
STATUS=0

# Relative TICKERS paths are resolved from the repo root so a later cd cannot
# hide the universe file. The nightly workflow sets TICKERS=nightly/universe/core.csv.
if [[ -n "${TICKERS:-}" ]]; then
  if [[ "$TICKERS" != /* ]]; then
    TICKERS="$ROOT/$TICKERS"
  fi
else
  TICKERS="$HERE/sp500.csv"
fi

clone() {
  rm -rf "$WORK/ledger"
  # Blobless sparse clone: the ledger grows by about 1 MB per backfilled day, so
  # only the validator code and the session folders being written are checked out.
  local url
  if [[ -d "$R" ]]; then
    url="file://$(cd "$R" && pwd)"
  elif [[ "$R" == file://* ]]; then
    url="$R"
  else
    url="https://x-access-token:${GH_TOKEN}@github.com/${R}.git"
  fi
  git clone -q --depth 50 --filter=blob:none --sparse "$url" "$WORK/ledger" || return 1
  git -C "$WORK/ledger" sparse-checkout set --no-cone '/*' '!/data/' '/data/README.md' $(for d in ${SESSIONS_FOR_CLONE:-}; do echo "/data/$d/"; done) >/dev/null || return 1
  git -C "$WORK/ledger" config user.name "Parag Paul"
  git -C "$WORK/ledger" config user.email "parag.paul@gmail.com"
}

resolve_sessions() {
  if [[ "${SESSIONS:-auto}" != "auto" ]]; then echo "$SESSIONS"; return; fi
  # Most recent completed sessions (up to 3) that are missing reports from this slug
  # on main: no batch at all, or fewer than 97% of the ticker list (a shard that
  # was throttled). The collector then only fetches the tickers still missing.
  "$PY" - "$WORK/ledger" "$SLUG" "$TICKERS" "$HERE" <<'PY'
import csv, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, sys.argv[4])
import collect_nightly as C
root, slug = Path(sys.argv[1]), sys.argv[2]
with open(sys.argv[3], newline="") as fh:
    want = sum(1 for _ in csv.DictReader(fh))
now = datetime.now(timezone.utc)
d, out = now.astimezone(C.NY).date(), []
while len(out) < 3:
    if C.is_trading_day(d) and C.close_dt(d) <= now:
        out.append(d)
    d -= timedelta(days=1)
todo = [x for x in out if len(list((root / "data" / x.isoformat()).glob(f"*/report.{slug}.md"))) < 0.97 * want]
print(" ".join(x.isoformat() for x in sorted(todo)))
PY
}

wait_merge() {  # $1 = PR url
  local url="$1" state=""
  gh pr merge -R "$R" "$url" --auto --squash >/dev/null 2>&1 || true
  for i in $(seq 1 90); do
    sleep 20
    state=$(gh pr view -R "$R" "$url" --json state,mergeStateStatus -q '.state+" "+.mergeStateStatus' 2>/dev/null)
    [[ "$state" == MERGED* || "$state" == CLOSED* ]] && break
    if [[ "$state" == *BEHIND* ]]; then gh pr update-branch -R "$R" "$url" >/dev/null 2>&1 || true; fi
    if [[ "$state" == "OPEN CLEAN" ]]; then gh pr merge -R "$R" "$url" --squash >/dev/null 2>&1 || true; fi
    if [[ "$state" == *DIRTY* ]]; then log "PR has conflicts"; break; fi
  done
  echo "$state"
}

publish_part() {  # $1 date, $2 part label, $3 file listing ticker dirs, $4 summary json
  local D="$1" PART="$2" LIST="$3" S="$4" BR="batch/${1}-${HASH8}"
  # Keep the caller in the repo root. collect_nightly.py and TICKERS are resolved
  # from there on the next session in this same run.
  (
    cd "$WORK/ledger" || exit 1
    git fetch -q --depth 50 origin main && git checkout -q -B "$BR" origin/main
    while read -r t; do mkdir -p "data/$D/$t"; cp "$WORK/out/data/$D/$t/"*".${SLUG}."* "data/$D/$t/"; done < "$LIST"
    git add "data/$D"
    local N; N="$(git diff --cached --name-only | grep -c "report\.${SLUG}\.md" || true)"
    [[ "$N" -gt 0 ]] || { log "$D$PART nothing new"; exit 0; }
    local KIND="nightly"; [[ "$("$PY" -c "import json;print(json.load(open('$S'))['backfill'])")" == "True" ]] && KIND="backfill"
    git commit -q -m "sentiment: ${KIND} $D${PART} ($N tickers, lexicon, zero-token)" \
      -m "Deterministic collector (agents-unite-agents nightly/collect_nightly.py). No LLM call. Google News RSS, Yahoo daily bars, SEC EDGAR. Generated $(date -u +%FT%TZ)."
    if [[ "${DRY_RUN:-false}" == "true" ]]; then log "dry run: would push $BR with $N reports"; exit 0; fi
    git push -q -f -u origin "$BR" || { log "push failed $BR"; exit 1; }
    local BODY; BODY="$("$PY" "$HERE/pr_body.py" "$S" "$N" "$PART")"
    local URL=""
    for k in 1 2 3 4 5; do
      URL=$(gh pr list -R "$R" --head "$BR" --state open --json url -q '.[0].url' 2>/dev/null)
      [[ "$URL" == https://* ]] && break
      URL=$(gh pr create -R "$R" --base main --head "$BR" --title "sentiment: ${KIND} $D${PART} ($N tickers, lexicon)" --body "$BODY" 2>&1 | tail -1)
      [[ "$URL" == https://github.com/* ]] && break
      log "pr create retry $k: $URL"; sleep 15
    done
    log "PR $URL"
    local STATE; STATE="$(wait_merge "$URL")"
    log "$D$PART: $STATE"
    echo "$URL $STATE" >> "$WORK/prs.txt"
    if [[ "$STATE" == MERGED* ]]; then
      git push -q origin --delete "$BR" 2>/dev/null || true
      exit 0
    fi
    exit 1
  )
}

if [[ "${SESSIONS:-auto}" == "auto" ]]; then
  SESSIONS_FOR_CLONE="$("$PY" "$HERE/recent_sessions.py" 3)"
else
  SESSIONS_FOR_CLONE="$SESSIONS"
fi
clone || { log "ledger clone failed"; exit 1; }
LIST_SESSIONS="$(resolve_sessions)"
[[ -n "$LIST_SESSIONS" ]] || { log "no session to collect"; exit 0; }
log "sessions: $LIST_SESSIONS"
: > "$WORK/prs.txt"
for D in $LIST_SESSIONS; do
  cd "$ROOT"
  rm -rf "$WORK/out"; mkdir -p "$WORK/out/data"
  [[ -d "$WORK/ledger/data/$D" ]] && cp -r "$WORK/ledger/data/$D" "$WORK/out/data/" 2>/dev/null
  BF="${BACKFILL:-auto}"
  if [[ "$BF" == "auto" ]]; then
    BF=$("$PY" -c "
import sys; sys.path.insert(0,'$HERE'); import collect_nightly as C
from datetime import date, datetime, timedelta, timezone
print('true' if datetime.now(timezone.utc) - C.close_dt(date.fromisoformat('$D')) > timedelta(hours=12) else 'false')")
  fi
  ARGS=(--session "$D" --out "$WORK/out" --slug "$SLUG" --github-user "$GH_USER" --summary "$WORK/summary-$D.json" --tickers "$TICKERS")
  [[ "$BF" == "true" ]] && ARGS+=(--backfill)
  [[ "${PRELIMINARY:-false}" == "true" ]] && ARGS+=(--preliminary)
  [[ -n "${LIMIT:-}" ]] && ARGS+=(--limit "$LIMIT")
  [[ -n "${WORKERS:-}" ]] && ARGS+=(--workers "$WORKERS")
  [[ -n "${SHARD:-}" ]] && ARGS+=(--shard "$SHARD")
  COLLECT_RC=0
  "$PY" "$HERE/collect_nightly.py" "${ARGS[@]}" | tail -45 || COLLECT_RC=${PIPESTATUS[0]}
  if [[ "$COLLECT_RC" -ne 0 ]]; then
    log "$D: collector failed with exit $COLLECT_RC"
    STATUS=1
    break
  fi
  [[ -f "$WORK/summary-$D.json" ]] && "$PY" -c "import json,sys; s=json.load(open(sys.argv[1])); print('runtime_s', s.get('runtime_s'), 'tickers', s.get('tickers_requested'), 'http', s.get('http'))" "$WORK/summary-$D.json"
  S="$WORK/summary-$D.json"
  [[ -f "$S" ]] || { log "$D: no summary (not a session?)"; continue; }
  if [[ "$("$PY" -c "import json;print(json.load(open('$S'))['status'])")" == "throttled" ]]; then
    log "$D: news source throttled; stopping without publishing"
    STATUS=3
    break
  fi
  # Cost row: lexicon only, zero tokens. Logged even when publishing fails.
  # Shard jobs share GITHUB_RUN_ID, so the run id must include the shard index.
  CARGS=(--harness "${COST_HARNESS:-nightly-script}" --provider lexicon --model lexicon-vader-fin-v1 --from-summary "$S")
  [[ "${DRY_RUN:-false}" == "true" ]] && CARGS+=(--dry-run)
  if [[ -n "${GITHUB_RUN_ID:-}" ]]; then
    RUN_ID="${COST_HARNESS:-nightly-script}-$D-gh${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT:-1}"
    [[ -n "${SHARD:-}" ]] && RUN_ID="${RUN_ID}-shard-${SHARD%%/*}"
    CARGS+=(--run-id "$RUN_ID")
  fi
  (cd "$ROOT" && PYTHONPATH=src "$PY" -m harness.costs log "${CARGS[@]}") || true
  SUMMARY_DEST="$ROOT/data/runs/${SUMMARY_DIR:-nightly}"
  mkdir -p "$SUMMARY_DEST"
  PUBLISH_ARGS=(publish --src "$S" --dir "$SUMMARY_DEST")
  [[ -n "${SHARD:-}" ]] && PUBLISH_ARGS+=(--shard "$SHARD")
  "$PY" "$HERE/summaries.py" "${PUBLISH_ARGS[@]}"
  # New report dirs only (the collector skips tickers already on main).
  ( cd "$WORK/out" && for f in data/"$D"/*/report."$SLUG".md; do
      t="$(basename "$(dirname "$f")")"
      [[ -f "$WORK/ledger/$f" ]] || echo "$t"
    done ) | sort > "$WORK/new-$D.txt"
  TOTAL=$(wc -l < "$WORK/new-$D.txt")
  log "$D: $TOTAL new reports"
  [[ "$TOTAL" -gt 0 ]] || continue
  # Validate with the ledger's own validator before pushing (CI runs it again).
  (cd "$WORK/ledger" && mkdir -p "data/$D" && while read -r t; do mkdir -p "data/$D/$t" && cp "$WORK/out/data/$D/$t/"*".${SLUG}."* "data/$D/$t/"; done < "$WORK/new-$D.txt" \
     && "$PY" scripts/validate_report.py $(sed "s#^#data/$D/#" "$WORK/new-$D.txt") | tail -2; rc=$?; git checkout -q -- . ; git clean -qfd data/; exit $rc) \
     || { log "$D: local validation failed"; STATUS=1; continue; }
  split -l "$MAX_PER_PR" -d "$WORK/new-$D.txt" "$WORK/part-$D-"
  PARTS=( "$WORK"/part-"$D"-* ); I=0
  for P in "${PARTS[@]}"; do
    I=$((I + 1)); LABEL=""; [[ ${#PARTS[@]} -gt 1 ]] && LABEL=" part $I of ${#PARTS[@]}"
    publish_part "$D" "$LABEL" "$P" "$S" || { STATUS=1; break; }
  done
done
cat "$WORK/prs.txt"
exit "$STATUS"
