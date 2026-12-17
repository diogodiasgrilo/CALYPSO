"""
Real-time SQLite data recorder for HYDRA trading bot.

Writes trading data directly to backtesting.db during the trading loop,
replacing the fragile log-parsing pipeline (bot → log → HOMER → SQLite)
with direct writes (bot → SQLite).

Safety guarantees:
- All writes wrapped in try/except — DB errors NEVER affect trading
- WAL mode for concurrent read (dashboard) + write (bot)
- INSERT OR IGNORE for idempotency (HOMER can re-write same data)
- Fresh connection per batch (no stale connections)
- timeout=5 on all connections

Schema v5 adds: individual leg prices, Greeks, bid-ask width, slippage,
margin, execution quality, MAE/MFE, skipped entries, economic events.

Schema v6 adds: per-leg broker (IBKR; originally Saxo) bid/ask in spread_snapshots
(~10s resolution) for ThetaData-vs-broker backtest calibration.

Schema v7 adds: the `shadow_entries` table — records what OTM-based strike
selection WOULD have chosen (observation only; never traded).

Schema v8 adds: a per-row `contracts` column on trade_entries / trade_stops /
spread_snapshots / shadow_entries, plus `contracts_per_entry` on daily_summaries
(NOT NULL DEFAULT 1; null-safe `or 1` on write) for 2-contract scaling.

Schema v9 (2026-06-02) adds: ground-truth per-leg execution capture on
trade_entries for the live go-live — short/long call/put `*_fill_price` and
`*_mid_at_fill` (real fill vs mid, for live slippage analysis).

Schema v10 (2026-06-12) adds: a first-class `date` column on spread_snapshots
(the only per-row table that keyed off the full `timestamp` and had no `date`),
backfilled from the timestamp prefix, with an index — so per-day queries and
per-day maintenance match every other table (date, entry_number).

Current SCHEMA_VERSION = 22 (see the module constant; this docstring intro
describes v10 as an example of the migration pattern, not the current version —
see the dated comment blocks above each MIGRATION_V{N}_SQL for the full history).
"""

import json
import logging
import os
import sqlite3
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


def _describe_exception(e: Exception) -> str:
    """Render an exception for logging without ever producing a blank string
    (e.g. sqlite3.OperationalError variants and some stdlib exceptions can
    have an empty str()). Small local copy of the same helper in
    shared/alert_service.py — kept local rather than cross-imported since
    this module (SQLite persistence) has no other reason to depend on the
    alerting module."""
    text = str(e)
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


# Schema version this module expects/creates
SCHEMA_VERSION = 22

# ============================================================================
# Schema Migration SQL
# ============================================================================

# v5 migrations: new columns on existing tables + new tables
MIGRATION_V5_SQL = [
    # spread_snapshots: individual leg prices
    "ALTER TABLE spread_snapshots ADD COLUMN short_call_price REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN long_call_price REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN short_put_price REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN long_put_price REAL",

    # trade_entries: Greeks
    "ALTER TABLE trade_entries ADD COLUMN delta_call REAL",
    "ALTER TABLE trade_entries ADD COLUMN delta_put REAL",
    "ALTER TABLE trade_entries ADD COLUMN theta_call REAL",
    "ALTER TABLE trade_entries ADD COLUMN theta_put REAL",
    "ALTER TABLE trade_entries ADD COLUMN vega_call REAL",
    "ALTER TABLE trade_entries ADD COLUMN vega_put REAL",

    # trade_entries: execution quality
    "ALTER TABLE trade_entries ADD COLUMN bid_ask_width_call REAL",
    "ALTER TABLE trade_entries ADD COLUMN bid_ask_width_put REAL",
    "ALTER TABLE trade_entries ADD COLUMN time_to_fill_ms INTEGER",
    "ALTER TABLE trade_entries ADD COLUMN slippage_call REAL",
    "ALTER TABLE trade_entries ADD COLUMN slippage_put REAL",

    # trade_entries: margin & config
    "ALTER TABLE trade_entries ADD COLUMN margin_available REAL",
    "ALTER TABLE trade_entries ADD COLUMN margin_utilization_pct REAL",
    "ALTER TABLE trade_entries ADD COLUMN config_version TEXT",
    "ALTER TABLE trade_entries ADD COLUMN attempts INTEGER DEFAULT 1",

    # trade_stops: enrichment
    "ALTER TABLE trade_stops ADD COLUMN quoted_mid_at_stop REAL",
    "ALTER TABLE trade_stops ADD COLUMN slippage_on_close REAL",
    "ALTER TABLE trade_stops ADD COLUMN spx_move_since_entry REAL",
    "ALTER TABLE trade_stops ADD COLUMN minutes_held REAL",
    "ALTER TABLE trade_stops ADD COLUMN cascade_gap_seconds REAL",


    # daily_summaries: enrichment
    "ALTER TABLE daily_summaries ADD COLUMN overnight_gap REAL",
    "ALTER TABLE daily_summaries ADD COLUMN realized_volatility REAL",
    "ALTER TABLE daily_summaries ADD COLUMN economic_events TEXT",
    "ALTER TABLE daily_summaries ADD COLUMN config_version TEXT",
    "ALTER TABLE daily_summaries ADD COLUMN opex_week INTEGER DEFAULT 0",
]

# v6 migrations: bid/ask capture for backtest calibration
# Enables comparing ThetaData's aggregated OPRA quotes to the broker's
# single-session quotes (IBKR via calypso-broker; originally Saxo).
# Each leg's (bid, ask) captured during monitoring (~10s resolution).
MIGRATION_V6_SQL = [
    "ALTER TABLE spread_snapshots ADD COLUMN short_call_bid REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN short_call_ask REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN long_call_bid REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN long_call_ask REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN short_put_bid REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN short_put_ask REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN long_put_bid REAL",
    "ALTER TABLE spread_snapshots ADD COLUMN long_put_ask REAL",
]

# v8 migrations: per-row contract count for 2-contract scaling.
# All existing rows default to 1 (historically accurate — bot ran at 1c until Phase 1).
# Kept in sync with services/homer/db_manager.py v8 migration block.
MIGRATION_V8_SQL = [
    "ALTER TABLE trade_entries ADD COLUMN contracts INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE trade_stops ADD COLUMN contracts INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE spread_snapshots ADD COLUMN contracts INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE shadow_entries ADD COLUMN contracts INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE daily_summaries ADD COLUMN contracts_per_entry INTEGER NOT NULL DEFAULT 1",
]

# v9 (2026-06-02): ground-truth execution prices for the LIVE go-live. Per-leg
# fill prices + the mid each filled against, so real entry slippage
# (= fill − mid) and exact credit/broker reconciliation are reconstructable.
# All nullable + additive; historical (dry-run) rows stay NULL, which is correct.
MIGRATION_V9_SQL = [
    "ALTER TABLE trade_entries ADD COLUMN short_call_fill_price REAL",
    "ALTER TABLE trade_entries ADD COLUMN long_call_fill_price REAL",
    "ALTER TABLE trade_entries ADD COLUMN short_put_fill_price REAL",
    "ALTER TABLE trade_entries ADD COLUMN long_put_fill_price REAL",
    "ALTER TABLE trade_entries ADD COLUMN short_call_mid_at_fill REAL",
    "ALTER TABLE trade_entries ADD COLUMN long_call_mid_at_fill REAL",
    "ALTER TABLE trade_entries ADD COLUMN short_put_mid_at_fill REAL",
    "ALTER TABLE trade_entries ADD COLUMN long_put_mid_at_fill REAL",
]

# v10 (2026-06-12): spread_snapshots gains a first-class `date` column. It was
# the only per-row table keyed off the full datetime `timestamp` with no `date`,
# so per-day queries/maintenance had to LIKE/substr the timestamp. The ALTER is
# additive (existing rows get NULL); ensure_schema backfills date from the
# timestamp prefix and adds an index. Kept in sync with
# services/homer/db_manager.py.
MIGRATION_V10_SQL = [
    "ALTER TABLE spread_snapshots ADD COLUMN date TEXT",
]

