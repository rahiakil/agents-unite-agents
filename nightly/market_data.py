"""Free, keyless market context for one ticker on one session date D.

Everything here is point-in-time: only data dated (or filed) on or before D is
used, so a backfilled report shows what was public on D, not what is known now.

  * Company profile: SIC code and industry, exchange, fiscal year end
    (SEC submissions JSON, data.sec.gov/submissions/CIK##########.json).
  * Filing calendar: last 10-Q / 10-K, last earnings 8-K (item 2.02), Form 4
    counts over 30 and 90 days (same submissions JSON).
  * Insider trades: open-market buys (code P) and sales (code S) from the
    Form 4 XML filed in the 7 days to D (www.sec.gov/Archives), at most 8 per
    ticker per night.
  * Fundamentals from SEC XBRL companyfacts (data.sec.gov/api/xbrl/companyfacts)
    limited to facts with filed <= D: revenue and net income (latest quarter
    and trailing twelve months), diluted EPS (TTM), shares outstanding, cash,
    long-term debt. Derived: market cap = close x shares, P/E = close / TTM EPS.
  * Dividends and splits from Yahoo chart events, volume vs 20-session average.

No opinions and no model output. Every block carries the URL it came from.
"""
from __future__ import annotations

import gzip
import json
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

C = None  # the collect_nightly module; set by collect_nightly at import (shared limits and stats)

COMPANYFACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
CONCEPTS = {
    "revenue": [("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax", "USD"), ("us-gaap", "Revenues", "USD"),
                ("us-gaap", "SalesRevenueNet", "USD"), ("us-gaap", "RevenueFromContractWithCustomerIncludingAssessedTax", "USD"),
                ("us-gaap", "RevenuesNetOfInterestExpense", "USD"), ("us-gaap", "InterestAndDividendIncomeOperating", "USD")],
    "net_income": [("us-gaap", "NetIncomeLoss", "USD"), ("us-gaap", "ProfitLoss", "USD"),
                   ("us-gaap", "NetIncomeLossAvailableToCommonStockholdersBasic", "USD")],
    "eps_diluted": [("us-gaap", "EarningsPerShareDiluted", "USD/shares"), ("us-gaap", "EarningsPerShareBasic", "USD/shares"),
                    ("us-gaap", "EarningsPerShareBasicAndDiluted", "USD/shares")],
    "shares_outstanding": [("dei", "EntityCommonStockSharesOutstanding", "shares"),
                           ("us-gaap", "CommonStockSharesOutstanding", "shares")],
    "cash": [("us-gaap", "CashAndCashEquivalentsAtCarryingValue", "USD"),
             ("us-gaap", "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents", "USD"), ("us-gaap", "Cash", "USD")],
    "long_term_debt": [("us-gaap", "LongTermDebt", "USD"), ("us-gaap", "LongTermDebtNoncurrent", "USD"),
                       ("us-gaap", "LongTermDebtAndCapitalLeaseObligations", "USD")],
}
DURATION = {"revenue", "net_income", "eps_diluted"}


def _sec_headers() -> dict | None:
    ua = C.sec_user_agent()
    return {"User-Agent": ua, "Accept": "application/json"} if ua else None


