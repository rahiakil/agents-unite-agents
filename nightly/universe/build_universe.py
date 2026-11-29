#!/usr/bin/env python3
"""Build the tiered ticker universe for the zero-token collector.

Public, keyless sources only:
  * S&P 500: nightly/sp500.csv (kept as is, tier sp500)
  * Nasdaq-100 extras, S&P MidCap 400, S&P SmallCap 600: Wikipedia constituent
    tables (List_of_NASDAQ-100_companies, List_of_S%26P_400_companies,
    List_of_S%26P_600_companies)
  * CIKs and the rest of US-listed names: SEC company_tickers_exchange.json

Writes nightly/universe/<tier>.csv and nightly/universe/all.csv with the columns
ticker,name,sector,sub_industry,cik,tier. A ticker is listed once, in its
highest tier (sp500 > ndx > sp400 > sp600 > us_other). Run it by hand or from
the monthly universe refresh; the CSVs are committed so every run is
reproducible from the repo alone.

  python nightly/universe/build_universe.py            # tiers 1 to 4
  python nightly/universe/build_universe.py --us-other # also tier 5
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
NIGHTLY = HERE.parent
WIKI = "https://en.wikipedia.org/wiki/"
SEC = "https://www.sec.gov/files/company_tickers_exchange.json"
COLS = ["ticker", "name", "sector", "sub_industry", "cik", "tier"]
TIERS = ["sp500", "ndx", "sp400", "sp600", "us_other"]


def get(url: str, ua: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": ua})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def norm(t: str) -> str:
    return re.sub(r"\s+", "", str(t)).upper().replace("-", ".")


def wiki_table(page: str, ua: str, want: str) -> list[dict]:
    import pandas as pd  # only needed when rebuilding the lists
    html = get(WIKI + page, ua).decode("utf-8", "replace")
    for t in pd.read_html(io.StringIO(html)):
        cols = [str(c) for c in t.columns]
        if want in cols and len(t) > 50:
            return t.to_dict("records")
    raise SystemExit(f"no constituents table on {page}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--us-other", action="store_true", help="also write tier us_other (all other SEC-listed NYSE/Nasdaq names)")
    args = ap.parse_args()
    ua_sec = os.environ.get("SEC_CONTACT") or "Parag Paul parag@rigai.co"
    ua_wiki = "agents-unite-universe/1.0 (+https://github.com/rahiakil/agents-unite-agents)"

    sec = json.loads(get(SEC, ua_sec))
    f = sec["fields"]
    by_t: dict[str, dict] = {}
    for row in sec["data"]:
        r = dict(zip(f, row))
        t = norm(r["ticker"])
        if t not in by_t:
            by_t[t] = r

    def cik_for(t: str, given: str = "") -> str:
        g = re.sub(r"\D", "", str(given or ""))
        if g:
            return g.zfill(10)
        r = by_t.get(norm(t))
        return str(r["cik"]).zfill(10) if r else ""

    out: dict[str, dict] = {}
    with (NIGHTLY / "sp500.csv").open(newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            out[norm(r["ticker"])] = {**r, "ticker": norm(r["ticker"]), "tier": "sp500"}

    for r in wiki_table("List_of_NASDAQ-100_companies", ua_wiki, "Ticker"):
        t = norm(r["Ticker"])
        out.setdefault(t, {"ticker": t, "name": r["Company"], "sector": r.get("ICB Industry[2]", ""),
                           "sub_industry": r.get("ICB Subsector[2]", ""), "cik": cik_for(t), "tier": "ndx"})
    for page, tier in (("List_of_S%26P_400_companies", "sp400"), ("List_of_S%26P_600_companies", "sp600")):
        for r in wiki_table(page, ua_wiki, "Symbol"):
            t = norm(r["Symbol"])
            out.setdefault(t, {"ticker": t, "name": r["Security"], "sector": r.get("GICS Sector", ""),
                               "sub_industry": r.get("GICS Sub-Industry", ""), "cik": cik_for(t, r.get("CIK", "")),
                               "tier": tier})
    if args.us_other:
        for t, r in by_t.items():
            # Common stock on the main exchanges only: skip warrants, units, rights, preferreds.
            if r.get("exchange") not in ("NYSE", "Nasdaq") or not re.fullmatch(r"[A-Z]{1,5}(\.[AB])?", t):
                continue
            if re.search(r"\b(warrant|unit|right|preferred|depositary|acquisition corp|trust)\b", r["name"], re.I):
                continue
            out.setdefault(t, {"ticker": t, "name": r["name"].title(), "sector": "", "sub_industry": "",
                               "cik": str(r["cik"]).zfill(10), "tier": "us_other"})

    rows = sorted(out.values(), key=lambda r: (TIERS.index(r["tier"]), r["ticker"]))
    for r in rows:
        for k in COLS:
            v = r.get(k, "")
            r[k] = "" if v is None or (isinstance(v, float) and v != v) else str(v).strip()
    counts = {}
    for tier in TIERS:
        part = [r for r in rows if r["tier"] == tier]
        counts[tier] = len(part)
        if part or tier != "us_other":
            with (HERE / f"{tier}.csv").open("w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=COLS, extrasaction="ignore")
                w.writeheader()
                w.writerows(part)
    core = [r for r in rows if r["tier"] != "us_other"]
    with (HERE / "core.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(core)
    with (HERE / "all.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    missing = sum(1 for r in rows if not r["cik"])
    (HERE / "counts.json").write_text(json.dumps({"tiers": counts, "core": len(core), "all": len(rows),
                                                   "missing_cik": missing}, indent=2) + "\n")
    print(json.dumps(counts), "core", len(core), "all", len(rows), "missing_cik", missing)
    return 0


if __name__ == "__main__":
    sys.exit(main())