# v11 (2026-06-15): exit_reason discriminator on trade_stops. Brandon variants
# route take-profit AND GEX-breach early-closes through the SAME record_stop()
# path as real stop-losses, so the table conflated wins (TP) with losses. The
# Analytics "Stops" tab therefore counted profitable take-profits as stop-outs.
# Values: 'stop_loss' | 'take_profit' | 'gex_breach' | 'early_close'. Additive +
# nullable — historical rows stay NULL and the dashboard falls back to the
# net_pnl sign for them. Kept in sync with services/homer/db_manager.py.
MIGRATION_V11_SQL = [
    "ALTER TABLE trade_stops ADD COLUMN exit_reason TEXT",
]

# v12 (2026-06-30): first-class per-ENTRY realized net P&L on trade_entries.
# Before this the bot recorded per-SIDE stop P&L (trade_stops.net_pnl) and the
# per-DAY total (daily_summaries.net_pnl) but NO per-entry realized P&L — so the
# Brandon variants' real per-entry outcome (which closes via TP/breach/overlay/
# expiry, not the recorded credit+buffer stop) was reconstructable nowhere, and
# the per-slot edge analyzer (bots/hydra/slot_edge.py) could not rank slots. The
# strategy now accumulates entry.realized_pnl via _book_realized_pnl (mirroring
# the exact amount booked to daily_state.total_realized_pnl) and writes it here
# at settlement, reconciled to sum to the day total. Additive + nullable —
# historical rows stay NULL. Kept in sync with services/homer/db_manager.py.
MIGRATION_V12_SQL = [
    "ALTER TABLE trade_entries ADD COLUMN realized_pnl REAL",
]

# v13 (2026-07-18): per-DAY unattributed-overlay P&L on daily_summaries. A Brandon
# defensive-overlay hedge whose hedged entry is ABSENT from daily_state at settle
# (post-close / cross-day restart) is booked to the day aggregate ONLY — it lands in
# gross_pnl but on no trade_entries.realized_pnl. Recording that residual here makes
# the per-entry reconciliation exact everywhere (live guard + slot_edge + audits):
# sum(trade_entries.realized_pnl) + unattributed_overlay_pnl == gross_pnl. NULL/0 on
# non-Brandon variants and on any day with no such overlay. Additive + nullable —
# historical rows stay NULL. Kept in sync with services/homer/db_manager.py.
MIGRATION_V13_SQL = [
    "ALTER TABLE daily_summaries ADD COLUMN unattributed_overlay_pnl REAL",
]

# v14 (2026-07-31): execution_failed discriminator on skipped_entries. Before this,
# a genuine order-placement FAILURE (broker accepted the order but it never filled
# after exhausting all retries — e.g. an IBKR paper-engine matching anomaly) was
# recorded identically to a deliberate strategic SKIP (credit gate, illiquidity,
# whipsaw, etc.) — or, before the accompanying strategy.py fix, not recorded at all.
# This column lets the dashboard/Hermes/Clio/slot_edge tell "we chose not to trade"
# apart from "the broker failed us" without parsing skip_reason text. 0 = skip
# (default, preserves all historical rows' meaning), 1 = execution failure.
# Additive + defaulted — historical rows read as 0 (skip), which is correct since
# this discriminator didn't exist before the entries it would apply to were fixed.
MIGRATION_V14_SQL = [
    "ALTER TABLE skipped_entries ADD COLUMN execution_failed INTEGER NOT NULL DEFAULT 0",
]

# v15 (2026-08-03): structured telemetry for the Brandon delta-target
# "degraded-data" guard (bots/hydra/brandon/strategy.py — skips an entry when
# the resolved short strike's delta falls below min_delta_pct_of_target ×
# target_delta, protecting against picking a near-worthless far-OTM strike off
# a thinly-hydrated Polygon chain). Before this, the ONLY record of why/how
# often this fires was free-text in skip_reason + a raw log line — no way to
# query "how often does this happen" or "what hydration ratio triggers it"
# without grepping application logs. Found in the 2026-08-03 full-day audit:
# this guard fired 4 consecutive times on B in one afternoon (previously
# believed to be rare); investigation concluded it's the guard working
# CORRECTLY against a hardcoded 80-contract hydration cap on a ~500-strike
# chain (~16%), not a live data outage — but there was no data to confirm that
# beyond one day's log grep. This is pure observability: NO trading behavior
# changes. All four columns are NULL except on the specific degraded-data skip
# path; every other skip reason (credit gate, GEX accel-zone, etc.) leaves
# them NULL, same additive/nullable pattern as v13's unattributed_overlay_pnl.
MIGRATION_V17_SQL = [
    # v17 (2026-09-11): the mid at the FIRST placement attempt — the price the
    # strategy DECIDED to trade at, as distinct from the mid at the moment of
    # fill.
    #
    # Without it, execution quality is measured against the fill-time mid, which
    # silently hides drift while a passive order rests. Concrete case, entry #1
    # on the day the passive-rung change went live: a long posted at mid $1.05,
    # did not fill, the market rose, and it filled at $1.15 — where the mid WAS
    # $1.15, so it scored "flat" while costing $0.10/share ($70 at 7 contracts).
    #
    #   fill - mid_at_fill      = spread capture
    #   mid_at_fill - mid_at_decision = drift while resting
    #   fill - mid_at_decision  = TOTAL execution cost   <- the number that matters
    #
    # Drift is exactly the cost the passive-rung change introduces, so measuring
    # only spread capture left the instrument blind to the thing it exists to
    # detect.
    "ALTER TABLE trade_entries ADD COLUMN short_call_mid_at_decision REAL",
    "ALTER TABLE trade_entries ADD COLUMN long_call_mid_at_decision REAL",
    "ALTER TABLE trade_entries ADD COLUMN short_put_mid_at_decision REAL",
    "ALTER TABLE trade_entries ADD COLUMN long_put_mid_at_decision REAL",
]

MIGRATION_V21_SQL = [
    # v21 (2026-11-20): `daily_summaries.entries_failed` — the number of entry
    # ATTEMPTS that aborted part-way and had to be unwound (ORDER-010), as
    # opposed to entries that were never attempted (a credit-gate skip, already
    # in `skipped_entries`) or entries that opened (`trade_entries`).
    #
    # WHY A COUNT WHEN THE MONEY WAS NEVER MISSING. The dollars were always
    # recorded — `unattributed_overlay_pnl` carries the failed attempt's
    # round-trip price P&L and `commission` carries its fees, and the I5 audit
    # correctly treats a day whose whole gross IS that residue as reconciled,
    # not as missing detail. What no column held was the FACT THAT IT HAPPENED.
    # So a day on which seven attempts filled their protective longs, failed to
    # sell the shorts, and unwound at a loss was written as
    # `entries_placed=0, entries_stopped=0` — byte-for-byte the shape of a
    # quiet day the strategy chose to sit out.
    #
    # Measured on the live seat (bl) over its 2026-10-09 epoch: 43 failed
    # attempts across 14 days costing -$3,954.80 against an epoch total of
    # -$5,882.75, and on FIVE of those days (10-27, 11-02, 11-04, 11-06, 11-10)
    # every single slot failed, so the day reported zero activity while losing
    # up to $2,203. $3,434 of that total was the Nov 2-11 OPRA option-feed
    # lapse, which is exactly the point: the incident that this column would
    # have made obvious took five sessions to find, and the post-mortem's own
    # conclusion was that "a blocked bot and an idle bot look identical".
    # They no longer do.
    #
    # Nullable INTEGER, not NOT NULL DEFAULT 0: a historical row genuinely does
    # not know its failure count, and 0 would assert it was clean. NULL says
    # "not recorded", 0 says "recorded, and there were none".
    "ALTER TABLE daily_summaries ADD COLUMN entries_failed INTEGER",
]

# v22 (2026-12-17): `trade_stops.quoted_mid_age_seconds` — how STALE the mark
# in `quoted_mid_at_stop` was when the stop was recorded.
#
# `quoted_mid_at_stop` is `entry.{call,put}_spread_value`, a property derived
# from the per-leg prices the monitor loop last refreshed — NOT a quote taken
# at close time. At an MKT-047 EOD flatten it can be minutes old, so
# `slippage_on_close` silently blends execution quality with market movement
# since that sample. Measured on `bl` 2026-12-11: the column read 297.50,
# captured 15:46:40, four minutes before a 15:49:48 flatten whose real
# cross-the-spread cost was ~$420.
#
# Deliberately provenance rather than a re-measurement: re-quoting inside
# `_record_stop` samples the book AFTER our own fill, which is a different
# (and also wrong) number. Recording the age makes every existing and future
# row INTERPRETABLE — filter to fresh marks — without changing what is
# measured or any trading decision.
#
# ⚠️ It lives in its OWN versioned list on purpose. The first attempt appended
# it to MIGRATION_V5_SQL, which is gated on `current_version < 5` — so every
# live database (all at v20/v21) would NEVER have run it and the column would
# have existed only on freshly-created DBs. An ALTER in the wrong list is an
# inert fix that looks deployed.
MIGRATION_V22_SQL = [
    "ALTER TABLE trade_stops ADD COLUMN quoted_mid_age_seconds REAL",
]