def _days(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


# ---------------------------------------------------------------- XBRL facts
def compact_facts(raw: dict) -> dict:
    """Keep only the concepts used here: {key: {"concept": str, "facts": [[start,end,val,filed,form]]}}."""
    out = {}
    facts = raw.get("facts", {})
    for key, cands in CONCEPTS.items():
        entries = []
        for tax, name, unit in cands:
            rows = facts.get(tax, {}).get(name, {}).get("units", {}).get(unit, [])
            for r in rows:
                if r.get("end") and r.get("filed") and r.get("val") is not None:
                    entries.append([r.get("start") or "", r["end"], r["val"], r["filed"], r.get("form", ""), f"{tax}:{name}"])
        out[key] = entries
    out["_entity"] = raw.get("entityName", "")
    return out


def load_facts(cik: str, cache: Path | None, need_after: str | None) -> tuple[dict | None, str | None]:
    """Compact facts, from the disk cache when it is newer than the last 10-Q/10-K (need_after)."""
    hdr = _sec_headers()
    if not cik or not hdr:
        return None, "no cik or sec contact"
    c10 = cik.zfill(10)
    cp = cache / "xbrl" / f"{c10}.json" if cache else None
    if cp and cp.is_file():
        try:
            d = json.loads(cp.read_text())
            if not need_after or d.get("_fetched", "") >= need_after:
                return d, None
        except Exception:  # noqa: BLE001
            pass
    try:
        body = C.http_get(COMPANYFACTS.format(cik=c10), headers={**hdr, "Accept-Encoding": "gzip"}, cache=None, timeout=60)
        if body[:2] == b"\x1f\x8b":
            body = gzip.decompress(body)
        d = compact_facts(json.loads(body))
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "404" in msg:
            return {"_fetched": datetime.now(timezone.utc).date().isoformat(), "_none": True}, None
        return None, msg[:160]
    d["_fetched"] = datetime.now(timezone.utc).date().isoformat()
    if cp:
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text(json.dumps(d, separators=(",", ":")))
    return d, None


def _visible(entries: list, d: str) -> list:
    """Facts filed on or before d; one value per (start, end), the latest filed wins."""
    best: dict = {}
    for e in entries:
        if e[3] > d:
            continue
        k = (e[0], e[1])
        if k not in best or e[3] >= best[k][3]:
            best[k] = e
    return list(best.values())


def _r(v):
    return round(v, 4) if isinstance(v, float) else v


def duration_metrics(entries: list, d: str) -> dict:
    rows = [e for e in _visible(entries, d) if e[0]]
    if not rows:
        return {}
    for e in rows:
        e.append(_days(e[0], e[1]))  # e[6] = days
    annual = [e for e in rows if 350 <= e[6] <= 380]
    quarters = [e for e in rows if 80 <= e[6] <= 100]
    out = {}
    if quarters:
        q = max(quarters, key=lambda e: (e[1], e[3]))
        out.update(latest_quarter_end=q[1], latest_quarter=q[2], latest_quarter_filed=q[3], concept=q[5])
    latest = max((e for e in rows if e[6] >= 80), key=lambda e: (e[1], e[6]), default=None)
    if latest is None:
        return out
    if annual and 350 <= latest[6] <= 380 and out.get("latest_quarter_end", "") < latest[1]:
        # Fourth quarters are not filed as 3-month facts: Q4 = fiscal year - 9-month YTD.
        nine = [e for e in rows if e[0] == latest[0] and 260 <= e[6] <= 290]
        if nine:
            n = max(nine, key=lambda e: e[3])
            out.update(latest_quarter_end=latest[1], latest_quarter=_r(latest[2] - n[2]), latest_quarter_filed=latest[3],
                       latest_quarter_basis=f"FY to {latest[1]} minus 9M to {n[1]}", concept=latest[5])
    ttm = None
    if 350 <= latest[6] <= 380:
        ttm, basis = latest[2], f"FY ended {latest[1]}"
    elif annual:
        fy = max((a for a in annual if a[1] < latest[1]), key=lambda e: e[1], default=None)
        if fy:
            ytd = [e for e in rows if e[1] == latest[1] and abs(_days(fy[1], e[0]) - 1) <= 7]
            if ytd:
                y = max(ytd, key=lambda e: e[6])
                prior = [e for e in rows if abs(_days(e[1], y[1]) - 365) <= 8 and abs(e[6] - y[6]) <= 10]
                if prior:
                    p = max(prior, key=lambda e: e[3])
                    ttm, basis = fy[2] + y[2] - p[2], f"FY {fy[1]} + YTD {y[1]} - YTD {p[1]}"
    if ttm is not None:
        out.update(ttm=_r(ttm), ttm_end=latest[1], ttm_basis=basis)
    out.setdefault("concept", latest[5])
    return out


def instant_metric(entries: list, d: str, sum_same_end: bool = False) -> dict:
    rows = _visible(entries, d)
    if not rows:
        return {}
    end = max(e[1] for e in rows)
    same = [e for e in rows if e[1] == end]
    if sum_same_end:
        # Share classes are reported as separate facts with the same end date.
        by_concept: dict = {}
        for e in same:
            by_concept.setdefault(e[5], []).append(e)
        concept, grp = max(by_concept.items(), key=lambda kv: len(kv[1]))
        vals = {}
        for e in grp:
            vals[(e[2], e[3])] = e[2]
        val = sum(set(vals.values())) if len(grp) > 1 else grp[0][2]
        return {"value": val, "as_of": end, "filed": max(e[3] for e in grp), "concept": concept}
    e = max(same, key=lambda e: e[3])
    return {"value": e[2], "as_of": end, "filed": e[3], "concept": e[5]}


def fundamentals(facts: dict | None, d: date, close: float | None, cik: str) -> dict:
    if not facts or facts.get("_none"):
        return {}
    ds = d.isoformat()
    out: dict = {"source_url": COMPANYFACTS.format(cik=cik.zfill(10)), "point_in_time": f"facts filed on or before {ds}"}
    for key in CONCEPTS:
        ents = [list(e) for e in facts.get(key, [])]
        if not ents:
            continue
        m = duration_metrics(ents, ds) if key in DURATION else instant_metric(ents, ds, sum_same_end=key == "shares_outstanding")
        if m:
            out[key] = m
    sh = out.get("shares_outstanding", {}).get("value")
    eps = out.get("eps_diluted", {}).get("ttm")
    if close and sh:
        out["market_cap"] = round(close * sh)
        rev = out.get("revenue", {}).get("ttm")
        ni, eps_v = out.get("net_income", {}).get("ttm"), out.get("eps_diluted", {}).get("ttm")
        implied = ni / eps_v if ni and eps_v and eps_v > 0 and ni > 0 else None
        if (implied and not 0.33 < sh / implied < 3) or (rev and out["market_cap"] < 0.01 * rev):
            # Usually a dual-class issuer that reports only one class on the cover page.
            out["market_cap"] = None
            out["market_cap_note"] = "share count looks like a single share class; market cap not derived"
    if close and eps and eps > 0:
        out["pe_ttm"] = round(close / eps, 2)
    elif eps is not None and eps <= 0:
        out["pe_ttm"] = None
        out["pe_note"] = "TTM EPS is zero or negative"
    return out


# ---------------------------------------------------------------- submissions
def submissions(cik: str, cache: Path | None) -> tuple[dict | None, str | None]:
    hdr = _sec_headers()
    if not cik or not hdr:
        return None, None
    try:
        return json.loads(C.http_get(SUBMISSIONS.format(cik=cik.zfill(10)), headers=hdr, cache=cache)), None
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)[:160]


