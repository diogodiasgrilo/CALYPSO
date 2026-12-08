#!/usr/bin/env python3
"""Are the instruments that MATTER actually recording?

WHY THIS EXISTS. Every substantive finding in the 2026-09-30 → 2026-10-05
review had the same shape: the data was collected and nobody looked.

    day_type / realized_volatility   NULL for 10 weeks
    trade_entries.expected_move      NULL on all 315 rows
    trade_stops.quoted_mid_at_stop   NULL on 30% of early_close rows
    gex_decisions.cluster_*          NULL on all 298 rows
    shadow_entries                   569 rows / 96 days, never read
    _RateGate                        computed its wait, recorded nothing
    hydra_metrics.json               headline 91% pre-live SIMULATION

`audit_fleet_correctness.py` checks the numbers we have agree with each other.
Nothing checked that we have them. That is this.

WHY IT IS A CURATED LIST AND NOT A SCANNER. The first version of this script
scanned every column of every table for all-NULL / single-valued and produced
**118 findings**, essentially all false: `contracts` is legitimately always 7 on
B, `long_call_strike` is legitimately 0.0 on G (a naked strangle has no long
leg), fill prices are legitimately NULL on a dry-run variant. A report nobody
reads is the exact failure this exists to catch, so it was rewritten to check a
short list of instruments that are known to matter, each with the condition
under which it SHOULD be populated and a note on what its absence once cost.

IT ALSO CHECKS THE FEEDS (added 2026-11-24). Same shape, one layer down: the
instruments can be recording perfectly while the PRICES going into them are 20
minutes stale. The IBKR market-data subscriptions behind this fleet have lapsed
twice (2026-07-06, 2026-11-02) and neither lapse raised anything -- IBKR does
not error, it silently serves delayed data. The second ran 20 days and was
found only because somebody went looking, helped along by a warning that named
the wrong instrument. `audit_data_feed_freshness` reads what the strategies
already log, per variant, for the last session that actually had regular hours.

    0 delayed warnings in RTH   -> real-time, the one healthy answer
    >0                          -> FEED_DELAYED, naming the symbol AND which
                                   of the three subscriptions to go check
    no RTH lines at all         -> UNCHECKED, never "ok"

That last line is the whole design. A zero has two causes -- the feed is fine,
or nobody looked -- and a silent detector is indistinguishable from a restored
subscription. Reporting an unexamined day as healthy is how a lapse survives
three weeks. Non-gating by intent: a delayed feed on two dry-run-locked
strategies must not fail the unit that gates real money.

Read-only. Opens every database with mode=ro, and reads log files.

Usage:
    python -m scripts.audit_telemetry_health
    python -m scripts.audit_telemetry_health --days 20 --alert
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# "" is variant A. `bl` MUST be here — it has held the live paper seat since
# 2026-10-09, so it is the only variant whose telemetry describes real orders.
# It was absent until 2026-11-16, the same omission found the same day in
# scripts/audit_fleet_correctness.py: both lists were written before `bl`
# existed and neither was revisited when the seat moved. Pinned by
# tests/test_fleet_audit_live_seat_and_crash_isolation_2026_11_16.py, which
# asserts the live seat from the taxonomy rather than the string "bl".
VARIANTS = ["", "bl", "b", "c", "d", "e", "f", "g", "gf", "h"]

# Set when the dashboard baseline cannot be read, so a skipped check is
# reported rather than passing silently as 'ok'.
_BASELINE_UNAVAILABLE = ""

# (table, column, live_only, min_rows, why) — `live_only` means the instrument
# only exists on a variant placing REAL orders, so a dry-run NULL is correct.
INSTRUMENTS = [
    ("daily_summaries", "day_type", False, 5,
     "was NULL for 10 weeks; HOMER read a Google Sheets column retired 2026-07-17"),
    ("daily_summaries", "realized_volatility", False, 5,
     "same 10-week gap as day_type"),
    ("trade_entries", "expected_move", False, 5,
     "was NULL on all 315 rows; the payload read an attribute nothing assigned"),
    ("trade_entries", "delta_call", False, 5,
     "the 8-delta target is the strategy's core rule — unverifiable without it"),
    ("trade_entries", "otm_distance_call", False, 5,
     "needed to tell a market change from a strike-selection change"),
    ("trade_stops", "quoted_mid_at_stop", False, 3,
     "was NULL on 30% of early_close rows (0.0 treated as missing)"),
    ("trade_stops", "slippage_on_close", False, 3,
     "the -$197/stop leak is measured from this and nothing else"),
    ("trade_entries", "short_call_fill_price", True, 5,
     "the entry fill path; only a live seat has real fills"),
    ("close_leg_executions", "place_to_fill_ms", True, 1,
     "v19 close-cost split: ours vs the broker's latency"),
]


def _ro(p: Path):
    """A read-only connection, or None if the database cannot be READ.

    The probe is load-bearing for the same reason as in
    audit_fleet_correctness._ro (see that docstring): `sqlite3.connect` is
    lazy, so a WAL database whose `-shm` sidecar cannot be created raises
    `OperationalError: unable to open database file` on the FIRST EXECUTE, not
    at connect. That crashed the fleet audit on 8 of 13 nightly runs between
    2026-10-31 and 2026-11-14.

    This function was worse than that one: no `exists()` check and no `try` at
    all. Its crashes were merely INVISIBLE rather than loud, because the unit
    prefixes this check with `-`, so it failed silently and the operator saw a
    green-ish unit with one audit missing from it.
    """
    if not p.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        con.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return con
    except sqlite3.Error:
        return None


def _is_live(root: Path, vid: str) -> bool:
    name = "config.json" if not vid else f"config_variant_{vid}.json"
    p = root / "bots" / "hydra" / "config" / name
    try:
        return json.loads(p.read_text()).get("dry_run") is False
    except Exception:  # noqa: BLE001
        return False


def _epoch(root: Path, vid: str) -> str:
    """The lifetime-record epoch lives in the variant CONFIG, not the metrics
    file — reading it from the file made the first version of this script
    report a false headline mismatch on variant E."""
    name = "config.json" if not vid else f"config_variant_{vid}.json"
    p = root / "bots" / "hydra" / "config" / name
    try:
        cfg = json.loads(p.read_text())
        return str((cfg.get("strategy") or {}).get("metrics_epoch_date") or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _dashboard_baseline(vid: str) -> str:
    """The date the DASHBOARD rebases this variant's lifetime card to.

    Lives in dashboard/backend/config.py, not the bot config — which is exactly
    why it can silently disagree with strategy.metrics_epoch_date.
    """
    try:
        from dashboard.backend.config import settings
        return str(getattr(settings, f"variant_{vid or 'a'}_baseline_date", "") or "").strip()
    except Exception as e:  # noqa: BLE001
        # LOUD, not silent. Swallowing this skips the single most valuable
        # check in the file and reports "ok" — which is the exact failure this
        # script exists to catch, committed inside the script itself. It bit
        # once already: run from /tmp without the repo on sys.path, every
        # ERA_MISMATCH silently vanished and the report looked clean.
        global _BASELINE_UNAVAILABLE
        _BASELINE_UNAVAILABLE = f"{type(e).__name__}: {e}"
        return ""


# --- data-feed freshness -------------------------------------------------
#
# Added 2026-11-24. The IBKR market-data subscriptions behind this fleet have
# lapsed TWICE (2026-07-06 and 2026-11-02), and NEITHER lapse raised anything:
# IBKR does not error, it silently serves 15-20 minute delayed data. The second
# one ran 20 days and was found only because somebody went looking. The whole
# detection was "a human remembers to grep", which is the same gap this script
# was written to close for the DB instruments.
#
# Three feeds, three SEPARATE subscriptions — one account event can drop several
# and they are restored independently (OPRA came back 11-11, Network B 11-23),
# so each is named in the finding rather than lumped as "market data".
_FEED_SUBSCRIPTION = {
    "SPY": "Network B (NYSE American, BATS, ARCA, IEX + Regional)",
    "SPX": "CME S&P Indices bundle",
    "VIX": "CME S&P Indices bundle",
}

# The symbol is CAPTURED, not assumed. Until 2026-11-20 this line hardcoded
# "SPX" while E and H trade SPY, so 9,114 warnings over four days named the
# wrong instrument and anyone grepping for a SPY problem found nothing. A check
# that re-assumed the symbol would inherit that blindness.
_DELAYED_RE = re.compile(r"DATA: (\w+) quote is DELAYED \(6509='([^']*)'\)")

# RTH only. Outside it a delayed or frozen flag is normal and expected, so
# counting the whole file would produce a finding every single night.
_RTH_FROM, _RTH_TO = "09:30:00", "16:00:00"

# How many recent dated logs to look back through for the last real session.
# Covers a long weekend plus a holiday without reporting on a stale day.
_FEED_LOOKBACK_FILES = 6


def _variant_log_dir(root: Path, vid: str) -> Path:
    """Where this variant ACTUALLY writes, read from its config.

    Deliberately not built from `HYDRA_VARIANT_ID`. `logging.log_dir` BEATS the
    variant id, which is how `bl` spent its first days writing into `b`'s log
    file (fixed 2026-10-09). A checker that derives the path by convention
    would read the wrong file and report on the wrong strategy.
    """
    name = f"config_variant_{vid}.json" if vid else "config.json"
    cfg = root / "bots" / "hydra" / "config" / name
    try:
        log_dir = ((json.loads(cfg.read_text()).get("logging") or {})
                   .get("log_dir") or "")
    except Exception:  # noqa: BLE001 — a missing/unparsable config is not fatal
        log_dir = ""
    if log_dir:
        p = Path(log_dir)
        return p if p.is_absolute() else root / p
    return root / "logs" / (f"hydra_variant_{vid}" if vid else "hydra")


def audit_data_feed_freshness(root: Path, vid: str):
    """Did the last real session serve REAL-TIME quotes for every symbol?

    Returns findings, never a bare bool. The hard part is not counting the
    warnings — it is that **a zero has two causes**: the feed is healthy, or
    nothing was looked at. A silent detector and a fixed subscription produce
    the identical 0, which is why the 11-23 verification had to prove the
    detector was live before the 0 was believed. So "no RTH lines at all"
    reports UNCHECKED, never ok.
    """
    d = _variant_log_dir(root, vid)
    if not d.is_dir():
        return []
    logs = sorted(d.glob("bot.log.20*-*-*"), reverse=True)[:_FEED_LOOKBACK_FILES]
    if not logs:
        return []

    for path in logs:
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError as exc:
            return [("UNCHECKED", f"feed/{path.name}",
                     f"log could not be read ({type(exc).__name__}) — feed "
                     f"freshness NOT checked for this variant")]
        rth = [ln for ln in lines
               if len(ln) > 19 and _RTH_FROM <= ln[11:19] <= _RTH_TO]
        if not rth:
            continue  # holiday, weekend, or the variant was not running

        hits = {}
        for ln in rth:
            m = _DELAYED_RE.search(ln)
            if m:
                sym, flag = m.group(1), m.group(2)
                hits.setdefault(sym, [0, flag])
                hits[sym][0] += 1
        if not hits:
            return []  # the one genuinely healthy answer
        out = []
        for sym, (n, flag) in sorted(hits.items()):
            sub = _FEED_SUBSCRIPTION.get(sym, "the subscription for this symbol")
            out.append((
                "FEED_DELAYED", f"feed/{sym}",
                f"{n} delayed-quote warning(s) (6509='{flag}') during RTH on "
                f"{path.name.split('.')[-1]} — {sym} is NOT real-time. Check "
                f"{sub} in Client Portal. This does not error on its own and "
                f"has lapsed twice before (2026-07-06, 2026-11-02)."))
        return out

    return [("UNCHECKED", "feed",
             f"no RTH log lines in the last {len(logs)} dated log(s) — feed "
             f"freshness NOT checked (holiday, or this variant is not running)")]


def audit_variant(root: Path, vid: str, days: int):
    sub = f"variant_{vid}" if vid else ""
    db = root / "data" / sub / "backtesting.db"
    if not db.exists():
        return []
    live = _is_live(root, vid)
    out = []
    con = _ro(db)
    if con is None:
        # Reported, not swallowed: "we could not look" must not read as "we
        # looked and the telemetry is fine".
        return [("UNAUDITABLE", str(db),
                 "database exists but could not be read (WAL sidecar "
                 "unavailable under a read-only mount?) — NOT audited")]
    try:
        have = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table, col, live_only, min_rows, why in INSTRUMENTS:
            if live_only and not live:
                continue
            if table not in have:
                out.append(("TABLE_MISSING", f"{table}.{col}", why))
                continue
            if col not in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}:
                out.append(("COLUMN_MISSING", f"{table}.{col}", why))
                continue
            # Judge on the MOST RECENT day that produced rows, not on a
            # percentage over the window. The window conflates "broken now"
            # with "was broken, since fixed" — and that is precisely how a
            # useful check turns into noise. Measured: `expected_move` was NULL
            # on every row before 2026-09-30 and populated on every row after,
            # so a 14-day percentage reported 62% NULL for a bug that no longer
            # exists, while G's delta_call — genuinely NULL TODAY — looked
            # milder at 23%. The window figure is kept, but only as context.
            last = con.execute(
                f"SELECT MAX(substr(date,1,10)) FROM {table} "
                f"WHERE substr(date,1,10) >= date('now','-{days} day')").fetchone()[0]
            if not last:
                continue
            n, nn = con.execute(
                f'SELECT COUNT(*), COUNT("{col}") FROM {table} '
                f"WHERE substr(date,1,10) >= date('now','-{days} day')").fetchone()
            if n < min_rows:
                continue
            ln, lnn = con.execute(
                f'SELECT COUNT(*), COUNT("{col}") FROM {table} '
                f"WHERE substr(date,1,10) = ?", (last,)).fetchone()
            if ln and lnn == 0:
                out.append(("DEAD_NOW", f"{table}.{col}",
                            f"NULL on all {ln} row(s) of the latest day ({last}); "
                            f"{n - nn}/{n} NULL over {days}d — {why}"))
            elif ln and lnn < ln:
                out.append(("PARTIAL_NOW", f"{table}.{col}",
                            f"NULL on {ln - lnn} of {ln} row(s) on {last} — {why}"))
            elif nn < n:
                out.append(("HEALED", f"{table}.{col}",
                            f"latest day ({last}) is clean; {n - nn}/{n} NULL "
                            f"earlier in the window — historical, no action"))

        # v20 swallowed-exception tallies. 33 `except ...: logger.debug(...)`
        # handlers sit in the trading path and every bug found in the
        # 2026-09-30..10-06 review was hiding behind one. Reported, not alerted:
        # a swallow is usually correct (analytics must not break trading) — what
        # was missing is any way to SEE it.
        if "swallowed_exceptions" in have:
            for site, cnt, et, last in con.execute(
                    "SELECT site, count, exc_type, last_message FROM swallowed_exceptions "
                    "WHERE date >= date('now','-%d day') ORDER BY count DESC LIMIT 6"
                    % days):
                out.append(("SWALLOWED", site,
                            f"{cnt}x in {days}d ({et}) — last: {str(last)[:90]}"))

        # TWO SURFACES, ONE NUMBER. The dashboard rebases the lifetime card to
        # the variant's `baseline_date`; the bot's metrics file rebases to
        # `strategy.metrics_epoch_date`. E's own config states the invariant in
        # prose — "the two must move together or the dashboard and the bot will
        # disagree about the same lifetime number" — and nothing enforced it.
        #
        # B violates it: baseline_date 2026-07-24 (set, with the comment "hide
        # pre-live dry-run history"), metrics_epoch_date unset. So the dashboard
        # correctly shows +$2,010 while the file says +$21,439, of which 91% is
        # pre-live SIMULATION. I quoted the file. This is that check.
        #
        # Note it is NOT a drift check: the file and the full-history DB sum
        # agree exactly (the settlement drift guard ensures that). The defect is
        # that they are measuring a different ERA from the dashboard.
        m = root / "data" / sub / "hydra_metrics.json"
        if m.exists():
            try:
                filev = float(json.loads(m.read_text()).get("cumulative_pnl") or 0.0)
                ep = _epoch(root, vid)
                base = _dashboard_baseline(vid)
                if base and not ep:
                    shown = con.execute(
                        "SELECT COALESCE(SUM(net_pnl),0) FROM daily_summaries "
                        "WHERE date>=?", (base,)).fetchone()[0]
                    if abs(filev - shown) > 1.0:
                        out.append((
                            "ERA_MISMATCH", "hydra_metrics.cumulative_pnl",
                            f"file {filev:+.2f} counts ALL history; the dashboard "
                            f"shows {shown:+.2f} from its baseline {base}. Set "
                            f"strategy.metrics_epoch_date={base} so both surfaces "
                            f"report the same era — quoting the file is how "
                            f"+$21,439 was reported for a +$2,010 live record"))
                elif ep:
                    dbv = con.execute(
                        "SELECT COALESCE(SUM(net_pnl),0) FROM daily_summaries "
                        "WHERE date>=?", (ep,)).fetchone()[0]
                    if abs(filev - dbv) > 1.0:
                        out.append(("HEADLINE_DRIFT", "hydra_metrics.cumulative_pnl",
                                    f"file {filev:+.2f} vs db {dbv:+.2f} since "
                                    f"epoch {ep}"))
            except Exception as e:  # noqa: BLE001
                out.append(("HEADLINE", "hydra_metrics.json", f"unreadable: {e}"))
    finally:
        con.close()
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--root", default="/opt/calypso")
    ap.add_argument("--alert", action="store_true")
    a = ap.parse_args(argv)
    root = Path(a.root)

    print(f"TELEMETRY HEALTH — do the instruments that matter record? ({a.days}d)")
    print("=" * 72)
    rows = []
    for vid in VARIANTS:
        name = (vid or "a").upper()
        try:
            found = audit_variant(root, vid, a.days)
        except Exception as exc:  # noqa: BLE001
            # Same containment as audit_fleet_correctness.main, for the same
            # reason: an exception here aborted the loop, so variants after the
            # failing one were never audited. Worse here than there, because
            # the unit prefixes this check with `-` — so the abort was silent.
            found = [("UNAUDITABLE", f"variant {name}",
                      f"audit raised {type(exc).__name__}: {exc} — NOT audited")]
        # Contained SEPARATELY from the DB audit on purpose: the feed check
        # reads log files, so its failure modes (missing dir, unreadable log)
        # are unrelated, and one must not be able to suppress the other.
        try:
            found = list(found) + audit_data_feed_freshness(root, vid)
        except Exception as exc:  # noqa: BLE001
            found = list(found) + [
                ("UNCHECKED", "feed",
                 f"feed-freshness check raised {type(exc).__name__}: {exc} "
                 f"— NOT checked")]
        if not found:
            print(f"  {name:<2} ok")
            continue
        print(f"  {name:<2} {len(found)} finding(s):")
        for kind, where, detail in found:
            print(f"       [{kind}] {where}")
            print(f"              {detail}")
            rows.append((name, kind, where, detail))
    print()
    if _BASELINE_UNAVAILABLE:
        print(f"  ⚠️  the dashboard baseline could not be read "
              f"({_BASELINE_UNAVAILABLE}) — the ERA_MISMATCH check was SKIPPED, "
              f"not passed. Run with the repo on PYTHONPATH.")
    print(f"  {len(rows)} finding(s)")

    if a.alert and rows:
        try:
            from shared.alert_service import AlertService, AlertType
            # The ENUM, not the string "data_quality". send_alert's dedup /
            # rate-limit gate does `alert_type.value`, so a str raised
            # AttributeError inside the gate, which fails OPEN — the alert was
            # still delivered, but the anti-spam chokepoint was bypassed, so
            # this check could alert every single night with no dedup,
            # including on `[HEALED] ... no action` findings. Every run logged
            # `Alert gate error (failing open, alert sent)`.
            AlertService({"alerts": {"enabled": True}}, "TELEMETRY").send_alert(
                alert_type=AlertType.DATA_QUALITY,
                title=f"Telemetry health: {len(rows)} finding(s)",
                message="\n".join(f"{v} [{k}] {w}" for v, k, w, _ in rows[:12]),
            )
        except Exception as e:  # noqa: BLE001
            print(f"  (alert failed, non-fatal: {type(e).__name__}: {e})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