MIGRATION_V18_SQL = [
    # v18 (2026-09-29): the SHIFT-FIRST shadow verdict on an adjuster decision.
    #
    # It gets its OWN column rather than being appended to `shadow_json`,
    # because that array holds the GATE shadow arms (gex_shadow.SHADOW_VARIANTS
    # — width, normalization, sign convention) and a consumer parsing it
    # expects exactly those. test_decision_record_writes_both_predicates_and_
    # shadow_json pins that invariant, and it caught the first attempt, which
    # had appended a foreign entry.
    #
    # The two shadows answer different questions. The gate shadow asks "would a
    # corrected reading still see an acceleration zone here?" This asks "given
    # that a zone fired, should we have MOVED the strike instead of dropping
    # the side?" — raised by 148 live adjuster decisions producing 23 SKIPs,
    # 125 KEEPs and ZERO shifts, where every one of the 21 evaluable SKIPs
    # vetoed a strike the market never reached.
    "ALTER TABLE gex_decisions ADD COLUMN shift_first_json TEXT",
]

MIGRATION_V15_SQL = [
    "ALTER TABLE skipped_entries ADD COLUMN hydration_pct REAL",
    "ALTER TABLE skipped_entries ADD COLUMN achieved_delta REAL",
    "ALTER TABLE skipped_entries ADD COLUMN target_delta REAL",
    "ALTER TABLE skipped_entries ADD COLUMN delta_floor REAL",
]

# v7: shadow entries table — records what OTM-based selection WOULD have chosen
# at each entry attempt, for retroactive comparison vs credit-based selection.
# Pure observation — does not affect trading behavior.
# v16 (2026-09-05): GEX forensics + shadow-gate telemetry. The 2026-09-04 gate
# audit could not answer a single "what did the profile actually look like when
# it decided X" question, because gex_shared_cache keeps exactly ONE
# atomically-overwritten brandon_gex_profile.json — every profile that drove
# every historical decision is gone. These two tables are the fix, and they are
# a PREREQUISITE for calibrating any of the gate corrections: without recorded
# per-refresh state, a shadow disagreement can be counted but never diagnosed.
#
# gex_profile_snapshots: one row per GEX profile refresh. `strikes_json` is the
# full per-strike signed GEX (the raw material — everything else is derivable
# from it), `clusters_json` the derived clusters WITH width/peak/strength so a
# reader doesn't have to re-run detection to see what the gate saw.
CREATE_GEX_SNAPSHOTS_SQL = """
CREATE TABLE IF NOT EXISTS gex_profile_snapshots (
    timestamp TEXT NOT NULL,
    date TEXT NOT NULL,
    variant TEXT,
    spot REAL,
    expiry TEXT,
    n_strikes INTEGER,
    chain_total INTEGER,
    hydrated_count INTEGER,
    candidates_found INTEGER,
    hydrate_cap INTEGER,
    total_abs_gex REAL,
    n_positive_clusters INTEGER,
    n_negative_clusters INTEGER,
    strikes_json TEXT,
    clusters_json TEXT,
    PRIMARY KEY (timestamp, variant)
);
CREATE INDEX IF NOT EXISTS idx_gex_snapshots_date ON gex_profile_snapshots(date);
"""

# gex_decisions: one row per real accel-zone decision (strike adjuster or
# defensive overlay), capturing the LIVE verdict, the qualifying cluster's
# full shape, and every SHADOW variant's verdict on the same moment. This is
# the table that will eventually settle whether the sign convention / width
# floor / windowed normalization corrections should be adopted -- see
# bots/hydra/brandon/gex_shadow.py. Nothing reads it to make decisions.
CREATE_GEX_DECISIONS_SQL = """
CREATE TABLE IF NOT EXISTS gex_decisions (
    timestamp TEXT NOT NULL,
    date TEXT NOT NULL,
    variant TEXT,
    consumer TEXT,           -- 'adjuster' | 'overlay'
    entry_number INTEGER,
    side TEXT,               -- 'call' | 'put'
    spot REAL,
    reference_strike REAL,
    live_action TEXT,        -- SKIP/SHIFT/KEEP for adjuster; True/False for overlay
    live_adjuster_predicate INTEGER,
    live_overlay_predicate INTEGER,
    cluster_low REAL,
    cluster_high REAL,
    cluster_peak REAL,
    cluster_n_strikes INTEGER,
    cluster_strength_pct REAL,
    shadow_json TEXT,        -- [{variant, adjuster_predicate, overlay_predicate, n_zones, cluster{...}}, ...]
    shadow_disagrees INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_gex_decisions_date ON gex_decisions(date);
CREATE INDEX IF NOT EXISTS idx_gex_decisions_disagree ON gex_decisions(shadow_disagrees);
"""

CREATE_SHADOW_ENTRIES_SQL = """
CREATE TABLE IF NOT EXISTS shadow_entries (
    date TEXT NOT NULL,
    entry_number INTEGER NOT NULL,
    entry_time TEXT,
    spx_at_entry REAL,
    vix_at_entry REAL,
    vix_regime INTEGER,

    -- OTM targets for this regime (what we'd aim for)
    shadow_call_otm_target REAL,
    shadow_put_otm_target REAL,

    -- Calculated shadow strikes (where OTM-based would place)
    shadow_short_call_strike REAL,
    shadow_long_call_strike REAL,
    shadow_short_put_strike REAL,
    shadow_long_put_strike REAL,
    shadow_spread_width REAL,

    -- Actual entry data for comparison (NULL if skipped)
    actual_short_call_strike REAL,
    actual_short_put_strike REAL,
    actual_otm_distance_call REAL,
    actual_otm_distance_put REAL,
    actual_call_credit REAL,
    actual_put_credit REAL,
    actual_entry_type TEXT,

    -- Outcome (filled in later if analysis wants)
    is_skipped INTEGER DEFAULT 0,
    skip_reason TEXT,

    -- v8: contract count of the actual entry (0 if skipped)
    contracts INTEGER NOT NULL DEFAULT 1,

    PRIMARY KEY (date, entry_number)
);
"""