def filing_calendar(sub: dict, d: date) -> dict:
    rec = sub.get("filings", {}).get("recent", {})
    ds = d.isoformat()
    d30, d90, d7 = (d - timedelta(days=30)).isoformat(), (d - timedelta(days=90)).isoformat(), (d - timedelta(days=7)).isoformat()
    out = {"form4_30d": 0, "form4_90d": 0}
    form4_window = []
    cik = int(sub.get("cik") or 0)
    for i, form in enumerate(rec.get("form", [])):
        fd = rec["filingDate"][i]
        if fd > ds:
            continue
        acc = rec["accessionNumber"][i]
        doc = rec["primaryDocument"][i] if rec.get("primaryDocument") else ""
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{doc}"
        if form in ("10-Q", "10-K") and form not in out:
            out[form] = {"filing_date": fd, "report_date": rec.get("reportDate", [""] * (i + 1))[i], "url": url}
        items = rec.get("items", [""] * (i + 1))[i] or ""
        if form == "8-K" and "2.02" in items and "earnings_8k" not in out:
            out["earnings_8k"] = {"filing_date": fd, "items": items, "url": url}
        if form == "4":
            if fd >= d30:
                out["form4_30d"] += 1
            if fd >= d90:
                out["form4_90d"] += 1
            if fd >= d7 and len(form4_window) < 8:
                form4_window.append({"filing_date": fd, "url": re.sub(r"/xslF345X\d+/", "/", url)})
    if out["form4_90d"] and rec.get("filingDate") and min(rec["filingDate"]) > d90:
        out["form4_note"] = "recent filings list is truncated; counts are lower bounds"
    out["_form4_window"] = form4_window
    return out


