#!/usr/bin/env python3
"""Benchmark a variant's recorded P&L against the Cboe S&P 500 Iron Condor Index.

WHY THIS EXISTS
---------------
Until now a variant's record had no reference point. "`bl` is down $432 over 55
days" is uninterpretable on its own: it does not say whether the structure is
being traded badly, or whether the structure itself earns nothing.

CNDR is the Cboe S&P 500 Iron Condor Index. Per Cboe's own methodology it sells
a monthly SPX put at delta ~ -0.20 and call at ~ +0.20, buys the ~ +/-0.05
wings, rolls the third Friday, and holds one-month T-bills equal to TEN TIMES
the maximum possible loss. Crucially it prices every option at the **bid-ask
average with no transaction costs**.

That makes it the right benchmark for A/B/C and the wrong thing to copy:

* same structure, so it controls for regime -- a bad year for short strangles
  is a bad year for CNDR too, which no dry-run shadow of our own can tell us;
* zero costs and mid pricing, so it is an **UPPER BOUND**. Any gap between a
  variant and CNDR that is not explained by tenor is execution cost, and our own
  measured stop-close slippage (mean +$68, +$160 on stop_loss exits) is exactly
  the term CNDR omits;
* it is published by the exchange with 40 years of daily history, so it is one
  of the very few option-selling records that is not a creator's own backtest.

Measured from Cboe's data 2026-12-15: CNDR returned 7.09%/yr over its
BACKTESTED era (1986-06-20 -> 2015-08-03) and **0.84%/yr over its 11.4 LIVE
years**, 0.28%/yr since 2010 -- below cash, with a negative option leg once the
T-bill carry is removed. Treat a variant that merely matches CNDR as having
matched an index that does not beat cash.

DELIBERATE NON-GOALS
--------------------
* **Non-gating.** This prints; it never fails a unit. A benchmark must not be
  able to fail the nightly check that gates real money.
* **No invented denominator.** Without ``--capital`` this reports CNDR's
  percentage and the variant's dollars side by side and refuses to combine
  them. A capital base this script guessed would be a fabricated comparison,
  and ``daily_summaries`` does not record one.
* **Not a like-for-like return comparison.** CNDR is monthly, cash-collateralised
  at 10x max loss, and unlevered; our variants are 0DTE at 1-7 contracts. The
  caveats are printed WITH every number for that reason.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import math
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent

CNDR_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/CNDR_History.csv"
CACHE_PATH = REPO_ROOT / "data" / "benchmarks" / "cndr_history.csv"

#: Cboe published CNDR live from this date; everything earlier is Cboe's own
#: backtest, disclosed as such in the methodology. Reporting the two eras
#: together would blend a backtest into a live record -- the single defect this
#: whole benchmark exists to expose.
CNDR_LIVE_FROM = dt.date(2015, 8, 3)

#: Refuse a cache older than this many days rather than silently benchmarking
#: against a stale index. Chosen so a weekly cron is always fresh enough.
DEFAULT_MAX_CACHE_AGE_DAYS = 14

Series = List[Tuple[dt.date, float]]


# ---------------------------------------------------------------- index data

def parse_cndr_csv(text: str) -> Series:
    """Parse Cboe's two-column DATE,CNDR history into a sorted series.

    Rows that do not parse are skipped rather than raising: Cboe's files carry
    occasional blank trailing lines, and one bad row must not cost us the
    other ten thousand.
    """
    rows: Series = []
    for rec in csv.DictReader(io.StringIO(text)):
        raw_date = (rec.get("DATE") or "").strip()
        value_keys = [k for k in rec if k and k.strip().upper() != "DATE"]
        if not raw_date or not value_keys:
            continue
        try:
            day = dt.datetime.strptime(raw_date, "%m/%d/%Y").date()
            level = float(rec[value_keys[0]])
        except (ValueError, TypeError):
            continue
        if level > 0:
            rows.append((day, level))
    rows.sort()
    return rows


def fetch_cndr(url: str = CNDR_URL, timeout: float = 30.0) -> Optional[str]:
    """Download the index history, or None if it cannot be reached.

    Returns None rather than raising so a network outage degrades to
    ``UNAVAILABLE`` instead of a traceback in a nightly unit.
    """
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "calypso-benchmark"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            if getattr(resp, "status", 200) != 200:
                return None
            return resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError):
        return None


def load_cndr(
    cache: Optional[Path] = None,
    *,
    refresh: bool = False,
    max_age_days: int = DEFAULT_MAX_CACHE_AGE_DAYS,
    today: Optional[dt.date] = None,
    fetcher=None,
) -> Tuple[Optional[Series], str]:
    """Return ``(series, provenance)``; series is None when unavailable.

    ``provenance`` is always a human-readable sentence, because "we could not
    look" must never render the same as "we looked and it is zero" -- the
    lesson the 2026-11-24 feed audit paid for.

    ``cache`` and ``fetcher`` resolve from the module globals at CALL time, not
    as default arguments. A default argument binds at import, which made
    ``CACHE_PATH`` and ``fetch_cndr`` silently un-overridable -- caught when a
    unit test that patched both still reached the live Cboe endpoint and read
    the real on-disk cache.
    """
    cache = CACHE_PATH if cache is None else cache
    fetcher = fetch_cndr if fetcher is None else fetcher
    today = today or dt.date.today()
    text: Optional[str] = None
    source = ""

    stale = True
    if cache.exists():
        age = (today - dt.date.fromtimestamp(cache.stat().st_mtime)).days
        stale = age > max_age_days
        if not refresh and not stale:
            text = cache.read_text(encoding="utf-8")
            source = f"cache {cache} (age {age}d)"

    if text is None:
        downloaded = fetcher()
        if downloaded is not None:
            text = downloaded
            source = f"downloaded from {CNDR_URL}"
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(text, encoding="utf-8")
            except OSError:
                source += " (cache write failed; not fatal)"
        elif cache.exists():
            age = (today - dt.date.fromtimestamp(cache.stat().st_mtime)).days
            text = cache.read_text(encoding="utf-8")
            source = f"STALE cache {cache} (age {age}d) -- download failed"
        else:
            return None, "UNAVAILABLE: no cached history and the download failed"

    series = parse_cndr_csv(text)
    if len(series) < 2:
        return None, f"UNAVAILABLE: {source} parsed to {len(series)} usable rows"
    return series, f"{len(series)} rows, {series[0][0]} -> {series[-1][0]}, {source}"


# ------------------------------------------------------------------ analysis

def level_on_or_before(series: Series, day: dt.date) -> Optional[Tuple[dt.date, float]]:
    """The last published level on or before ``day``.

    The index has no row on a day it did not publish, so an exact-date lookup
    would silently miss most windows. Returning the actual date used (not just
    the level) lets the caller DISCLOSE the clipping instead of hiding it.
    """
    best = None
    for d, v in series:
        if d <= day:
            best = (d, v)
        else:
            break
    return best


def window_return(
    series: Series, start: dt.date, end: dt.date
) -> Optional[dict]:
    """Total and annualised return between two dates, or None if unresolvable."""
    a = level_on_or_before(series, start)
    b = level_on_or_before(series, end)
    if a is None or b is None or a[0] >= b[0]:
        return None
    total = b[1] / a[1] - 1.0
    years = (b[0] - a[0]).days / 365.25
    cagr = (b[1] / a[1]) ** (1 / years) - 1.0 if years > 0 else float("nan")
    return {
        "start_date": a[0].isoformat(),
        "end_date": b[0].isoformat(),
        "start_level": a[1],
        "end_level": b[1],
        "total_return": total,
        "cagr": cagr,
        "years": years,
        "clipped": a[0] != start or b[0] != end,
    }


def max_drawdown(series: Series) -> float:
    peak = float("-inf")
    worst = 0.0
    for _, v in series:
        peak = max(peak, v)
        if peak > 0:
            worst = min(worst, v / peak - 1.0)
    return worst


# ----------------------------------------------------------------- our record

def _ro(path: Path) -> Optional[sqlite3.Connection]:
    """A read-only connection, or None if the database cannot be READ.

    The probe is load-bearing: ``sqlite3.connect`` is lazy, so a WAL database
    whose ``-shm`` sidecar cannot be created raises on the FIRST EXECUTE, not
    at connect. That crashed the fleet audit on 8 of 13 nightly runs between
    2026-10-31 and 2026-11-14 (see ``audit_fleet_correctness._ro``).
    """
    if not path.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return con
    except sqlite3.Error:
        return None


def variant_db(variant: str, root: Optional[Path] = None) -> Path:
    """Variant A lives in the shared data dir; every other variant is scoped.

    ``root`` resolves at call time for the same reason as ``load_cndr``'s cache.
    """
    root = REPO_ROOT if root is None else root
    if variant in ("", "a"):
        return root / "data" / "backtesting.db"
    return root / "data" / f"variant_{variant}" / "backtesting.db"


def variant_record(
    db: Path, since: Optional[dt.date] = None
) -> Tuple[Optional[dict], str]:
    """Sum a variant's ``daily_summaries`` over a window.

    Returns ``(record, note)``. ``record`` is None when the database could not
    be read -- reported as UNAUDITABLE, never as SKIP, because "not audited"
    reading as "audited and fine" is how the live seat went unchecked for two
    weeks in 2026-11.
    """
    con = _ro(db)
    if con is None:
        return None, f"UNAUDITABLE: {db} missing or unreadable"
    try:
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if "daily_summaries" not in tables:
            return None, f"UNAUDITABLE: {db} has no daily_summaries table"
        sql = ("SELECT date, net_pnl FROM daily_summaries "
               "WHERE net_pnl IS NOT NULL")
        params: Sequence = ()
        if since is not None:
            sql += " AND date >= ?"
            params = (since.isoformat(),)
        rows = [(r[0], float(r[1])) for r in con.execute(sql + " ORDER BY date", params)]
    except sqlite3.Error as exc:
        return None, f"UNAUDITABLE: {db} read failed ({exc})"
    finally:
        con.close()

    if not rows:
        return None, f"NO DATA: {db} has no dated net_pnl rows in the window"

    total = sum(v for _, v in rows)
    return {
        "first_date": rows[0][0],
        "last_date": rows[-1][0],
        "days": len(rows),
        "net_pnl": total,
        "mean_per_day": total / len(rows),
    }, "ok"


# -------------------------------------------------------------------- report

CAVEATS = (
    "CNDR is MONTHLY, collateralised at 10x max loss, and priced at the MID "
    "with zero transaction costs -- so it is an UPPER BOUND, not a like-for-like "
    "peer of a 0DTE grid. Its pre-2015-08-03 history is Cboe's own BACKTEST."
)


def build_report(
    variant: str,
    series: Optional[Series],
    provenance: str,
    record: Optional[dict],
    record_note: str,
    capital: Optional[float],
) -> dict:
    out: dict = {
        "variant": variant or "a",
        "cndr_provenance": provenance,
        "record_note": record_note,
        "caveats": CAVEATS,
    }
    if series is not None:
        live = [x for x in series if x[0] >= CNDR_LIVE_FROM]
        out["cndr_live_era"] = window_return(series, CNDR_LIVE_FROM, series[-1][0])
        if out["cndr_live_era"]:
            out["cndr_live_era"]["max_drawdown"] = max_drawdown(live)
    if record is not None:
        out["variant_record"] = record
    if series is not None and record is not None:
        start = dt.date.fromisoformat(record["first_date"])
        end = dt.date.fromisoformat(record["last_date"])
        same = window_return(series, start, end)
        out["cndr_same_window"] = same
        if same and capital:
            out["comparison"] = {
                "capital": capital,
                "cndr_dollars_on_same_capital": capital * same["total_return"],
                "variant_dollars": record["net_pnl"],
                "variant_minus_cndr": record["net_pnl"] - capital * same["total_return"],
            }
        elif same:
            out["comparison"] = {
                "note": "no --capital given: percentages and dollars are NOT "
                        "combined, because daily_summaries records no capital "
                        "base and a guessed denominator would fabricate the "
                        "comparison."
            }
    return out


def render(report: dict) -> str:
    L = [f"CNDR BENCHMARK — variant {report['variant']}", "=" * 64]
    L.append(f"index: {report['cndr_provenance']}")
    L.append(f"record: {report['record_note']}")
    live = report.get("cndr_live_era")
    if live:
        L.append("")
        L.append(f"CNDR live era ({live['start_date']} -> {live['end_date']}, "
                 f"{live['years']:.1f}y): CAGR {live['cagr']*100:+.2f}%  "
                 f"maxDD {live.get('max_drawdown', float('nan'))*100:.1f}%")
    rec = report.get("variant_record")
    if rec:
        L.append("")
        L.append(f"variant {report['variant']} ({rec['first_date']} -> {rec['last_date']}, "
                 f"{rec['days']} recorded days): net ${rec['net_pnl']:+,.2f}  "
                 f"mean ${rec['mean_per_day']:+,.2f}/day")
    same = report.get("cndr_same_window")
    if same:
        flag = "  [window clipped to published index dates]" if same["clipped"] else ""
        L.append(f"CNDR over the SAME window ({same['start_date']} -> "
                 f"{same['end_date']}): {same['total_return']*100:+.2f}% total{flag}")
    comp = report.get("comparison")
    if comp and "capital" in comp:
        L.append("")
        L.append(f"on ${comp['capital']:,.0f} of capital: CNDR "
                 f"${comp['cndr_dollars_on_same_capital']:+,.2f}  vs  variant "
                 f"${comp['variant_dollars']:+,.2f}  "
                 f"(variant - CNDR = ${comp['variant_minus_cndr']:+,.2f})")
    elif comp:
        L.append("")
        L.append(f"NOTE: {comp['note']}")
    L.append("")
    L.append(f"CAVEATS: {report['caveats']}")
    return "\n".join(L)


def live_seat_from_taxonomy() -> Optional[str]:
    """Derive the live seat from the taxonomy, never from a hardcoded list.

    A hand-maintained fleet list in this repo has gone stale SIX recorded
    times, most of them omitting the live seat itself. Deriving it means a
    future swap needs no edit here.
    """
    try:
        sys.path.insert(0, str(REPO_ROOT))
        from shared.strategy_taxonomy import STRATEGIES  # noqa: PLC0415
    except Exception:  # pragma: no cover - import environment only
        return None
    live = [sid for sid, meta in STRATEGIES.items()
            if getattr(meta, "status", "") == "live"]
    return live[0] if len(live) == 1 else None


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--variant", default=None,
                    help="variant id (default: the live seat, from the taxonomy)")
    ap.add_argument("--capital", type=float, default=None,
                    help="capital base in dollars; without it, percentages and "
                         "dollars are reported separately and never combined")
    ap.add_argument("--since", default=None, help="ISO date to start the record at")
    ap.add_argument("--refresh", action="store_true", help="force re-download")
    ap.add_argument("--json", action="store_true", help="emit JSON")
    args = ap.parse_args(argv)

    variant = args.variant if args.variant is not None else (live_seat_from_taxonomy() or "")
    since = dt.date.fromisoformat(args.since) if args.since else None

    series, provenance = load_cndr(refresh=args.refresh)
    record, note = variant_record(variant_db(variant), since)
    report = build_report(variant, series, provenance, record, note, args.capital)

    print(json.dumps(report, indent=2, default=str) if args.json else render(report))
    # Always 0: a benchmark reports, it does not gate. See module docstring.
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