CREATE_SHADOW_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_shadow_date ON shadow_entries(date);
"""

# New tables for v5
CREATE_SKIPPED_ENTRIES_SQL = """
CREATE TABLE IF NOT EXISTS skipped_entries (
    date TEXT NOT NULL,
    entry_number INTEGER NOT NULL,
    skip_time TEXT,
    skip_reason TEXT,
    spx_at_skip REAL,
    vix_at_skip REAL,
    theoretical_short_call REAL,
    theoretical_long_call REAL,
    theoretical_short_put REAL,
    theoretical_long_put REAL,
    estimated_call_credit REAL,
    estimated_put_credit REAL,
    would_have_stopped INTEGER,
    theoretical_pnl REAL,
    execution_failed INTEGER NOT NULL DEFAULT 0,
    hydration_pct REAL,
    achieved_delta REAL,
    target_delta REAL,
    delta_floor REAL,
    PRIMARY KEY (date, entry_number)
);
"""

CREATE_MAE_MFE_SQL = """
CREATE TABLE IF NOT EXISTS entry_mae_mfe (
    date TEXT NOT NULL,
    entry_number INTEGER NOT NULL,
    side TEXT NOT NULL,
    mae_value REAL,
    mae_time TEXT,
    mfe_value REAL,
    mfe_time TEXT,
    cushion_min_pct REAL,
    cushion_min_time TEXT,
    PRIMARY KEY (date, entry_number, side)
);
"""

CREATE_INDEXES_SQL = """
CREATE INDEX IF NOT EXISTS idx_skipped_date ON skipped_entries(date);
CREATE INDEX IF NOT EXISTS idx_mae_mfe_date ON entry_mae_mfe(date);
"""


class DataRecorder:
    """
    Real-time SQLite writer for HYDRA trading data.

    All public methods return bool (True=success). Callers should NOT
    check this value — recording failures are non-critical.
    """

    def __init__(self, db_path: str):
        """Initialize with path to backtesting.db."""
        self.db_path = db_path
        self._initialized = False

    def _connect(self) -> sqlite3.Connection:
        """Create a fresh connection with WAL mode and timeout=5."""
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _safe_write(self, operation_name: str, fn: Callable) -> bool:
        """Wrap any write operation in try/except. Returns True on success."""
        try:
            fn()
            return True
        except Exception as e:
            logger.warning(
                f"DataRecorder.{operation_name} failed (non-critical): {_describe_exception(e)}"
            )
            return False

    # ========================================================================
    # Schema Management
    # ========================================================================

    def ensure_schema(self) -> bool:
        """Run schema migrations up to current SCHEMA_VERSION (additive ALTER TABLE only).

        Applies v5 migrations if current_version < 5, then v6 if < 6.
        Safe to call multiple times — duplicate column errors are silently ignored.
        Also creates base tables if they don't exist (fresh database scenario).
        """
        def _migrate():
            with self._connect() as conn:
                # Create base tables if they don't exist (fresh DB or HOMER never ran).
                # v8: include `contracts`/`contracts_per_entry` inline so fresh DBs
                # don't depend on the ALTER migration path adding them. Defense-in-depth:
                # if ALTER ever fails silently (disk full, permission, etc.) schema_info
                # still gets stamped at the current version, so a missing column would
                # silently break future INSERTs. Having the columns inline on fresh
                # create means ALTERs become no-ops ("duplicate column") — benign and
                # already filtered by the error handler below.
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS schema_info (key TEXT PRIMARY KEY, value TEXT);
                    -- v20 (2026-10-06): deliberately-swallowed exceptions, counted.
                    -- 33 `except ...: logger.debug(...)` handlers sit in the trading
                    -- path, and every bug found in the 2026-09-30..10-06 review was
                    -- hiding behind one. Raising them all to WARNING would bury the
                    -- signal (some fire every ~11s); counting makes a handler that
                    -- never fires cost nothing and one that fires 47 times a single
                    -- line in the nightly report.
                    CREATE TABLE IF NOT EXISTS swallowed_exceptions (
                        date TEXT NOT NULL,
                        site TEXT NOT NULL,
                        count INTEGER NOT NULL,
                        exc_type TEXT,
                        last_message TEXT,
                        PRIMARY KEY (date, site));
                    -- v19 (2026-10-05): decompose what a CLOSE actually costs.
                    -- Stop-loss closes leak a measured -$197 each (n=20, t=2.73),
                    -- nearly 2x variant B's entire live net profit, while the EOD
                    -- flatten leaks ~0 (-$5, t=0.17). So the cost is specific to
                    -- closing under stop conditions, and the open question is WHICH
                    -- part: our own latency, the broker's fill time, the market
                    -- moving, or the spread we cross. One row per leg per attempt,
                    -- written from the single chokepoint every close passes through.
                    -- Quote fields come from the quote that call ALREADY fetches to
                    -- price its limit, so this adds no broker traffic (the rate gate
                    -- runs at 96% of capacity — see IBClient.rate_gate_stats).
                    CREATE TABLE IF NOT EXISTS close_leg_executions (
                        date TEXT NOT NULL,
                        ts_place TEXT NOT NULL,
                        conid INTEGER,
                        leg_name TEXT,
                        entry_number INTEGER,
                        entry_side TEXT,
                        close_reason TEXT,
                        order_side TEXT,
                        quantity INTEGER,
                        attempt INTEGER,
                        order_type TEXT,
                        bid_at_place REAL,
                        ask_at_place REAL,
                        limit_price REAL,
                        fill_price REAL,
                        filled_qty INTEGER,
                        place_to_fill_ms INTEGER,
                        trigger_to_place_ms INTEGER,
                        PRIMARY KEY (date, ts_place, conid, attempt));
                    CREATE TABLE IF NOT EXISTS market_ticks (
                        timestamp TEXT PRIMARY KEY, spx_price REAL NOT NULL, vix_level REAL,
                        trend_signal TEXT, bot_state TEXT, entry_count INTEGER, active_count INTEGER);
                    CREATE TABLE IF NOT EXISTS trade_entries (
                        date TEXT NOT NULL, entry_number INTEGER NOT NULL,
                        entry_time TEXT, spx_at_entry REAL, vix_at_entry REAL,
                        expected_move REAL, trend_signal TEXT, entry_type TEXT, override_reason TEXT,
                        short_call_strike REAL, long_call_strike REAL,
                        short_put_strike REAL, long_put_strike REAL,
                        call_credit REAL, put_credit REAL, total_credit REAL,
                        call_spread_width REAL, put_spread_width REAL,
                        mkt031_score INTEGER, mkt031_early INTEGER,
                        otm_distance_call REAL, otm_distance_put REAL,
                        contracts INTEGER NOT NULL DEFAULT 1,
                        PRIMARY KEY (date, entry_number));
                    CREATE TABLE IF NOT EXISTS trade_stops (
                        date TEXT NOT NULL, entry_number INTEGER NOT NULL, side TEXT NOT NULL,
                        stop_time TEXT, spx_at_stop REAL, trigger_level REAL,
                        actual_debit REAL, net_pnl REAL,
                        salvage_sold INTEGER DEFAULT 0, salvage_revenue REAL DEFAULT 0.0,
                        confirmation_seconds INTEGER DEFAULT 0, breach_recoveries INTEGER DEFAULT 0,
                        contracts INTEGER NOT NULL DEFAULT 1,
                        PRIMARY KEY (date, entry_number, side));
                    CREATE TABLE IF NOT EXISTS daily_summaries (
                        date TEXT PRIMARY KEY, spx_open REAL, spx_close REAL,
                        spx_high REAL, spx_low REAL, day_range REAL,
                        vix_open REAL, vix_close REAL,
                        entries_placed INTEGER, entries_stopped INTEGER, entries_expired INTEGER,
                        gross_pnl REAL, net_pnl REAL, commission REAL,
                        long_salvage_revenue REAL DEFAULT 0.0, day_type TEXT, day_of_week TEXT,
                        contracts_per_entry INTEGER NOT NULL DEFAULT 1,
                        entries_failed INTEGER);
                    CREATE TABLE IF NOT EXISTS spread_snapshots (
                        timestamp TEXT NOT NULL, entry_number INTEGER NOT NULL,
                        date TEXT,
                        call_spread_value REAL, put_spread_value REAL,
                        contracts INTEGER NOT NULL DEFAULT 1,
                        PRIMARY KEY (timestamp, entry_number));
                """)

                # Check current version
                try:
                    row = conn.execute(
                        "SELECT value FROM schema_info WHERE key = 'version'"
                    ).fetchone()
                    current_version = int(row[0]) if row else 0
                except sqlite3.OperationalError:
                    # schema_info table doesn't exist yet (fresh DB)
                    current_version = 0

                if current_version >= SCHEMA_VERSION:
                    self._initialized = True
                    return

                # Create new tables (IF NOT EXISTS = safe — idempotent)
                conn.executescript(CREATE_SKIPPED_ENTRIES_SQL)
                conn.executescript(CREATE_MAE_MFE_SQL)
                conn.executescript(CREATE_INDEXES_SQL)
                # Unconditionally ensure shadow_entries exists BEFORE v8 ALTERs.
                # Previously gated on current_version < 7, but v8 ALTER adds a column
                # to shadow_entries — if the table is missing for any reason, the ALTER
                # silently fails (only "duplicate column" errors are filtered) and v8
                # gets stamped anyway. CREATE IF NOT EXISTS is cheap and harmless here.
                conn.executescript(CREATE_SHADOW_ENTRIES_SQL)
                conn.executescript(CREATE_SHADOW_INDEX_SQL)
                # v16: GEX forensics + shadow telemetry. Same unconditional
                # CREATE IF NOT EXISTS treatment as shadow_entries above —
                # these are pure-observation tables, cheap to ensure, and a
                # missing one must never break a schema stamp.
                conn.executescript(CREATE_GEX_SNAPSHOTS_SQL)
                conn.executescript(CREATE_GEX_DECISIONS_SQL)

                # Add new columns (catch duplicate column errors)
                migration_sql = []
                if current_version < 5:
                    migration_sql += MIGRATION_V5_SQL
                if current_version < 6:
                    migration_sql += MIGRATION_V6_SQL
                if current_version < 8:
                    # v8: per-row contracts column for 2-contract scaling
                    migration_sql += MIGRATION_V8_SQL
                if current_version < 9:
                    # v9: per-leg fill prices + mid-at-fill (real execution capture)
                    migration_sql += MIGRATION_V9_SQL
                if current_version < 10:
                    # v10: first-class date column on spread_snapshots
                    migration_sql += MIGRATION_V10_SQL
                if current_version < 11:
                    # v11: exit_reason discriminator on trade_stops
                    migration_sql += MIGRATION_V11_SQL
                if current_version < 12:
                    # v12: per-entry realized P&L on trade_entries
                    migration_sql += MIGRATION_V12_SQL
                if current_version < 13:
                    # v13: per-day unattributed-overlay P&L on daily_summaries
                    migration_sql += MIGRATION_V13_SQL
                if current_version < 14:
                    # v14: execution_failed discriminator on skipped_entries
                    migration_sql += MIGRATION_V14_SQL
                if current_version < 15:
                    # v15: Brandon delta-target degraded-data guard telemetry
                    migration_sql += MIGRATION_V15_SQL
                if current_version < 17:
                    # v17: decision-time mid per leg (drift measurement)
                    migration_sql += MIGRATION_V17_SQL
                if current_version < 18:
                    # v18: SHIFT-FIRST shadow verdict on adjuster decisions
                    migration_sql += MIGRATION_V18_SQL
                if current_version < 21:
                    # v21: failed-entry attempt count on daily_summaries
                    migration_sql += MIGRATION_V21_SQL
                if current_version < 22:
                    # v22: staleness of the mark behind quoted_mid_at_stop
                    migration_sql += MIGRATION_V22_SQL

                for sql in migration_sql:
                    try:
                        conn.execute(sql)
                    except sqlite3.OperationalError as e:
                        if "duplicate column" not in str(e).lower():
                            logger.warning(f"Migration SQL failed: {sql} — {e}")

                # v10 backfill + index: populate the new spread_snapshots.date
                # from the existing timestamp prefix ("YYYY-MM-DD HH:MM:SS" →
                # "YYYY-MM-DD") for all historical rows, then index it. Idempotent
                # (only NULL/empty rows are touched). Guarded so it runs once.
                if current_version < 10:
                    try:
                        conn.execute(
                            "UPDATE spread_snapshots SET date = substr(timestamp, 1, 10) "
                            "WHERE date IS NULL OR date = ''"
                        )
                        conn.execute(
                            "CREATE INDEX IF NOT EXISTS idx_spread_snapshots_date "
                            "ON spread_snapshots(date)"
                        )
                    except sqlite3.OperationalError as e:
                        logger.warning(f"v10 spread_snapshots.date backfill failed: {e}")

                # Update version
                conn.execute(
                    "INSERT OR REPLACE INTO schema_info (key, value) VALUES ('version', ?)",
                    (str(SCHEMA_VERSION),)
                )
                conn.commit()
                self._initialized = True
                logger.info(f"DataRecorder schema migrated to v{SCHEMA_VERSION}")

        return self._safe_write("ensure_schema", _migrate)

    # ========================================================================
    # Heartbeat Writes (~every 10s during market hours)
    # ========================================================================

    def record_tick(
        self,
        timestamp: str,
        spx_price: float,
        vix_level: Optional[float],
        trend_signal: str,
        bot_state: str,
        entry_count: int,
        active_count: int,
    ) -> bool:
        """Write a single market_ticks row."""
        def _write():
            with self._connect() as conn:
                conn.execute(
                    """INSERT OR IGNORE INTO market_ticks
                    (timestamp, spx_price, vix_level, trend_signal, bot_state,
                     entry_count, active_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (timestamp, spx_price, vix_level, trend_signal, bot_state,
                     entry_count, active_count)
                )
                conn.commit()

        return self._safe_write("record_tick", _write)

    def record_spread_snapshots(
        self,
        timestamp: str,
        snapshots: List[Dict[str, Any]],
    ) -> bool:
        """Write spread_snapshots with individual leg price + bid/ask columns (v6).

        Each dict may include:
            entry_number, call_spread_value, put_spread_value,
            short_call_price, long_call_price, short_put_price, long_put_price,
            short_call_bid, short_call_ask, long_call_bid, long_call_ask,
            short_put_bid, short_put_ask, long_put_bid, long_put_ask
        Missing fields default to NULL. Safe to call with v5-style dicts.
        """
        if not snapshots:
            return True

        # v10: derive the date once from the shared timestamp prefix so every
        # row this batch carries the first-class date column.
        _date = timestamp[:10] if timestamp else None

        def _write():
            with self._connect() as conn:
                conn.executemany(
                    """INSERT OR IGNORE INTO spread_snapshots
                    (timestamp, entry_number, date, call_spread_value, put_spread_value,
                     short_call_price, long_call_price, short_put_price, long_put_price,
                     short_call_bid, short_call_ask, long_call_bid, long_call_ask,
                     short_put_bid, short_put_ask, long_put_bid, long_put_ask, contracts)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    [
                        (
                            timestamp,
                            s["entry_number"],
                            _date,
                            s.get("call_spread_value"),
                            s.get("put_spread_value"),
                            s.get("short_call_price"),
                            s.get("long_call_price"),
                            s.get("short_put_price"),
                            s.get("long_put_price"),
                            s.get("short_call_bid"),
                            s.get("short_call_ask"),
                            s.get("long_call_bid"),
                            s.get("long_call_ask"),
                            s.get("short_put_bid"),
                            s.get("short_put_ask"),
                            s.get("long_put_bid"),
                            s.get("long_put_ask"),
                            s.get("contracts") or 1,  # v8 null-safe: None/0/missing → 1
                        )
                        for s in snapshots
                    ],
                )
                conn.commit()

        return self._safe_write("record_spread_snapshots", _write)

    # ========================================================================
    # Entry Writes (after successful fill, ~5 per day)
    # ========================================================================

    def record_entry(self, entry_data: Dict[str, Any]) -> bool:
        """Write a single trade_entries row with all fields (existing + new).

        entry_data must include 'date' and 'entry_number' as primary key.
        All other fields are optional (NULL if missing).
        """
        def _write():
            cols = [
                "date", "entry_number", "entry_time", "spx_at_entry", "vix_at_entry",
                "expected_move", "trend_signal", "entry_type", "override_reason",
                "short_call_strike", "long_call_strike", "short_put_strike", "long_put_strike",
                "call_credit", "put_credit", "total_credit",
                "call_spread_width", "put_spread_width",
                "mkt031_score", "mkt031_early",
                "otm_distance_call", "otm_distance_put",
                # v5 new columns
                "delta_call", "delta_put", "theta_call", "theta_put",
                "vega_call", "vega_put",
                "bid_ask_width_call", "bid_ask_width_put",
                "time_to_fill_ms", "slippage_call", "slippage_put",
                "margin_available", "margin_utilization_pct",
                "config_version", "attempts",
                # v8 contract count
                "contracts",
                # v9 ground-truth execution prices
                "short_call_fill_price", "long_call_fill_price",
                "short_put_fill_price", "long_put_fill_price",
                "short_call_mid_at_decision", "long_call_mid_at_decision",
                "short_put_mid_at_decision", "long_put_mid_at_decision",
                "short_call_mid_at_fill", "long_call_mid_at_fill",
                "short_put_mid_at_fill", "long_put_mid_at_fill",
            ]
            placeholders = ", ".join(["?"] * len(cols))
            col_names = ", ".join(cols)
            # v8 null-safe: `or 1` handles None/0/missing. Column is NOT NULL DEFAULT 1;
            # passing explicit None would violate the constraint (silently swallowed
            # by _safe_write). Legacy backfill callers that omit the key still succeed.
            values = tuple(
                entry_data.get(c) if c != "contracts" else (entry_data.get("contracts") or 1)
                for c in cols
            )

            with self._connect() as conn:
                conn.execute(
                    f"INSERT OR IGNORE INTO trade_entries ({col_names}) VALUES ({placeholders})",
                    values,
                )
                conn.commit()

        return self._safe_write("record_entry", _write)

    def update_entry_realized_pnl(self, date: str, entry_number: int,
                                  realized_pnl: float) -> bool:
        """Set trade_entries.realized_pnl for one settled entry (schema v12).

        UPDATE-by-(date, entry_number) — the same pattern the Greeks follow-up
        uses. The row is written at entry time with realized_pnl NULL; this fills
        it in at settlement once the entry's real net P&L is known. Idempotent
        (a re-run overwrites with the same final value)."""
        def _write():
            with self._connect() as conn:
                conn.execute(
                    "UPDATE trade_entries SET realized_pnl = ? "
                    "WHERE date = ? AND entry_number = ?",
                    (realized_pnl, date, entry_number),
                )
                conn.commit()

        return self._safe_write("update_entry_realized_pnl", _write)

    # ========================================================================
    # Stop Loss Writes (after position closed, 0-5 per day)
    # ========================================================================

    def record_close_leg(self, data: Dict[str, Any]) -> bool:
        """One row per close leg per attempt — what the close actually cost.

        Added 2026-10-05 to answer a question that could not be settled from the
        existing tables: a stop-loss close leaks a measured -$197 (n=20,
        t=2.73), nearly 2x variant B's whole live net, while the EOD flatten
        leaks about nothing (-$5, t=0.17). Something about closing under STOP
        conditions is expensive, and `trade_stops` only records the total — not
        whether it went to our own latency, the broker's fill time, the market
        moving while we worked, or the spread we deliberately cross.

        Unlike the strategy's edge (t=0.24, ~2500 days to measure) this needs
        only ~29 observations, so it is a question that can actually be finished.

        Never raises: telemetry must not be able to break a close.
        """
        def _write():
            cols = ["date", "ts_place", "conid", "leg_name", "entry_number",
                    "entry_side", "close_reason", "order_side", "quantity",
                    "attempt", "order_type", "bid_at_place", "ask_at_place",
                    "limit_price", "fill_price", "filled_qty",
                    "place_to_fill_ms", "trigger_to_place_ms"]
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO close_leg_executions (%s) VALUES (%s)"
                    % (", ".join(cols), ", ".join(["?"] * len(cols))),
                    tuple(data.get(c) for c in cols))
        return self._safe_write("record_close_leg", _write)

    def record_swallowed(self, date: str, snapshot: dict) -> bool:
        """Persist one day's swallowed-exception tallies. Never raises.

        Called once at settlement — not per swallow — so a handler firing every
        ~11s costs one row, not thousands of writes.
        """
        def _write():
            with self._connect() as conn:
                for site, v in (snapshot or {}).items():
                    conn.execute(
                        "INSERT OR REPLACE INTO swallowed_exceptions "
                        "(date, site, count, exc_type, last_message) VALUES (?,?,?,?,?)",
                        (date, str(site)[:80], int(v.get("n") or 0),
                         str(v.get("type") or "")[:40], str(v.get("last") or "")[:200]))
        return self._safe_write("record_swallowed", _write)

    def record_stop(self, stop_data: Dict[str, Any]) -> bool:
        """Write a single trade_stops row with all fields (existing + new).

        stop_data must include 'date', 'entry_number', 'side' as primary key.
        """
        def _write():
            cols = [
                "date", "entry_number", "side",
                "stop_time", "spx_at_stop", "trigger_level", "actual_debit", "net_pnl",
                "salvage_sold", "salvage_revenue",
                "confirmation_seconds", "breach_recoveries",
                # v5 new columns
                "quoted_mid_at_stop", "slippage_on_close",
                "spx_move_since_entry", "minutes_held", "cascade_gap_seconds",
                # v22 staleness of the mark behind quoted_mid_at_stop
                "quoted_mid_age_seconds",
                # v8 contract count
                "contracts",
                # v11 exit-reason discriminator (stop_loss/take_profit/gex_breach)
                "exit_reason",
            ]
            placeholders = ", ".join(["?"] * len(cols))
            col_names = ", ".join(cols)
            # v8 null-safe (see record_entry)
            values = tuple(
                stop_data.get(c) if c != "contracts" else (stop_data.get("contracts") or 1)
                for c in cols
            )

            with self._connect() as conn:
                conn.execute(
                    f"INSERT OR IGNORE INTO trade_stops ({col_names}) VALUES ({placeholders})",
                    values,
                )
                conn.commit()

        return self._safe_write("record_stop", _write)

    # ========================================================================
    # Skip Writes (on entry skip, 0-3 per day)
    # ========================================================================

    def record_skipped_entry(self, skip_data: Dict[str, Any]) -> bool:
        """Write a single skipped_entries row for counterfactual tracking.

        skip_data must include 'date' and 'entry_number' as primary key.
        """
        def _write():
            cols = [
                "date", "entry_number", "skip_time", "skip_reason",
                "spx_at_skip", "vix_at_skip",
                "theoretical_short_call", "theoretical_long_call",
                "theoretical_short_put", "theoretical_long_put",
                "estimated_call_credit", "estimated_put_credit",
                "execution_failed",
                # v15: Brandon delta-target degraded-data guard telemetry —
                # only populated by that specific skip path; NULL otherwise.
                "hydration_pct", "achieved_delta", "target_delta", "delta_floor",
            ]
            placeholders = ", ".join(["?"] * len(cols))
            col_names = ", ".join(cols)
            # execution_failed is NOT NULL DEFAULT 0 (v14) — null-safe like `contracts`
            # in record_stop, since legacy callers won't pass this key at all.
            values = tuple(
                (skip_data.get(c) or 0) if c == "execution_failed" else skip_data.get(c)
                for c in cols
            )

            with self._connect() as conn:
                conn.execute(
                    f"INSERT OR IGNORE INTO skipped_entries ({col_names}) VALUES ({placeholders})",
                    values,
                )
                conn.commit()

        return self._safe_write("record_skipped_entry", _write)

    # ========================================================================
    # Shadow Entry Writes (v7 — OTM-based selection counterfactual, observation only)
    # ========================================================================

    def record_shadow_entry(self, shadow_data: Dict[str, Any]) -> bool:
        """Write a single shadow_entries row — what OTM-based selection would pick.

        Purpose: record counterfactual strike selection (fixed-OTM-per-regime) for
        retroactive analysis vs actual credit-based selection. Pure observation —
        does NOT affect trading behavior.

        shadow_data must include 'date' and 'entry_number' as primary key.
        """
        def _write():
            cols = [
                "date", "entry_number", "entry_time",
                "spx_at_entry", "vix_at_entry", "vix_regime",
                "shadow_call_otm_target", "shadow_put_otm_target",
                "shadow_short_call_strike", "shadow_long_call_strike",
                "shadow_short_put_strike", "shadow_long_put_strike",
                "shadow_spread_width",
                "actual_short_call_strike", "actual_short_put_strike",
                "actual_otm_distance_call", "actual_otm_distance_put",
                "actual_call_credit", "actual_put_credit", "actual_entry_type",
                "is_skipped", "skip_reason",
                # v8 contract count
                "contracts",
            ]
            placeholders = ", ".join(["?"] * len(cols))
            col_names = ", ".join(cols)
            # v8 null-safe for shadow_entries. Distinct from trade_entries/trade_stops:
            # shadow rows can legitimately have contracts=0 as a "skipped, no entry
            # placed" sentinel (paired with is_skipped=1). So we ONLY coerce None /
            # missing to the DEFAULT 1; an explicit 0 is preserved.
            def _contracts_shadow(data):
                v = data.get("contracts")
                return 1 if v is None else v  # preserve 0, coerce None to 1
            values = tuple(
                shadow_data.get(c) if c != "contracts" else _contracts_shadow(shadow_data)
                for c in cols
            )

            with self._connect() as conn:
                conn.execute(
                    f"INSERT OR IGNORE INTO shadow_entries ({col_names}) VALUES ({placeholders})",
                    values,
                )
                conn.commit()

        return self._safe_write("record_shadow_entry", _write)

    # ========================================================================
    # v16 (2026-09-05): GEX forensics + shadow-gate telemetry
    # Pure observation. Never read by any trading decision.
    # ========================================================================

    def record_gex_snapshot(self, snap: Dict[str, Any]) -> bool:
        """Persist one GEX profile refresh.

        The 2026-09-04 gate audit hit a wall on every forensic question
        because gex_shared_cache keeps exactly ONE overwritten profile JSON —
        the two profiles that decided the 09-04 arm, and every profile from
        09-01, no longer exist. This makes each refresh durable so future
        calibration works from recorded state instead of inference.

        Keyed (timestamp, variant) with INSERT OR IGNORE: B and C share a
        fetch under the cross-process lock and both record it, so the same
        profile legitimately arrives twice under different variants; a true
        duplicate (same variant re-recording the same refresh) is ignored.
        """
        def _write():
            cols = [
                "timestamp", "date", "variant", "spot", "expiry",
                "n_strikes", "chain_total", "hydrated_count",
                "candidates_found", "hydrate_cap", "total_abs_gex",
                "n_positive_clusters", "n_negative_clusters",
                "strikes_json", "clusters_json",
            ]
            placeholders = ", ".join(["?"] * len(cols))
            col_names = ", ".join(cols)
            values = tuple(snap.get(c) for c in cols)
            with self._connect() as conn:
                conn.execute(
                    f"INSERT OR IGNORE INTO gex_profile_snapshots ({col_names}) "
                    f"VALUES ({placeholders})",
                    values,
                )
                conn.commit()

        return self._safe_write("record_gex_snapshot", _write)

    def record_gex_decision(self, dec: Dict[str, Any]) -> bool:
        """Persist one real accel-zone decision plus every shadow verdict.

        No primary key / no INSERT OR IGNORE on purpose: a variant can
        legitimately evaluate the SAME entry+side many times in a session
        (per-tick overlay watch, entry retries), and each evaluation is a
        distinct observation whose disagreement rate we want to measure.
        Deduplicating would silently discard exactly the repeated-evaluation
        instability that the 2026-09-04 razor-edge finding is about.
        """
        def _write():
            cols = [
                "timestamp", "date", "variant", "consumer", "entry_number",
                "side", "spot", "reference_strike", "live_action",
                "live_adjuster_predicate", "live_overlay_predicate",
                "cluster_low", "cluster_high", "cluster_peak",
                "cluster_n_strikes", "cluster_strength_pct",
                "shadow_json", "shadow_disagrees", "shift_first_json",
            ]
            placeholders = ", ".join(["?"] * len(cols))
            col_names = ", ".join(cols)
            values = tuple(dec.get(c) for c in cols)
            with self._connect() as conn:
                conn.execute(
                    f"INSERT INTO gex_decisions ({col_names}) VALUES ({placeholders})",
                    values,
                )
                conn.commit()

        return self._safe_write("record_gex_decision", _write)

    # ========================================================================
    # Settlement Writes (once per day after 4 PM)
    # ========================================================================

    def record_daily_summary(self, summary_data: Dict[str, Any]) -> bool:
        """Write daily_summaries row with enrichment fields.

        Uses INSERT OR IGNORE — DataRecorder writes first (settlement ~4PM),
        HOMER writes second (7:30PM, deploy/homer.timer OnCalendar 19:30 ET).
        First writer wins, so on a normal day the bot's row is the one that
        persists.

        IMPORTANT: HOMER currently has NO UPDATE path for daily_summaries —
        services/homer/db_manager.py.insert_daily_summary is also INSERT OR
        IGNORE, so when the bot's row already exists HOMER's insert is silently
        dropped. HOMER-only enrichment columns it computes (notably day_type,
        and realized_volatility) therefore never reach the DB on a normal day
        and stay NULL; they only land on the rare path where the bot crashed
        before settlement and HOMER's insert wins. See cross_file_notes /
        audit finding: HOMER needs an explicit UPDATE (or ON CONFLICT DO
        UPDATE) for those columns to close this data-loss gap. Do not rely on
        an UPDATE happening here today — it does not.
        """
        def _write():
            # ── AMNESIA GUARD (2026-09-29) ──────────────────────────────────
            # A restarted process writes settlement from EMPTY daily state and
            # silently buries a day that traded.
            #
            # It happened. On 2026-05-29 the calypso-broker cutover restarted
            # A, B and C mid-session: every one of them lost position
            # monitoring within eight seconds of each other (12:23:11,
            # 12:23:17, 12:23:19) and each then wrote a summary of 0 entries,
            # $0 gross, $0 net over a day that had real fills. B 2026-05-05 is
            # a fourth instance. Reconstructed from surviving credits, strikes
            # and the settlement price, those four days were worth
            # **+$3,510.20**, and the books read zero.
            #
            # Worse than the loss: the zero looked plausible. HOMER read it,
            # found no entries, and wrote a confident narrative into the
            # trading journal about credit-gate failures that NO row supports
            # — a fabricated explanation of corrupted data, ticked as
            # reconciled. A missing row would have been noticed. A zero row was
            # not, for four months.
            #
            # So: REFUSE rather than write. A gap is visibly a gap; a zero is a
            # lie that reconciles. HOMER's later INSERT OR IGNORE then wins and
            # can fill the day properly.
            #
            # Only fires on the contradiction — a genuinely flat day (no
            # entries recorded) writes its zero exactly as before.
            try:
                claims_nothing = (
                    not (summary_data.get("entries_placed") or 0)
                    and not (summary_data.get("gross_pnl") or 0)
                    and not (summary_data.get("net_pnl") or 0)
                )
                if claims_nothing and summary_data.get("date"):
                    with self._connect() as _c:
                        n = _c.execute(
                            "SELECT COUNT(*) FROM trade_entries WHERE date = ?",
                            (summary_data["date"],)).fetchone()[0]
                    if n:
                        logger.critical(
                            "SETTLEMENT-AMNESIA GUARD: refusing to write an empty "
                            "daily_summaries row for %s — %d trade_entries row(s) "
                            "exist for that date. This is the 2026-05-29 broker-cutover "
                            "shape: a restarted process settling from empty state. The "
                            "day is left WITHOUT a summary row (visibly missing) rather "
                            "than recorded as a flat zero (silently wrong); HOMER's "
                            "later insert can fill it.",
                            summary_data["date"], n,
                        )
                        return
            except Exception as _exc:  # noqa: BLE001 — a guard must not block settlement
                logger.warning("SETTLEMENT-AMNESIA GUARD check failed (writing anyway): %s", _exc)

            cols = [
                "date", "spx_open", "spx_close", "spx_high", "spx_low", "day_range",
                "vix_open", "vix_close",
                "entries_placed", "entries_stopped", "entries_expired",
                "gross_pnl", "net_pnl", "commission", "long_salvage_revenue",
                "day_type", "day_of_week",
                # v5 new columns
                "overnight_gap", "realized_volatility", "economic_events",
                "config_version", "opex_week",
                # v8 contract count per day
                "contracts_per_entry",
                # v13 per-day unattributed-overlay P&L (Brandon aggregate-only hedge)
                "unattributed_overlay_pnl",
                # v21 entry attempts that aborted part-way and were unwound
                # (ORDER-010). Distinguishes "every slot failed" from "sat out".
                "entries_failed",
            ]
            placeholders = ", ".join(["?"] * len(cols))
            col_names = ", ".join(cols)
            # v8 null-safe: contracts_per_entry is NOT NULL DEFAULT 1. Handles
            # missing key AND explicit None (JSON null).
            values = tuple(
                summary_data.get(c) if c != "contracts_per_entry"
                else (summary_data.get("contracts_per_entry") or 1)
                for c in cols
            )

            with self._connect() as conn:
                conn.execute(
                    f"INSERT OR IGNORE INTO daily_summaries ({col_names}) VALUES ({placeholders})",
                    values,
                )
                conn.commit()

        return self._safe_write("record_daily_summary", _write)

    def compute_mae_mfe(self, date_str: str) -> bool:
        """Compute MAE/MFE from spread_snapshots for all entries on a date.

        MAE = max spread value (worst P&L moment) during entry lifetime.
        MFE = min spread value (best P&L moment) during entry lifetime.
        """
        def _compute():
            with self._connect() as conn:
                # Get all entries with their stop levels for cushion calculation
                entries = conn.execute(
                    "SELECT entry_number, total_credit FROM trade_entries WHERE date = ?",
                    (date_str,)
                ).fetchall()

                for entry_num, total_credit in entries:
                    for side, col in [("call", "call_spread_value"), ("put", "put_spread_value")]:
                        rows = conn.execute(
                            f"""SELECT timestamp, {col}
                            FROM spread_snapshots
                            WHERE substr(timestamp, 1, 10) = ? AND entry_number = ?
                            AND {col} IS NOT NULL AND {col} > 0
                            ORDER BY timestamp""",
                            (date_str, entry_num)
                        ).fetchall()

                        if not rows:
                            continue

                        # MAE = max value (highest cost-to-close = worst moment)
                        mae_row = max(rows, key=lambda r: r[1])
                        # MFE = min value (lowest cost-to-close = best moment)
                        mfe_row = min(rows, key=lambda r: r[1])

                        # Cushion min % = (1 - mae_value / stop_level) * 100
                        # Use total_credit as approximate stop level (actual stop = credit + buffer)
                        cushion_min_pct = None
                        cushion_min_time = None
                        if total_credit and total_credit > 0:
                            cushion_min_pct = round((1.0 - mae_row[1] / total_credit) * 100, 1)
                            cushion_min_time = mae_row[0]  # Same time as MAE

                        conn.execute(
                            """INSERT OR REPLACE INTO entry_mae_mfe
                            (date, entry_number, side, mae_value, mae_time,
                             mfe_value, mfe_time, cushion_min_pct, cushion_min_time)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (date_str, entry_num, side,
                             mae_row[1], mae_row[0],
                             mfe_row[1], mfe_row[0],
                             cushion_min_pct, cushion_min_time)
                        )

                conn.commit()

        return self._safe_write("compute_mae_mfe", _compute)

    def update_skipped_entry_backtest(
        self,
        date_str: str,
        entry_number: int,
        would_have_stopped: bool,
        theoretical_pnl: float,
    ) -> bool:
        """Update skipped_entries with hindsight P&L data (post-settlement).

        ⚠️ NEVER CALLED (verified 2026-09-10: zero callers repo-wide, including
        tests, scripts and the dashboard). The consequence is concrete and worth
        knowing before you query this table: on variant B, `skipped_entries` holds
        198 rows and **0** of them have `would_have_stopped` or `theoretical_pnl`
        populated. Those columns are not sparse — they are structurally empty,
        and always have been.

        So any analysis of "how did skipped entries turn out" is currently
        impossible from this table, and a reader who does not know that could
        easily read the NULLs as "no stop" rather than "never computed".

        KEPT, not deleted, deliberately: this is the write half of the
        counterfactual the open GEX-veto question actually needs — "would the
        entries the adjuster vetoed have won?" (43 vetoes vs 38 placed, Fisher
        p=0.038 favouring the gate, but the dollar EV has never been computed).
        Wiring it up means computing a theoretical outcome for each skipped
        entry at settlement and calling this; that is a feature, not a cleanup,
        so it is not being bolted onto a deploy batch.
        """
        def _write():
            with self._connect() as conn:
                conn.execute(
                    """UPDATE skipped_entries
                    SET would_have_stopped = ?, theoretical_pnl = ?
                    WHERE date = ? AND entry_number = ?""",
                    (1 if would_have_stopped else 0, theoretical_pnl,
                     date_str, entry_number)
                )
                conn.commit()

        return self._safe_write("update_skipped_entry_backtest", _write)

    def wal_checkpoint(self) -> bool:
        """Run a passive WAL checkpoint (non-blocking).

        Call once daily at settlement to prevent unbounded WAL growth.
        Does not block readers — checkpoints what it can, skips the rest.
        """
        def _checkpoint():
            with self._connect() as conn:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE)")

        return self._safe_write("wal_checkpoint", _checkpoint)

    def get_yesterday_spx_close(self, today_date: str) -> Optional[float]:
        """Query yesterday's SPX close for overnight gap calculation."""
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """SELECT spx_close FROM daily_summaries
                    WHERE date < ? ORDER BY date DESC LIMIT 1""",
                    (today_date,)
                ).fetchone()
                return row[0] if row else None
        except Exception:
            return None

    def get_last_spx_before_date(self, date_str: str) -> Optional[float]:
        """The most recent recorded SPX tick on any day BEFORE ``date_str``.

        Added 2026-10-19 for the one case ``_resolve_spx_close``'s stale-price
        guard structurally could not see. That guard compares the live price
        against ``get_last_spx_for_date(today)`` and is written
        ``if disk > 0 and …`` — so when TODAY has no recorded ticks at all
        (pre-market, or the 00:00 new-day reset) ``disk`` is 0, the guard cannot
        fire, and an in-memory ``current_price`` stale by days passes through
        unchecked. Variant D, 2026-10-16: a calendar settled at 00:00:48 against
        7743.37 while the real prior close was 7744.57 and the row was stamped
        onto 10-16, whose actual close was 7660.94.

        Deliberately reads ``market_ticks``, NOT ``daily_summaries``. The
        existing ``get_yesterday_spx_close`` reads daily_summaries, which is the
        table that CONTAINS the stale artifact rows — corroborating against it
        would be circular. Raw ticks cannot be back-dated by a summary write.

        Returns None when there is no prior tick at all (a genuinely fresh
        database), so the caller keeps its existing behaviour rather than
        inventing a reference.
        """
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """SELECT spx_price FROM market_ticks
                    WHERE timestamp < ? AND spx_price > 0
                    ORDER BY timestamp DESC LIMIT 1""",
                    (date_str,)
                ).fetchone()
                return row[0] if row else None
        except Exception:
            return None

    def get_last_spx_for_date(self, date_str: str) -> Optional[float]:
        """The last recorded intraday SPX price for ``date_str`` (a robust proxy
        for the day's close).

        Used to recover the daily-summary close when the live ``current_price``
        has decayed to 0 by the time a LATE after-hours summary runs — 0DTE
        settlement can complete hours after the 4 PM close (IBKR marked variant
        C's 2026-06-11 legs settled at 9:52 PM ET), and a mid-evening restart
        drops the in-memory close. ``market_ticks`` is on disk, so it survives
        both. Returns None if no positive tick was recorded for the date.
        """
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """SELECT spx_price FROM market_ticks
                    WHERE timestamp LIKE ? AND spx_price > 0
                    ORDER BY timestamp DESC LIMIT 1""",
                    (date_str + "%",)
                ).fetchone()
                return row[0] if row else None
        except Exception:
            return None

    def get_spx_price_series_for_date(self, date_str: str) -> list:
        """The day's underlying price path, in order, for realised-vol work.

        Returned as a bare list rather than an OHLC tuple because a high-low
        range cannot tell a day that trended to its extremes from one that
        whipsawed there — which is the distinction realised vol exists to
        measure. Zero/NULL ticks are dropped: a 0.0 price is a missing read,
        and treating it as a real observation manufactures a -100% return.
        """
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT spx_price FROM market_ticks WHERE timestamp LIKE ? "
                    "ORDER BY timestamp", (f"{date_str}%",)).fetchall()
            return [r[0] for r in rows if r[0]]
        except Exception as exc:  # noqa: BLE001 — a read helper must not raise
            logger.debug("get_spx_price_series_for_date failed: %s", exc)
            return []

    def get_spx_ohlc_for_date(self, date_str: str):
        """``(open, high, low, close)`` of the recorded intraday ``spx_price`` for
        ``date_str`` from ``market_ticks`` — open = first positive tick, close =
        last. Returns ``(None, None, None, None)`` if no positive tick exists.

        Used to backfill a daily-summary's OHLC when the live ``MarketData`` never
        captured it — e.g. Strategy E's SPY underlying isn't read via the index
        (``sec_type=IND``) path, so ``spx_open``/``spx_high`` stay at their ``0.0``
        reset defaults even though E records a SPY ``spx_price`` every heartbeat.
        Read-only; no other caller relies on it (a strict addition).
        """
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """SELECT
                        (SELECT spx_price FROM market_ticks
                         WHERE timestamp LIKE :d AND spx_price > 0
                         ORDER BY timestamp ASC LIMIT 1),
                        MAX(spx_price),
                        MIN(spx_price),
                        (SELECT spx_price FROM market_ticks
                         WHERE timestamp LIKE :d AND spx_price > 0
                         ORDER BY timestamp DESC LIMIT 1)
                       FROM market_ticks
                       WHERE timestamp LIKE :d AND spx_price > 0""",
                    {"d": date_str + "%"},
                ).fetchone()
            if row and row[0] is not None:
                return (row[0], row[1], row[2], row[3])
        except Exception:
            pass
        return (None, None, None, None)