def insider_trades(form4: list, cache: Path | None) -> dict:
    hdr = _sec_headers()
    out = {"filings": 0, "buys": 0, "sells": 0, "shares_bought": 0.0, "shares_sold": 0.0, "value_bought": 0.0,
           "value_sold": 0.0, "urls": []}
    if not hdr:
        return out
    for f in form4:
        try:
            root = ET.fromstring(C.http_get(f["url"], headers={"User-Agent": hdr["User-Agent"]}, cache=cache))
        except Exception:  # noqa: BLE001
            continue
        out["filings"] += 1
        out["urls"].append(f["url"])
        for tx in root.iter("nonDerivativeTransaction"):
            code = (tx.findtext("transactionCoding/transactionCode") or "").strip()
            try:
                sh = float(tx.findtext("transactionAmounts/transactionShares/value") or 0)
                px = float(tx.findtext("transactionAmounts/transactionPricePerShare/value") or 0)
            except ValueError:
                continue
            if code == "P":
                out["buys"] += 1
                out["shares_bought"] += sh
                out["value_bought"] += sh * px
            elif code == "S":
                out["sells"] += 1
                out["shares_sold"] += sh
                out["value_sold"] += sh * px
    for k in ("shares_bought", "shares_sold", "value_bought", "value_sold"):
        out[k] = round(out[k])
    out["net_shares"] = out["shares_bought"] - out["shares_sold"]
    out["net_value"] = out["value_bought"] - out["value_sold"]
    out["window"] = "Form 4 filed in the 7 days to the session date, open-market codes P and S only"
    return out


# ---------------------------------------------------------------- price extras
def price_extras(rows: list, events: dict, d: date) -> dict:
    """rows: (date, close, volume, high, low) dated <= d; events: chart events dict."""
    out: dict = {}
    vols = [r[2] for r in rows[-21:-1] if r[2]]
    if vols and rows and rows[-1][2]:
        avg = sum(vols) / len(vols)
        out["volume_avg_20d"] = round(avg)
        out["volume_vs_avg_20d"] = round(rows[-1][2] / avg, 2) if avg else None
    if len(rows) >= 21:
        out["return_20d_pct"] = round((rows[-1][1] / rows[-21][1] - 1) * 100, 2)
    if len(rows) >= 6:
        out["return_5d_pct"] = round((rows[-1][1] / rows[-6][1] - 1) * 100, 2)
    y0 = d - timedelta(days=365)
    divs = sorted((datetime.fromtimestamp(int(v["date"]), C.NY).date(), v.get("amount"))
                  for v in (events.get("dividends") or {}).values())
    divs = [x for x in divs if x[0] <= d]
    if divs:
        last = divs[-1]
        out["dividend_last"] = {"ex_date": last[0].isoformat(), "amount": round(last[1], 4) if last[1] else None}
        ttm = [a for dt, a in divs if dt > y0 and a]
        out["dividends_ttm"] = round(sum(ttm), 4)
        if rows and ttm:
            out["dividend_yield_ttm_pct"] = round(sum(ttm) / rows[-1][1] * 100, 2)
    spl = sorted((datetime.fromtimestamp(int(v["date"]), C.NY).date(), v.get("splitRatio") or
                  f"{v.get('numerator')}:{v.get('denominator')}") for v in (events.get("splits") or {}).values())
    spl = [x for x in spl if x[0] <= d]
    if spl:
        out["split_last"] = {"date": spl[-1][0].isoformat(), "ratio": spl[-1][1]}
    return out


def collect(u: dict, d: date, close: float | None, chart: tuple[list, dict] | None, shared: Path | None) -> dict:
    """All extra context for one ticker. Never raises; errors are recorded."""
    md: dict = {"errors": []}
    try:
        if chart:
            rows, events = chart
            md["price"] = price_extras([r for r in rows if r[0] <= d], events, d)
    except Exception as exc:  # noqa: BLE001
        md["errors"].append(f"price extras: {str(exc)[:100]}")
    cik = u.get("cik", "")
    if not cik:
        return md
    sub, err = submissions(cik, shared)
    if err:
        md["errors"].append(f"submissions: {err}")
    if sub:
        md["company"] = {"sic": sub.get("sic"), "industry": sub.get("sicDescription"), "exchanges": sub.get("exchanges"),
                         "fiscal_year_end": sub.get("fiscalYearEnd"), "state": sub.get("stateOfIncorporation"),
                         "source_url": SUBMISSIONS.format(cik=cik.zfill(10))}
        cal = filing_calendar(sub, d)
        f4 = cal.pop("_form4_window")
        md["filings"] = cal
        if f4:
            md["insider"] = insider_trades(f4, shared)
        last_periodic = max([cal[k]["filing_date"] for k in ("10-Q", "10-K") if k in cal] or [""])
        facts, ferr = load_facts(cik, shared, last_periodic or None)
        if ferr:
            md["errors"].append(f"xbrl: {ferr}")
        fu = fundamentals(facts, d, close, cik)
        if fu:
            md["fundamentals"] = fu
    if not md["errors"]:
        md.pop("errors")
    return md
