"""
strategy.py - HYDRA (Trend Following Hybrid) Strategy Implementation

This module extends the base MEIC strategy with EMA-based trend direction detection
and credit validation. Before each entry, it checks 20 EMA vs 40 EMA on SPX 1-minute
bars. The EMA signal is informational only — entries are full iron condors or put-only via MKT-011.

Trend Detection (informational only, does NOT drive entry type):
- BULLISH (20 EMA > 40 EMA by >0.2%): Logged, stored for analysis
- BEARISH (20 EMA < 40 EMA by >0.2%): Logged, stored for analysis
- NEUTRAL (within 0.2%): Logged, stored for analysis

Risk Management (beyond base MEIC):
- MKT-011: Pre-entry credit gate (put-only if call non-viable, skip if put non-viable)
- MKT-018: Early close on ROC >= 3% (close all positions after entries placed) — DISABLED
- Base-Entry Down-Day Call-Only: DISABLED 2026-04-19 (`base_entry_downday_callonly_pct: null`).
  A/B sweep over Feb-Apr 2026 showed negative EV at all thresholds 0.57%-1.20%.
  Code preserved — set to a decimal fraction to re-enable.
- Upday-035: Conditional E6 (14:00) put-only when SPX rises >= 0.25% above open
- Downday-035: Conditional E6 (14:00) call-only when SPX drops >= 0.25% below open (NEW 2026-04-19)
- FOMC T+1 Blackout: skip ALL entries on day after FOMC announcement
  (`fomc_t1_skip_enabled: true`, supersedes MKT-038 call-only, NEW 2026-04-19)

The idea comes from Tammy Chambless running MEIC alongside METF (Multiple Entry Trend Following).
For capital-constrained accounts, this hybrid combines both concepts in one bot.

Author: Trading Bot Developer
Date: 2026-02-04

Base class: bots/hydra/base_strategy.py (HYDRA-owned; originally MEIC
v1.2.9, relocated into the HYDRA package by the standalone rewrite).
See docs/HYDRA_STRATEGY_SPECIFICATION.md for full HYDRA details.
See docs/MEIC_STRATEGY_SPECIFICATION.md for base MEIC details.
"""

import json
import logging
import math
import os
import time

from shared import swallow_counter as _swallow
import threading
from datetime import datetime, timedelta, time as dt_time
from typing import Optional, Dict, Any, List, Tuple
from dataclasses import dataclass
from enum import Enum

from bots.hydra.order_types import BuySell
from bots.hydra.leg import LEG_NAMES
from bots.hydra.calendar_entry import CalendarEntry
from shared import market_data_adapter
from shared.ib_client import (
    IBClient, AmbiguousOrderError, RatePenaltyError, _normalize_position_dict,
)
from shared.alert_service import AlertService, AlertType, AlertPriority, describe_exception
from shared import strategy_taxonomy
from shared.market_hours import get_us_market_time, is_early_close_day, get_market_close_time
from shared.technical_indicators import get_current_ema, calculate_atr
from shared.event_calendar import is_fomc_t_plus_one

# Import the base MEIC classes we need
from bots.hydra.base_strategy import (
    MEICStrategy,
    MEICState,
    IronCondorEntry,
    MEICDailyState,
    MarketData,
    PositionRegistry,
    REGISTRY_FILE,
    ENTRY_MAX_RETRIES,
    ENTRY_RETRY_DELAY_SECONDS,
    ENTRY_WINDOW_MINUTES,
    is_fomc_meeting_day,
    # P&L sanity check constants (Fix #39 - one-sided entry validation)
    PNL_SANITY_CHECK_ENABLED,
    MAX_PNL_PER_IC,
    MIN_PNL_PER_IC,
)

# =============================================================================
# HYDRA SPECIFIC FILE PATHS (separate from MEIC)
# =============================================================================

# CRITICAL: HYDRA must use separate state files from MEIC to prevent conflicts
# when both bots run simultaneously. Each bot maintains its own:
# - State file: Tracks entries, P&L, stops for the day
# - Metrics file: Historical performance tracking
# The Position Registry is SHARED (for multi-bot position isolation on same underlying)

# Variant ID for parallel head-to-head dry-run comparison.
# When HYDRA_VARIANT_ID env var is set (e.g. "b"), data paths are namespaced
# under data/variant_<id>/ and the bot becomes variant B (independent state,
# metrics, DB, position prefix). Unset = variant A = current behavior.
# Both variants must run in dry mode and never write to the live Sheets/Telegram
# channels — that's enforced by variant B's config (alerts.enabled=false,
# google_sheets.enabled=false), not by code, so variant A's setup is unchanged.
HYDRA_VARIANT_ID = (os.environ.get("HYDRA_VARIANT_ID", "") or "").strip().lower() or None

_PROJECT_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(__file__))),
    "data"
)
DATA_DIR = (
    os.path.join(_PROJECT_DATA_DIR, f"variant_{HYDRA_VARIANT_ID}")
    if HYDRA_VARIANT_ID
    else _PROJECT_DATA_DIR
)
HYDRA_STATE_FILE = os.path.join(DATA_DIR, "hydra_state.json")
HYDRA_METRICS_FILE = os.path.join(DATA_DIR, "hydra_metrics.json")
HYDRA_VERSION = "1.26.0"

# MKT-031: Smart Entry Window defaults
DEFAULT_SCOUT_WINDOW_MINUTES = 10
DEFAULT_SCOUT_SCORE_THRESHOLD = 65

# MKT-043 forensic fix (2026-06-08): the calm-entry wait must leave at least
# this many seconds of the entry window for the actual order placement (+ a
# retry). Without it the wait (max calm_entry_max_delay_min, default 5min)
# could consume the whole 5-min window, so an entry that needed a retry hit
# "window expired" and never placed.
CALM_PLACEMENT_HEADROOM_SEC = 60

# Fix #6 (2026-06-08 forensic): after this many CONSECUTIVE strict broker-read
# failures in the after-hours settlement loop, emit a CRITICAL alert (operator
# must reconcile manually). We never auto-complete / clear UICs on a failed
# read — that would falsely book unconfirmed P&L — but we MUST alert instead of
# silently retrying "settlement pending" forever. At ~15-min heartbeats this is
# ~75 min of failed reads before the operator is paged.
SETTLEMENT_MAX_STRICT_READ_FAILURES = 5

# STATE-004 fix (2026-08-31 forensic): the new-day overnight-position check
# used to halt the bot PERMANENTLY (_critical_intervention_required, no
# retry, no expiry) on a single failed broker read — including a routine
# ~20-27s calypso-broker reconnect blip at market open, which froze 5 of 7
# live variants for ~6 hours until a manual restart. Bounded retry before
# latching. Delay matches main.py's BROKER_OUTAGE_RECHECK_S (already
# calibrated for this exact broker's reconnect behavior) rather than
# inventing a new number. Worst case if every attempt genuinely hangs
# (not just fails fast, like this incident did): up to
# STATE004_MAX_ATTEMPTS * BrokerClient's ~35s HTTP timeout, plus
# (STATE004_MAX_ATTEMPTS - 1) * STATE004_RETRY_DELAY_S between attempts —
# roughly 3.5 minutes. Acceptable: this runs once/day at the date-rollover
# boundary, when STATE-004's own premise is "there should be zero open
# positions anyway," and TIME-001's operation lock correctly serializes
# concurrent ticks during the wait.
STATE004_MAX_ATTEMPTS = 4
STATE004_RETRY_DELAY_S = 20

# STATE-004 outcome constants (2026-09-06). The check body was extracted from
# _reset_for_new_day into _run_overnight_position_check() so it can ALSO run
# from a pre-market hook, closing the "restart gap": if no process survives
# across ET midnight, every process starts with the date already stamped to
# today, _reset_for_new_day never fires, and the overnight check is silently
# skipped for that day. The two call sites diverge only on READ_FAILED — see
# _run_overnight_position_check's docstring.
# Latest ET wall-clock time at which the pre-market overnight check may START.
#
# WHY A MARGIN AND NOT SIMPLY 09:30: the check reads the WHOLE account (no
# symbol or variant filter), so it must complete before ANY variant can hold a
# legitimate position, or it would read that position as an overnight
# emergency and halt. The fleet's true floor is 09:30, not 09:45 — variant F
# (Ghauri) sets entry_times = [09:30] and is event-triggered from the open.
#
# The check's own worst case is ~4 minutes (STATE004_MAX_ATTEMPTS attempts at
# BrokerClient's ~35s HTTP timeout, plus 3 x STATE004_RETRY_DELAY_S between
# them, plus the 20s confirm-before-alarm sleep). 09:20 leaves ~10 minutes of
# headroom over that pathological case before the 09:30 open.
#
# INVARIANT (asserted in tests): this constant plus the worst-case check
# duration must stay strictly earlier than the earliest possible entry across
# EVERY variant. If a variant is ever configured to enter before ~09:30, move
# this earlier or give the check a per-variant scope.
OVERNIGHT_CHECK_WINDOW_END_ET = dt_time(9, 20)

OVERNIGHT_CHECK_CLEAN = "clean"
OVERNIGHT_CHECK_POSITIONS = "positions_confirmed"
OVERNIGHT_CHECK_READ_FAILED = "read_failed"
OVERNIGHT_CHECK_ALREADY_DONE = "already_done"
OVERNIGHT_CHECK_SKIPPED_HALTED = "skipped_halted"

# MKT-034: VIX-scaled entry time shifting (DISABLED since v1.10.3 — code preserved)
# When enabled via vix_time_shift.enabled, these slots replace config entry_times.
ALL_ENTRY_SLOTS = [
    dt_time(11, 14, 30),  # Slot 0: VIX < 20 start
    dt_time(11, 44, 30),  # Slot 1: VIX 20-23 start
    dt_time(12, 14, 30),  # Slot 2: VIX >= 23 start (floor)
    dt_time(12, 44, 30),  # Slot 3
    dt_time(13, 14, 30),  # Slot 4
    dt_time(13, 44, 30),  # Slot 5
    dt_time(14, 14, 30),  # Slot 6
]
VIX_GATE_CHECK_SECONDS_BEFORE = 30  # Check VIX 30s before entry
VIX_GATE_FLOOR_SLOT = 2  # Index into ALL_ENTRY_SLOTS that always enters

# POS-003 (2026-06-23): how long a conid the bot ITSELF just closed is exempt
# from the orphan sweep — IBKR's positions feed can keep showing a closed leg
# for >80s (a TP-closed leg lingered 83s, outlasting the 30s confirm window and
# firing a spurious CRITICAL on live C). A close that persists past this grace is
# a real problem (the close didn't take) and is still surfaced.
RECON_CLOSE_SETTLE_GRACE_S = 300

# Configure module logger
logger = logging.getLogger(__name__)


# =============================================================================
# TREND DETECTION
# =============================================================================

class TrendSignal(Enum):
    """
    Trend direction signal based on EMA crossover.

    Detection logic:
    - BULLISH: 20 EMA > 40 EMA by more than threshold (uptrend)
    - BEARISH: 20 EMA < 40 EMA by more than threshold (downtrend)
    - NEUTRAL: EMAs are within threshold of each other (range-bound)
    """
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"


# =============================================================================
# EXTENDED ENTRY CLASS
# =============================================================================

@dataclass
class HydraIronCondorEntry(IronCondorEntry):
    """
    Extended IronCondorEntry that tracks which sides were placed.

    For trend-following entries, only one side may be placed:
    - BULLISH trend: put_only = True (only put spread placed)
    - BEARISH trend: call_only = True (only call spread placed)
    - NEUTRAL: full IC (both sides placed, call_only=False, put_only=False)

    One-sided entries are ONLY allowed for clear trending markets.
    In NEUTRAL markets, if either side is non-viable, the entry is skipped.

    Override reasons (Fix #49):
    - "trend": One-sided due to EMA trend filter (BULLISH/BEARISH)
    - "mkt-011": One-sided due to credit gate in trending market
    - "mkt-010": One-sided due to illiquidity fallback in trending market
    - None: Full IC (no override)
    """
    # Track what was actually placed
    call_only: bool = False   # Only call spread was placed (bearish signal)
    put_only: bool = False    # Only put spread was placed (bullish signal)
    trend_signal: Optional[TrendSignal] = None  # The trend signal at entry time

    # Fix #49: Track why entry became one-sided (for correct logging)
    override_reason: Optional[str] = None  # "trend", "mkt-011", "mkt-010", "mkt-035", "mkt-038", "mkt-040", "upday-035", "downday-035", "base-downday", or None

    # Fix #59: Track EMA values at entry time for Trades tab logging
    ema_20_at_entry: Optional[float] = None
    ema_40_at_entry: Optional[float] = None

    # MKT-018: True if closed early by ROC threshold (display only)
    early_closed: bool = False

    # MKT-033: Long leg salvage tracking (sell long after short stopped if profitable)
    call_long_sold: bool = False
    put_long_sold: bool = False
    call_long_sold_revenue: float = 0.0  # Gross revenue (fill_price × 100 × contracts)
    put_long_sold_revenue: float = 0.0   # Gross revenue (fill_price × 100 × contracts)

    # MKT-036: Stop confirmation timer (75s sustained breach before executing stop)
    call_breach_time: Optional[datetime] = None   # When call side first breached stop level
    put_breach_time: Optional[datetime] = None    # When put side first breached stop level
    call_breach_count: int = 0                    # How many times call side breached and recovered
    put_breach_count: int = 0                     # How many times put side breached and recovered

    # Skip tracking: human-readable reason when entry is fully skipped (both sides)
    skip_reason: str = ""  # e.g. "MKT-011: both sides below minimum credit"

    # MKT-041: Cushion recovery exit — close side that nearly stopped then recovered
    call_hit_danger: bool = False   # True if call spread_value reached >= nearstop_pct × stop_level
    put_hit_danger: bool = False    # True if put spread_value reached >= nearstop_pct × stop_level

    @property
    def is_one_sided(self) -> bool:
        """True if only one side was placed (not a full IC)."""
        return self.call_only or self.put_only

    @property
    def total_credit(self) -> float:
        """Total credit received (may be just one side for trend entries)."""
        if self.call_only:
            return self.call_spread_credit
        elif self.put_only:
            return self.put_spread_credit
        return self.call_spread_credit + self.put_spread_credit


# =============================================================================
# HYDRA STRATEGY
# =============================================================================

# Greeks are analytics-only, so retrying them is free — and the first attempt
# lands inside the snapshot warmup window, which is why ~1 entry in 4 on the
# dry-run variants recorded a NULL delta for weeks. 3 attempts at 5s then 10s
# comfortably clears the ~6s warmup budget.
GREEKS_FETCH_ATTEMPTS = 3
GREEKS_RETRY_DELAY_S = 5.0


class HydraStrategy(MEICStrategy):
    """
    HYDRA (Trend Following Hybrid) Strategy Implementation.

    Extends MEICStrategy with EMA-based trend detection and credit validation:
    - Before each entry, checks 20 EMA vs 40 EMA on SPX 1-minute bars
    - Signal is informational only — logged and stored but does NOT drive entry type
    - All entries are full ICs, put-only (MKT-011/MKT-032), or call-only (MKT-035/038/040)

    Key Features (HYDRA specific, beyond base MEIC):
    - EMA Trend Signal: Informational only (logged/stored, never drives entry type)
    - Credit Gate (MKT-011): Estimates credit BEFORE placing orders. Thresholds are
      VIX-regime-dependent (see VIX Regime below); base min_viable_credit_per_side ($2.00)
      and min_viable_credit_put_side ($2.75) are overridden by vix_regime.min_call_credit /
      min_put_credit at every VIX level in live config. MKT-029 graduated fallback to
      min_credit - $0.10. Call non-viable → put-only entry (MKT-032/MKT-039, VIX < 15).
      Put non-viable → call-only entry (MKT-040, 89% WR).
    - Progressive Call Tightening (MKT-020): Scans from 2.5x OTM inward for viable credit
    - Progressive Put Tightening (MKT-022): Scans from 2.75x OTM inward for viable credit
    - VIX-Scaled Spread Width (MKT-027): round(VIX × 6.0 / 5) × 5, floor 25pt, cap CONFIGURABLE
      via max_spread_width per config. Live values: variant A=75pt; variant B=75pt
      (matches A; tests Brandon additions in isolation); variant C uses Brandon's
      narrow_spread override (5pt at VIX<22, 10pt otherwise) instead of MKT-027.
    - Buffer Decay (MKT-042): Stop buffer starts at 2.5x, decays to 1x over 4.0 hours
    - Calm Entry (MKT-043): Delays entry up to 5min when SPX >15pt move in 3min
    - Anti-Whipsaw: Skips entries when intraday range > 1.75x expected move
    - VIX Regime: Adapts entries/credits based on VIX at open (breakpoints [18, 22, 28],
      tuned 2026-04-17). Live VM values: min_call_credit [1.00, 0.50, 0.30, 0.30],
      min_put_credit [1.25, 0.75, 0.50, 0.40], max_entries [2, 2, 2, 1].
      E#1 (10:15) is dropped at ALL VIX levels (was worst slot: 24% WR, -$79/entry).
      VIX<18: E#2+E#3 ($1.00/$1.25). VIX 18-22: E#2+E#3 ($0.50/$0.75).
      VIX 22-28: E#2+E#3 ($0.30/$0.50). VIX>=28: E#3 only ($0.30/$0.40).
      Floors are regime-dependent (= min_credit - $0.10). Code drops EARLIEST entries.
    - Down-Day Call-Only: DISABLED 2026-04-19 (base_entry_downday_callonly_pct: null after
      A/B sweep showed negative EV at every threshold). Code preserved.
    - FOMC T+1 Blackout: ALL entries skipped on day after FOMC (fomc_t1_skip_enabled: true).
      MKT-038 call-only legacy path is DISABLED on VM (superseded by full skip 2026-04-19).
    - dry_run_force_normal_day: When True AND dry_run is True, FOMC date-based skips are
      bypassed for full-data variant comparison experiments. Live mode unaffected.
    - Early Close (MKT-018): INTENTIONALLY DISABLED. Hold-to-expiry outperforms.
    - Stop formula: total_credit + asymmetric buffer (call $0.75, put $1.75 globally;
      Option B per-VIX-regime overrides applied at first entry — see VIX Regime config).
    - Variant comparison (N-way): HYDRA_VARIANT_ID env var routes data paths to
      data/variant_<id>/ for parallel A/B/C dry-run experiments. api_pacing_multiplier
      scales monitoring/heartbeat intervals per variant (A=1.0, B=1.5, C=2.0).

    All other functionality (stop losses, position management, reconciliation)
    is inherited from MEICStrategy.

    Version: 1.25.0 (2026-04-30 / N-way variants 2026-05-01)
    """

    # Bot name for Position Registry - overrides MEIC's hardcoded "MEIC"
    # This ensures HYDRA positions are isolated in the registry
    BOT_NAME = "HYDRA"

    # 2026-08-28 audit (cosmetic): get_detailed_position_status()'s "Up-day/
    # Down-day ... E1-EN: full IC" heartbeat line describes the base-entry
    # schedule (entry_times, base_entry_downday_callonly_pct, E6/E7
    # conditionals) — meaningless for a subclass whose entries aren't
    # clock-scheduled at all (Ghauri fires on an EM-boundary touch, not a
    # slot count). Overridden False there so the heartbeat doesn't print a
    # misleading "full IC" label for a strategy that never places one.
    # Strangle keeps this True — it genuinely reuses the scheduled-entry
    # machinery unchanged, so the label is accurate for it.
    _show_ic_schedule_in_heartbeat = True

    # Class-level defaults so these always exist even if a stop-level recompute
    # is triggered during the state-reload path BEFORE __init__ assigns them
    # (line ~777). Without this, the first state-save after a restart logged a
    # caught "no attribute 'buffer_decay_start_mult'" error every startup
    # (pre-existing, non-fatal). __init__ overrides both from config.
    buffer_decay_start_mult = None
    buffer_decay_hours = None

    def __init__(
        self,
        broker: IBClient,
        config: Dict[str, Any],
        logger_service: Any,
        dry_run: bool = False,
        alert_service: Optional[AlertService] = None,
    ):
        """
        Initialize the HYDRA strategy.

        Args:
            broker: Connected IBClient (Interactive Brokers adapter) —
                the sole broker for every read and write path.
            config: Strategy configuration dictionary
            logger_service: Trade logging service
            dry_run: If True, simulate trades without placing real orders
            alert_service: Optional AlertService for Telegram/Email notifications
        """
        # Stored on self BEFORE the super().__init__() call so any HYDRA
        # methods that fire during the base __init__ (e.g. recovery
        # hooks) can use it.
        self.broker: IBClient = broker

        # Initialize trend filter config BEFORE calling super().__init__
        # because parent __init__ calls methods that might need these values
        self.trend_config = config.get("trend_filter", {})
        self.trend_enabled = self.trend_config.get("enabled", True)
        self.ema_short_period = self.trend_config.get("ema_short_period", 20)
        self.ema_long_period = self.trend_config.get("ema_long_period", 40)
        self.ema_neutral_threshold = self.trend_config.get("ema_neutral_threshold", 0.002)
        self.recheck_each_entry = self.trend_config.get("recheck_each_entry", True)
        self.chart_bars_count = self.trend_config.get("chart_bars_count", 50)
        self.chart_horizon_minutes = self.trend_config.get("chart_horizon_minutes", 1)

        # Track current trend signal and EMA values for logging
        self._current_trend: Optional[TrendSignal] = None
        self._last_trend_check: Optional[datetime] = None
        self._last_ema_short: float = 0.0
        self._last_ema_long: float = 0.0
        self._last_ema_diff_pct: float = 0.0

        # CRITICAL: Set state/metrics file paths BEFORE calling parent init
        # Parent's __init__ calls _recover_positions_from_saxo() which needs the correct state file
        # and _load_cumulative_metrics() which needs the correct metrics file
        # This prevents conflicts when both MEIC and HYDRA run simultaneously
        self.state_file = HYDRA_STATE_FILE
        self.metrics_file = HYDRA_METRICS_FILE

        # Stop buffer: stop = credit + buffer (Brian's approach)
        # Must be set BEFORE super().__init__() because recovery uses it
        # Config stores in per-contract dollars ($0.10), multiply by 100 for total dollars ($10)
        strategy_cfg = config.get("strategy", {})
        self.call_stop_buffer = strategy_cfg.get("call_stop_buffer", 0.75) * 100
        # MKT-036: Asymmetric put stop buffer (wider buffer avoids false put stops)
        # If not set, falls back to call_stop_buffer for both sides
        put_buf = strategy_cfg.get("put_stop_buffer", None)
        self.put_stop_buffer = put_buf * 100 if put_buf is not None else self.call_stop_buffer
        if self.put_stop_buffer != self.call_stop_buffer:
            logger.info(f"  Asymmetric stop buffer: call=${self.call_stop_buffer/100:.2f}, put=${self.put_stop_buffer/100:.2f}")

        # A2 (2026-06-10) %-of-width narrow-spread stop — config-gated, default OFF
        # (A and un-migrated C keep the credit+buffer stop). When enabled, the stop
        # TRIGGER becomes pct_of_width × width × 100 × contracts (a consistent
        # %-of-max regardless of width) instead of the fixed-$ credit+buffer, which
        # fires at 55-89% of max on 5pt spreads. Buffer decay is bypassed in this
        # mode (it would re-widen the trigger). settlement_hold: on a defined-risk
        # spread already deep ITM in the final minutes, prefer the 4pm cash
        # settlement (intrinsic for $0) over a wide-quote marketable buy-back.
        _nss = strategy_cfg.get("narrow_spread_stop", {}) or {}
        self.narrow_spread_stop_enabled = bool(_nss.get("enabled", False))
        self.narrow_spread_stop_pct = float(_nss.get("pct_of_width", 0.40))
        # SHADOW (2026-06-11): compute the %-of-width trigger and LOG when it
        # WOULD fire each tick, WITHOUT acting (the credit+buffer stop stays the
        # acting stop). Set with enabled=false to run a zero-risk head-to-head on
        # the LIVE variant C before flipping the %-of-width stop on. The
        # Brandon monitoring loop calls _brandon_check_pctwidth_shadow_stop.
        self.narrow_spread_stop_shadow = bool(_nss.get("shadow", False))
        # CONFIRMED shadow (2026-06-25): a SECOND shadow variant that requires the
        # %-of-width breach to PERSIST this many seconds before it "would fire"
        # (MKT-046-style), to filter the whipsaw spikes that recover — the
        # premature stops that made the raw %-width shadow net-negative over C's
        # history. Logged as A2-SHADOW-CONFIRMED; never acts.
        self.narrow_spread_stop_confirm_seconds = float(_nss.get("confirm_seconds", 10.0))
        _sh = _nss.get("settlement_hold", {}) or {}
        self.settlement_hold_enabled = bool(_sh.get("enabled", True))
        self.settlement_hold_itm_pct = float(_sh.get("itm_pct_of_width", 0.70))
        self.settlement_hold_minutes = float(_sh.get("minutes_before_close", 20.0))
        if self.narrow_spread_stop_enabled:
            logger.info(
                f"  A2 narrow-spread stop ENABLED: trigger at {self.narrow_spread_stop_pct:.0%} of width "
                f"| settlement-hold {'on' if self.settlement_hold_enabled else 'off'} "
                f"(>{self.settlement_hold_itm_pct:.0%} ITM within {self.settlement_hold_minutes:.0f}min of close)"
            )

        # MKT-046: anti-spike breach-confirmation window (seconds), used by
        # _check_stop_with_confirmation when MKT-036 (the 75s timer) is
        # disabled — which it is on every variant. Was a hardcoded 10s
        # constant; made configurable 2026-08-28 after a full-history study
        # of B (16 delayed stops, 3 months) and C (6 delayed stops) found
        # ZERO cases where the wait ever avoided a stop that didn't happen
        # anyway, and 19 of 22 delayed stops closed at a WORSE price for
        # having waited (never better) — see bots/hydra/__init__.py version
        # history for the full study. Defaults to 10.0 (unchanged behavior)
        # everywhere except where a variant's own config overrides it.
        self.mkt046_confirm_seconds = float(strategy_cfg.get("mkt046_confirm_seconds", 10.0))

        # Price-based stop: trigger when SPX reaches within N points of the short strike.
        # When set, replaces the credit-based spread-value check for ALL entry types
        # (full IC, call-only, put-only). Set to None to use credit-based stop (default).
        # Must be set BEFORE super().__init__() so recovery can use it.
        _price_stop = strategy_cfg.get("price_based_stop_points", None)
        self.price_based_stop_points: Optional[float] = float(_price_stop) if _price_stop is not None else None
        if self.price_based_stop_points is not None:
            logger.info(f"  Price-based stop: ENABLED — trigger {self.price_based_stop_points} pts from short strike")
        else:
            logger.info(f"  Price-based stop: DISABLED — using credit-based stop")

        # MKT-025: short_only_stop needed by _save_state_to_disk() during recovery
        long_salvage = config.get("long_salvage", {})
        self.short_only_stop = long_salvage.get("short_only_stop", False)

        # MKT-035: downday_theoretical_put_credit must be set BEFORE
        # super().__init__() because the MEIC base __init__ runs position
        # recovery, which (re)computes call-only stop levels and reads
        # this value. Without it the getattr fallback uses $2.60 instead
        # of the configured value. (Post-F4.8 HYDRA recovery is
        # state-file-authoritative and no longer calls
        # _reconstruct_entry_from_positions, but the set-before-super
        # ordering is still required for the base __init__'s use.)
        self.downday_theoretical_put_credit = float(strategy_cfg.get("downday_theoretical_put_credit", 2.60)) * 100

        # API pacing multiplier — multiplies the monitoring loop's recommended
        # check interval AND main.py's status_interval so non-canonical
        # variants pace their IBKR calls more loosely. Defaults to 1.0
        # (no change). When 3+ variants run simultaneously, this helps keep
        # combined IBKR traffic under the broker's global rate gate
        # (CALYPSO_IBKR_MAX_RPS=5, below IBKR's 10 req/s/session).
        # Variant A: 1.0 (live, safety-critical), B: 2.0, C: 2.0.
        # Vigilant mode is intentionally NOT scaled — when a stop is near, we
        # need fast detection on every variant (still cheap because vigilant
        # only kicks in for one entry at a time).
        # L-M11: read from the strategy block first, then fall back to the
        # config ROOT. B/C configs historically placed api_pacing_multiplier at
        # the root, so a strategy-block-only read silently left them at 1.0x
        # (full 10s cadence) instead of the intended 2.0x — extra IBKR request
        # pressure that the pacing design exists to avoid.
        self.api_pacing_multiplier = float(
            strategy_cfg.get(
                "api_pacing_multiplier",
                config.get("api_pacing_multiplier", 1.0),
            )
        )
        if self.api_pacing_multiplier != 1.0:
            logger.info(f"  API pacing multiplier: {self.api_pacing_multiplier}x (variant={HYDRA_VARIANT_ID or 'a'})")

        # Directional pivot strategy (introduced 2026-05-01 in v1.26.0).
        # Two behaviors gated by `directional_pivot.enabled`:
        #   1. Pre-entry defer gate: if SPX is already >= threshold from
        #      session open at an entry time, mark the entry DEFERRED and
        #      watch for the band re-entry for up to `pre_entry_defer_minutes`.
        #      Place if SPX returns inside the band; skip if window expires.
        #   2. Continuous breach monitor: at any time during the day, if SPX
        #      breaches +/-threshold from open, close all OPEN base entries
        #      (E#1, E#2) via the configured `close_mode`:
        #         - "stressed_only": close only the side facing the move
        #         - "both_sides":    close all 4 legs of each base entry
        #      Conditional E#3 (Upday-035 / Downday-035) is unaffected — it
        #      evaluates SPX-vs-open at 14:00 independently of pivot history.
        #
        # When `enabled: false`, all checks no-op and the standard MEIC
        # entry/exit paths run unchanged.
        #
        # Status as of v1.27 (Brandon refactor): all variants currently run
        # with `enabled: false`. Variants A baseline + new B/C (Brandon
        # Trojan Horse stack) all leave pivot dormant; new B/C use Brandon's
        # GEX-breach exit signal (shadow) for the same protective role.
        # Pivot logic is preserved as a togglable alternative — flip
        # `directional_pivot.enabled: true` per-variant config to revive.
        pivot_cfg = strategy_cfg.get("directional_pivot", {}) or {}
        self.directional_pivot_enabled = bool(pivot_cfg.get("enabled", False))
        self.directional_pivot_threshold_pct = float(pivot_cfg.get("threshold_pct", 0.0025))
        self.directional_pivot_close_mode = str(pivot_cfg.get("close_mode", "both_sides"))
        self.directional_pivot_defer_minutes = int(pivot_cfg.get("pre_entry_defer_minutes", 15))
        if self.directional_pivot_close_mode not in ("stressed_only", "both_sides"):
            logger.warning(
                f"directional_pivot.close_mode invalid ({self.directional_pivot_close_mode!r}); "
                "falling back to 'both_sides'"
            )
            self.directional_pivot_close_mode = "both_sides"
        if self.directional_pivot_enabled:
            logger.info(
                f"  Directional pivot: ENABLED — threshold {self.directional_pivot_threshold_pct*100:.2f}%, "
                f"close_mode={self.directional_pivot_close_mode}, "
                f"defer_window={self.directional_pivot_defer_minutes}min"
            )

        # MKT-035: _conditional_entry_times must be set BEFORE super().__init__()
        # because _parse_entry_times() (called from super) references it
        # Downday-035 (2026-04-19): new flag `conditional_downday_e6_enabled` OR'd with
        # legacy `conditional_e6_enabled` — both route to the same downday slot.
        conditional_strs = strategy_cfg.get("conditional_entry_times", [])
        e6_enabled = (
            strategy_cfg.get("conditional_e6_enabled", False)
            or strategy_cfg.get("conditional_downday_e6_enabled", False)
        )
        e7_enabled = (
            strategy_cfg.get("conditional_e7_enabled", False)
            or strategy_cfg.get("conditional_downday_e7_enabled", False)
        )
        all_conditional = [
            dt_time(int(p[0]), int(p[1]))
            for p in (t.split(":") for t in conditional_strs)
        ] if conditional_strs else []
        self._conditional_entry_times = []
        for i, t in enumerate(all_conditional):
            if i == 0 and not e6_enabled:
                logger.info(f"Downday-035: E6 disabled via config (conditional_downday_e6_enabled=False)")
                continue
            if i == 1 and not e7_enabled:
                logger.info(f"Downday-035: E7 disabled via config (conditional_downday_e7_enabled=False)")
                continue
            self._conditional_entry_times.append(t)
        self._conditional_downday_times_set = set(self._conditional_entry_times)

        # Upday conditional put-only entries (mirror of MKT-035 for bullish days)
        upday_e6_enabled = strategy_cfg.get("conditional_upday_e6_enabled", False)
        upday_e7_enabled = strategy_cfg.get("conditional_upday_e7_enabled", False)
        self._conditional_upday_entry_times = []
        for i, t in enumerate(all_conditional):
            if i == 0 and not upday_e6_enabled:
                continue
            if i == 1 and not upday_e7_enabled:
                continue
            self._conditional_upday_entry_times.append(t)
        self._conditional_upday_times_set = set(self._conditional_upday_entry_times)

        # Merge: add any upday times not already covered by downday list into _conditional_entry_times
        # so _parse_entry_times() includes them in entry_times
        _extra_upday = [t for t in self._conditional_upday_entry_times
                        if t not in self._conditional_downday_times_set]
        if _extra_upday:
            self._conditional_entry_times = self._conditional_entry_times + _extra_upday

        self._base_entry_count = 0  # Set in _parse_entry_times after entry_times is built

        # Anti-whipsaw filter: skip entry if SPX intraday range > mult × expected daily move
        # Expected move = SPX_open × VIX_open / 100 / sqrt(252)
        # None = disabled. 1.5 = skip if range > 1.5× expected move.
        _whipsaw = strategy_cfg.get("whipsaw_range_skip_mult", None)
        self.whipsaw_range_skip_mult: Optional[float] = float(_whipsaw) if _whipsaw is not None else None
        if self.whipsaw_range_skip_mult is not None:
            logger.info(f"  Anti-whipsaw filter: ENABLED — skip entry if range > {self.whipsaw_range_skip_mult}× expected move")

        # Day-of-week max entries: MUST be set BEFORE super().__init__() because
        # _parse_entry_times() (called from super) references it
        _dow_max_raw = strategy_cfg.get("dow_max_entries", {})
        self.dow_max_entries = {int(k): int(v) for k, v in _dow_max_raw.items()} if _dow_max_raw else {}

        # Dashboard: server-side P&L history (persists across page refreshes / clients)
        # Each element: {"time": "HH:MM", "pnl": float}
        # Accumulated each heartbeat, one point per minute, reset daily
        # MUST be set BEFORE super().__init__() — recovery restores saved history
        self._pnl_history: list = []

        # Call parent init (this sets up everything else including recovery)
        super().__init__(broker, config, logger_service, dry_run, alert_service)

        logger.info(f"HYDRA using state file: {self.state_file}")
        logger.info(f"HYDRA using metrics file: {self.metrics_file}")

        # DataRecorder: real-time SQLite writes (non-critical, never affects trading)
        self._data_recorder = None
        self._last_stop_time = None  # For cascade gap tracking
        self._last_margin_snapshot = {}  # From _check_buying_power
        try:
            from shared.data_recorder import DataRecorder
            # Ensure the variant data directory exists so sqlite3.connect()
            # doesn't fail on a fresh variant B install (data/variant_b/).
            os.makedirs(DATA_DIR, exist_ok=True)
            db_path = os.path.join(DATA_DIR, "backtesting.db")
            self._data_recorder = DataRecorder(db_path)
            self._data_recorder.ensure_schema()
            logger.info(f"DataRecorder initialized: {db_path}")
        except Exception as e:
            logger.warning(f"DataRecorder init failed (non-critical): {e}")

        self._bot_start_time = datetime.now()

        # Restore market_data OHLC from state file at startup (regardless of
        # dry-run / position-recovery flow). The standard recovery path
        # `_recover_positions_from_saxo` short-circuits in dry mode, leaving
        # `_load_state_file_history` (which restores OHLC) un-called. On a
        # mid-day restart that means market_data.spx_open / vix_open default
        # to 0.0 and the next SPX/VIX tick captures the *current* price as
        # "open" — wrong by however far SPX has moved since the actual 9:30
        # capture earlier in the day. The directional-pivot strategy uses
        # spx_open as the breach reference, so an incorrect anchor would
        # cause spurious or missed pivot triggers. Idempotent — runs once
        # at startup and only restores when the state file is for today.
        self._restore_market_ohlc_from_state_file_unconditional()

        logger.info(f"HYDRA Strategy initialized")
        # v8: prominent contract count line so log dumps immediately show the multiplier.
        # Warning prefix when > 1 makes it unmissable in journalctl.
        _cpe = self.contracts_per_entry
        logger.info(
            f"  Contracts per entry: {_cpe}"
            + ("  \u26a0\ufe0f  (all P&L/credit/stop figures scale \u00d7{})".format(_cpe) if _cpe > 1 else "")
        )
        logger.info(f"  Trend filter enabled: {self.trend_enabled}")
        logger.info(f"  EMA periods: {self.ema_short_period}/{self.ema_long_period}")
        logger.info(f"  Neutral threshold: {self.ema_neutral_threshold * 100:.2f}%")
        logger.info(f"  Recheck each entry: {self.recheck_each_entry}")

        # MKT-018: Early close based on Return on Capital (ROC)
        # INTENTIONALLY DISABLED: Backtest showed no ROC configuration beats hold-to-expiry.
        # Code preserved but dormant — set early_close_enabled=true in config to re-enable.
        # See docs/HYDRA_EARLY_CLOSE_ANALYSIS.md for full analysis.
        strategy_config = config.get("strategy", {})
        self.early_close_enabled = bool(strategy_config.get("early_close_enabled", False))
        self.early_close_roc_threshold = float(strategy_config.get("early_close_roc_threshold", 0.03))
        self.early_close_cost_per_position = float(strategy_config.get("early_close_cost_per_position", 5.00))
        self._early_close_triggered = False
        self._early_close_time = None   # ET datetime when early close triggered
        self._early_close_pnl = None    # Net P&L locked in at early close
        logger.info(f"  Early close (MKT-018): {'ENABLED' if self.early_close_enabled else 'DISABLED'} at {self.early_close_roc_threshold*100:.1f}% ROC")

        # MKT-047 (2026-06-17): EOD safety flatten. Force-close every open 0DTE
        # short BEFORE the un-closable final-minutes window — earlier on FOMC
        # announcement days — so a late breach can't ride to max loss. On
        # 2026-06-17 (FOMC) variant C's E#1 put stopped at 15:57 but EMERGENCY-001
        # could not fill before the 16:00 expiry ("Order is already expired" ×5)
        # → full put-spread max loss. This is a SAFETY exit (NOT profit-gated like
        # MKT-018) and pairs with the near-expiry MARKET-order escalation in
        # base_strategy._place_marketable_close.
        _eod = strategy_config.get("eod_flatten", {}) or {}
        self.eod_flatten_enabled = bool(_eod.get("enabled", True))
        self.eod_flatten_time_et = str(_eod.get("time_et", "15:50"))
        self.eod_flatten_time_fomc_et = str(_eod.get("time_fomc_et", "15:40"))
        # When within this many minutes of the actual market close, the emergency
        # close escalates straight to a true MARKET order (a crossing limit can
        # chase-and-miss a fast tape near expiry). 0 disables the escalation.
        self.eod_flatten_market_minutes = float(_eod.get("market_order_minutes", 6.0))
        # OTM-skip (2026-06-25; made PER-SIDE 2026-07-06): leave any alive SHORT that
        # is at least this many points OTM to cash-settle worthless for FREE, instead
        # of buying it back in the un-closable window. Data-derived: over 84 days SPX
        # never moved >=20pt in the final 10 min (max 18.4), so a >=20pt-OTM short's
        # settlement risk is ~0% while closing it burns the close cost + commission.
        # Applied PER SIDE: a comfortably-OTM side rides to expiry even when the
        # sibling side on the same entry is at-risk. The old per-ENTRY gate closed
        # BOTH sides whenever EITHER was within the cushion — on 2026-07-06 that bought
        # back C's 72-77pt-OTM puts (calls only ~18pt OTM) for a needless debit +
        # commission, giving back ~$215 of the day's profit for a $0.35 net. Threshold
        # lowered 25 -> 20 the same day to match the 84-day final-10-min max move
        # (18.4pt). 0 disables the skip (always close — the pre-2026-06-25 behavior).
        # Full analysis: docs/HYDRA_HOLD_IF_SAFE_ANALYSIS.md + the final-10-min study.
        self.eod_flatten_skip_otm_pts = float(_eod.get("skip_otm_pts", 20.0))
        self._eod_flatten_done = False  # one-shot latch; reset each new ET day
        # MKT-047-RECHECK: (entry_number, side) -> last-failed-close time.
        # In-memory only (not persisted to hydra_state.json) — a same-day
        # restart during the ~10min EOD tail window resets any cooldown in
        # progress. Low risk: the per-tick wall-clock budget in
        # _check_eod_flatten_recheck already bounds how much a REPEATED
        # failure can compound within a single process lifetime, and a
        # freshly-restarted process re-attempts a failed close immediately
        # rather than silently waiting out a cooldown, which is the safer
        # direction for a safety-net check to fail in.
        self._eod_recheck_failed_at = {}
        # MKT-047-RECHECK: round-robin index into active_entries for
        # _check_eod_flatten_recheck's per-tick iteration order — prevents a
        # perpetually-stuck early entry from starving later entries of
        # recheck coverage across many ticks (round-2 review finding).
        self._eod_recheck_next_start_idx = 0
        logger.info(
            f"  EOD safety flatten (MKT-047): "
            f"{'ENABLED' if self.eod_flatten_enabled else 'DISABLED'} "
            f"@ {self.eod_flatten_time_et} ET ({self.eod_flatten_time_fomc_et} on FOMC); "
            f"MARKET-order close inside {self.eod_flatten_market_minutes:.0f}min of close; "
            f"per-side skip shorts >= {self.eod_flatten_skip_otm_pts:.0f}pt OTM"
        )

        # MKT-021: Pre-entry ROC gate - skip remaining entries if ROC already
        # exceeds early close threshold. Only active when MKT-018 is enabled.
        # Currently disabled (MKT-018 intentionally off).
        self.min_entries_before_roc_gate = int(strategy_config.get("min_entries_before_roc_gate", 3))
        self._roc_gate_triggered = False
        if self.early_close_enabled:
            logger.info(f"  Pre-entry ROC gate (MKT-021): active after {self.min_entries_before_roc_gate} entries")

        # MKT-020: Progressive call OTM tightening - move short call closer to ATM
        # until credit >= min or OTM floor reached
        self.min_call_otm_distance = int(strategy_config.get("min_call_otm_distance", 25))
        logger.info(f"  Progressive call tightening (MKT-020): min OTM {self.min_call_otm_distance}pt")

        # MKT-022: Progressive put OTM tightening - same as MKT-020 but for puts
        self.min_put_otm_distance = int(strategy_config.get("min_put_otm_distance", 25))
        logger.info(f"  Progressive put tightening (MKT-022): min OTM {self.min_put_otm_distance}pt")

        # MKT-023: Smart hold check before early close
        # Only active when MKT-018 is enabled (currently disabled).
        self.hold_check_enabled = bool(strategy_config.get("hold_check_enabled", True))
        self.hold_check_lean_tolerance = float(strategy_config.get("hold_check_lean_tolerance", 1.0))
        if self.early_close_enabled:
            logger.info(f"  Hold check (MKT-023): {'ENABLED' if self.hold_check_enabled else 'DISABLED'} (lean tolerance {self.hold_check_lean_tolerance}%)")

        # MKT-011 one-sided entry toggle — set false to skip entirely when either side is non-viable
        # When true (default): call non-viable + put viable → put-only entry (v1.7.1 behavior)
        # When false: call non-viable → skip entry entirely (pre-v1.7.1 behavior)
        self.one_sided_entries_enabled = strategy_config.get("one_sided_entries_enabled", True)

        # MKT-032/MKT-039: VIX cutoff for put-only entries — at VIX >= threshold, put-only
        # entries skipped (no call hedge in high volatility). Default 15.0 — put-only
        # stop uses credit+buffer ($1.75 put buffer prevents false stops).
        self.put_only_max_vix = float(strategy_config.get("put_only_max_vix", 15.0))
        if self.one_sided_entries_enabled:
            logger.info(f"  One-sided entries: ENABLED (put-only allowed when VIX < {self.put_only_max_vix})")
        else:
            logger.info(f"  One-sided entries: DISABLED (skip if either side non-viable)")

        # MKT-048 (2026-06-22): fillability gate. MKT-011 decides viability on
        # MID prices, but real fills are long@ask / short@bid — so a side can
        # clear the mid threshold yet be UNFILLABLE as a credit spread (its
        # short_bid − long_ask is a debit). That side then fails at leg 3 when
        # the placement net-credit floor refuses to leg into a debit, AFTER
        # buying the protective long: 3 retries, long-leg bleed, a HIGH
        # watchdog alert, and put-only anyway (2026-06-22 C Entry#1). When
        # enabled (default), the gate vetoes such a side UP FRONT so the
        # existing one-sided routing books it cleanly with zero retries. The
        # veto is FAIL-OPEN — it only fires on a CONFIRMED debit, never on a
        # missing / crossed quote. Set false to restore pure mid-based gating.
        self.mkt011_fillability_gate_enabled = bool(
            strategy_config.get("mkt011_fillability_gate_enabled", True)
        )
        logger.info(
            f"  MKT-048 fillability gate: "
            f"{'ENABLED' if self.mkt011_fillability_gate_enabled else 'DISABLED'}"
        )

        # Override min credit from base class $0.50 for HYDRA.
        # NOTE: These base values are effectively dead when vix_regime is enabled and all
        # regime slots are filled (live config as of 2026-04-14). _apply_vix_regime_overrides()
        # overwrites these with vix_regime.min_call_credit / min_put_credit per VIX zone.
        # They are retained as a safety fallback if vix_regime.enabled=false.
        self.min_viable_credit_per_side = strategy_config.get("min_viable_credit_per_side", 2.0) * 100

        # Separate put minimum credit (same caveat as above — overridden by VIX regime).
        self.min_viable_credit_put_side = strategy_config.get("min_viable_credit_put_side", 2.75) * 100

        # MKT-029: Configurable credit floors (hard floor after graduated fallback).
        # If not set, falls back to min - $0.10 (legacy behavior).
        # NOTE: When vix_regime applies, _apply_vix_regime_overrides() recomputes these as
        # min_credit - $0.10 per regime, so the top-level values are only used if the
        # regime is disabled.
        _call_floor = strategy_config.get("call_credit_floor", None)
        _put_floor = strategy_config.get("put_credit_floor", None)
        # AUDIT #62: the legacy "min - $0.10" fallback floor MUST stay a positive
        # credit. For sub-$0.10 regime/min credits it would otherwise go to 0 or
        # negative, and the credit-viability gate (which accepts a side when
        # estimated >= floor) would then pass a net-DEBIT spread as a "minimum
        # viable CREDIT". Clamp to 1 cent. Explicit operator-set floors are
        # honored as-is.
        self.call_credit_floor = float(_call_floor) * 100 if _call_floor is not None else max(1, self.min_viable_credit_per_side - 10)
        self.put_credit_floor = float(_put_floor) * 100 if _put_floor is not None else max(1, self.min_viable_credit_put_side - 10)
        logger.info(
            f"  Min viable credit - call: ${self.min_viable_credit_per_side / 100:.2f} "
            f"(floor: ${self.call_credit_floor / 100:.2f}), "
            f"put: ${self.min_viable_credit_put_side / 100:.2f} "
            f"(floor: ${self.put_credit_floor / 100:.2f})"
        )

        # MKT-024: Wider starting OTM multipliers
        # Start strike search at N× the VIX-adjusted distance so MKT-020/022
        # scan a wider range. Gives more breathing room on volatile days.
        self.call_starting_otm_multiplier = float(strategy_config.get("call_starting_otm_multiplier", 3.5))
        self.put_starting_otm_multiplier = float(strategy_config.get("put_starting_otm_multiplier", 4.0))
        logger.info(f"  Starting OTM multipliers (MKT-024): call ×{self.call_starting_otm_multiplier}, put ×{self.put_starting_otm_multiplier}")

        # MKT-027: VIX-scaled spread width (continuous formula replaces step function)
        # Pushes long legs further OTM on high-VIX days → cheaper longs → higher net credit → more stop cushion
        self.spread_vix_multiplier = float(strategy_config.get("spread_vix_multiplier", 6.0))
        self.max_spread_width = int(strategy_config.get("max_spread_width", 110))

        # MKT-028: Asymmetric spread widths — put longs cost 7× more than calls due to skew.
        # Wider put spreads push longs further OTM = cheaper.
        # margin = max(call_width, put_width), so wider puts don't require wider calls.
        self.call_min_spread_width = int(strategy_config.get("call_min_spread_width", 25))
        self.put_min_spread_width = int(strategy_config.get("put_min_spread_width", 25))
        logger.info(f"  Spread width (MKT-027/028): VIX × {self.spread_vix_multiplier}, "
                    f"call floor={self.call_min_spread_width}pt, put floor={self.put_min_spread_width}pt, "
                    f"cap={self.max_spread_width}pt")

        # MKT-031: Smart entry windows (top-level config, same as trend_filter)
        smart_entry = config.get("smart_entry", {})
        self.smart_entry_enabled = smart_entry.get("enabled", False)
        self.scout_window_minutes = smart_entry.get("window_minutes", DEFAULT_SCOUT_WINDOW_MINUTES)
        self.scout_score_threshold = smart_entry.get("score_threshold", DEFAULT_SCOUT_SCORE_THRESHOLD)
        self.scout_momentum_threshold = smart_entry.get("momentum_threshold_pct", 0.05)
        logger.info(f"  Smart entry (MKT-031): {'ENABLED' if self.smart_entry_enabled else 'DISABLED'} "
                    f"(window={self.scout_window_minutes}min, threshold={self.scout_score_threshold})")
        if self.vix_gate_enabled:
            schedule_str = ", ".join(t.strftime('%H:%M:%S') for t in self.entry_times)
            logger.info(f"  VIX time shift (MKT-034): ENABLED "
                        f"(medium={self.vix_medium_threshold}, high={self.vix_high_threshold})")
            logger.info(f"  Default schedule: [{schedule_str}]")
        else:
            logger.info(f"  VIX time shift (MKT-034): DISABLED")

        # MKT-025/MKT-033: Short-only stop + long leg salvage (configurable)
        # Note: self.short_only_stop already set before super().__init__() (line ~263)
        long_salvage = config.get("long_salvage", {})
        self.long_salvage_enabled = long_salvage.get("enabled", True)
        self.long_salvage_min_profit = float(long_salvage.get("min_profit", 10.0))
        logger.info(f"  Stop mode: {'SHORT-ONLY + salvage (MKT-025/033)' if self.short_only_stop else 'BOTH LEGS closed'}")
        if self.short_only_stop:
            logger.info(f"  Long salvage (MKT-033): {'ENABLED' if self.long_salvage_enabled else 'DISABLED'} "
                        f"(min_profit=${self.long_salvage_min_profit:.0f})")

        # MKT-035: Call-only on down days — when SPX drops threshold% below
        # today's open, place call spread only (no puts). 20-day data: down days
        # have 71% put stop rate but only 7% call stop rate. +$920 improvement.
        # Note: _conditional_entry_times and _base_entry_count are set BEFORE super().__init__()
        self.downday_callonly_enabled = strategy_config.get("downday_callonly_enabled", True)
        self.downday_threshold_pct = float(strategy_config.get("downday_threshold_pct", 0.003))  # 0.3%
        self.downday_theoretical_put_credit = float(strategy_config.get("downday_theoretical_put_credit", 2.60)) * 100  # $260
        # Base-entry down-day call-only: base entries convert to call-only when SPX drops >= threshold from open.
        # None = disabled (full IC regardless of direction — backtest-confirmed optimal baseline).
        # Set to 0.004 (0.4%) to match backtest-optimized value.
        _base_pct = strategy_config.get("base_entry_downday_callonly_pct", None)
        self.base_entry_downday_callonly_pct = float(_base_pct) if _base_pct is not None else None
        logger.info(
            f"  Down day filter (MKT-035): {'ENABLED' if self.downday_callonly_enabled else 'DISABLED'} "
            f"(threshold: {self.downday_threshold_pct * 100:.1f}%, "
            f"theoretical put: ${self.downday_theoretical_put_credit / 100:.2f}, "
            f"conditional entries: {len(self._conditional_entry_times)})"
        )
        if self.base_entry_downday_callonly_pct is not None:
            logger.info(
                f"  Base-entry down-day call-only: ENABLED "
                f"(threshold: {self.base_entry_downday_callonly_pct * 100:.1f}% drop from open, applies to base entries)"
            )
        else:
            logger.info("  Base-entry down-day call-only: DISABLED")
        # Upday put-only conditional (mirror of MKT-035)
        self.upday_putonly_enabled = bool(
            strategy_config.get("conditional_upday_e6_enabled", False) or
            strategy_config.get("conditional_upday_e7_enabled", False)
        )
        self.upday_threshold_pct = float(strategy_config.get("upday_threshold_pct", 0.0025))  # 0.25%
        self.upday_reference = strategy_config.get("upday_reference", "open")
        logger.info(
            f"  Up day filter: {'ENABLED' if self.upday_putonly_enabled else 'DISABLED'} "
            f"(threshold: +{self.upday_threshold_pct * 100:.2f}%, "
            f"reference: {self.upday_reference}, "
            f"upday slots: {len(self._conditional_upday_entry_times)})"
        )

        # Downday-035 (2026-04-19): conditional E6/E7 call-only on down days.
        # Mirror of Upday-035. Separate threshold from legacy `downday_threshold_pct`
        # (which controls heartbeat + _check_downday_filter). New threshold is used by
        # _check_conditional_downday_filter() for the conditional E6/E7 slot only.
        # OR'd with legacy conditional_e6_enabled/e7_enabled for back-compat.
        self.downday_callonly_conditional_enabled = bool(
            strategy_config.get("conditional_downday_e6_enabled", False) or
            strategy_config.get("conditional_downday_e7_enabled", False) or
            strategy_config.get("conditional_e6_enabled", False) or
            strategy_config.get("conditional_e7_enabled", False)
        )
        # Fall back to legacy downday_threshold_pct if new key not set, preserving old behavior.
        self.conditional_downday_threshold_pct = float(
            strategy_config.get(
                "conditional_downday_threshold_pct",
                self.downday_threshold_pct,
            )
        )
        logger.info(
            f"  Downday-035 filter: {'ENABLED' if self.downday_callonly_conditional_enabled else 'DISABLED'} "
            f"(threshold: -{self.conditional_downday_threshold_pct * 100:.2f}%, "
            f"downday slots: {len(self._conditional_downday_times_set)})"
        )

        # MKT-038: Call-only entries on T+1 after FOMC announcement
        # Research: T+1 is 66.7% down days with 23% more volatility.
        # Force call-only entries to avoid put-side exposure.
        self.fomc_t1_callonly_enabled = strategy_config.get("fomc_t1_callonly_enabled", True)
        logger.info(
            f"  FOMC T+1 filter (MKT-038): {'ENABLED' if self.fomc_t1_callonly_enabled else 'DISABLED'}"
        )

        # T+1 blackout (added 2026-04-19): skip ALL entries on day after FOMC
        # announcement. A/B backtest over 2025-01 → 2026-04 (9 T+1 days) showed
        # MKT-038 (call-only force) loses -$425 vs trade-normal; skipping
        # entirely saves +$900 vs trade-normal and +$1,325 vs MKT-038 ON.
        # Mechanism: T+1 is bearish on average (~66% down days) but the 33%
        # up days crush call-only. Neither direction-agnostic strategy wins,
        # so don't trade at all. Takes precedence over MKT-038 when enabled.
        self.fomc_t1_skip_enabled = strategy_config.get("fomc_t1_skip_enabled", False)
        logger.info(
            f"  FOMC T+1 skip: {'ENABLED' if self.fomc_t1_skip_enabled else 'DISABLED'}"
            f"{'  (takes precedence over MKT-038)' if self.fomc_t1_skip_enabled else ''}"
        )

        # MKT-036: Stop confirmation timer — INTENTIONALLY DISABLED.
        # $1.75 put buffer (put_stop_buffer) is the chosen solution instead.
        # Code preserved but dormant. When enabled: requires stop to persist N seconds.
        self.stop_confirmation_enabled = strategy_config.get("stop_confirmation_enabled", False)
        self.stop_confirmation_seconds = int(strategy_config.get("stop_confirmation_seconds", 75))
        logger.info(
            f"  Stop confirmation (MKT-036): {'ENABLED' if self.stop_confirmation_enabled else 'DISABLED'} "
            f"({self.stop_confirmation_seconds}s window)"
        )

        # MKT-043: Calm entry filter — delay entry when SPX is moving fast.
        # Backtest: L3 T15 D5 = Sharpe 2.153, +$2,040 P&L over 938 days.
        self.calm_entry_lookback_min = strategy_config.get("calm_entry_lookback_min", None)
        self.calm_entry_threshold_pts = strategy_config.get("calm_entry_threshold_pts", None)
        self.calm_entry_max_delay_min = strategy_config.get("calm_entry_max_delay_min", None)
        if self.calm_entry_lookback_min is not None:
            logger.info(
                f"  Calm entry (MKT-043): ENABLED "
                f"(lookback {self.calm_entry_lookback_min}min, threshold {self.calm_entry_threshold_pts}pt, "
                f"max delay {self.calm_entry_max_delay_min}min)"
            )
        else:
            logger.info(f"  Calm entry (MKT-043): DISABLED")

        # MKT-042: Time-decaying stop buffer — wider stops early, normal after decay period.
        # Backtest: x2.10 2.0h = Sharpe 2.157, +$10,485 P&L over 938 days.
        self.buffer_decay_start_mult = strategy_config.get("buffer_decay_start_mult", None)
        self.buffer_decay_hours = strategy_config.get("buffer_decay_hours", None)
        if self.buffer_decay_start_mult is not None and self.buffer_decay_hours is not None:
            logger.info(
                f"  Buffer decay (MKT-042): ENABLED "
                f"(start {self.buffer_decay_start_mult:.2f}×, decay to 1× over {self.buffer_decay_hours:.1f}h)"
            )
        else:
            logger.info(f"  Buffer decay (MKT-042): DISABLED")

        # MKT-041: Cushion recovery exit — close side that nearly stopped then recovered.
        # When spread_value reaches >= nearstop_pct × stop_level (danger zone) then
        # drops back to <= recovery_pct × stop_level, close that side.
        # Backtest: N96 R67 = Sharpe 2.182 vs 2.094 baseline (938 days, 1-min data).
        self.cushion_nearstop_pct = strategy_config.get("cushion_nearstop_pct", None)
        self.cushion_recovery_pct = strategy_config.get("cushion_recovery_pct", None)
        if self.cushion_nearstop_pct is not None and self.cushion_recovery_pct is not None:
            logger.info(
                f"  Cushion recovery (MKT-041): ENABLED "
                f"(danger >= {self.cushion_nearstop_pct:.0%} of stop, "
                f"close at <= {self.cushion_recovery_pct:.0%} of stop)"
            )
        else:
            logger.info(f"  Cushion recovery (MKT-041): DISABLED")

        # Skip weekdays: don't trade on specific days (0=Mon..4=Fri)
        self.skip_weekdays = strategy_config.get("skip_weekdays", [])
        if self.skip_weekdays:
            day_names = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri"}
            skip_names = [day_names.get(d, str(d)) for d in self.skip_weekdays]
            logger.info(f"  Skip weekdays: {', '.join(skip_names)}")

        # Day-of-week max entries logging (initialized before super().__init__)
        if self.dow_max_entries:
            day_names = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri"}
            caps = [f"{day_names.get(d, str(d))}={v}e" for d, v in self.dow_max_entries.items()]
            logger.info(f"  Day-of-week entry caps: {', '.join(caps)}")

        # VIX regime: override parameters based on VIX at open
        _vix_regime = strategy_config.get("vix_regime", {})
        self.vix_regime_enabled = _vix_regime.get("enabled", False)
        self.vix_regime_breakpoints = _vix_regime.get("breakpoints", [18.0, 22.0, 28.0])
        self.vix_regime_max_entries = _vix_regime.get("max_entries", [None, None, None, None])
        self.vix_regime_put_stop_buffer = _vix_regime.get("put_stop_buffer", [None, None, None, None])
        self.vix_regime_call_stop_buffer = _vix_regime.get("call_stop_buffer", [None, None, None, None])
        self.vix_regime_min_call_credit = _vix_regime.get("min_call_credit", [None, None, None, None])
        self.vix_regime_min_put_credit = _vix_regime.get("min_put_credit", [None, None, None, None])
        # v7: Shadow OTM targets per regime (observation only — does not affect trading)
        self.shadow_call_otm_targets = _vix_regime.get("shadow_call_otm", self._DEFAULT_SHADOW_CALL_OTM)
        self.shadow_put_otm_targets = _vix_regime.get("shadow_put_otm", self._DEFAULT_SHADOW_PUT_OTM)
        self._vix_regime_applied = False  # set True after first application
        if self.vix_regime_enabled:
            logger.info(
                f"  VIX regime: ENABLED — breakpoints {self.vix_regime_breakpoints}, "
                f"max_entries {self.vix_regime_max_entries}"
            )
            # Option B (2026-04-27): per-zone stop buffer overrides
            logger.info(
                f"  VIX regime stop buffers: call {self.vix_regime_call_stop_buffer}, "
                f"put {self.vix_regime_put_stop_buffer} "
                f"(null = fall back to global ${self.call_stop_buffer/100:.2f}/${self.put_stop_buffer/100:.2f})"
            )
            logger.info(
                f"  VIX regime credit gates: min_call_credit {self.vix_regime_min_call_credit}, "
                f"min_put_credit {self.vix_regime_min_put_credit}"
            )

        # MKT-031: Scouting state (in-memory, no persistence needed)
        self._scouting_active = False
        self._scouting_window_start = None
        self._scouting_entry_index = -1
        self._last_scout_score = 0
        self._last_scout_details = {}
        self._cached_chart_bars = None
        self._cached_chart_time = None

    # =========================================================================
    # OVERRIDE: Spread width with VIX-scaled formula (MKT-027)
    # =========================================================================

    def _get_vix_adjusted_spread_width(self, vix: float, side: str = "call") -> int:
        """
        MKT-027/MKT-028: VIX-scaled spread width with asymmetric floors.

        MKT-027: Continuous formula pushes long legs further OTM on high-VIX days.
        MKT-028: Separate floors for calls (60pt) and puts (75pt) — put longs
        cost 7× more due to skew, so wider put spreads save more.

        Wider put spreads push longs further OTM = cheaper.
        margin = max(call_width, put_width), so narrower calls don't affect margin.

        Args:
            vix: Current VIX level
            side: "call" or "put" — determines which floor to use
        """
        spread_width = self._snap_to_grid(vix * self.spread_vix_multiplier)
        if side == "put":
            spread_width = max(self.put_min_spread_width, spread_width)
        else:
            spread_width = max(self.call_min_spread_width, spread_width)
        spread_width = min(spread_width, self.max_spread_width)  # cap
        return spread_width

    # =========================================================================
    # OVERRIDE: Strike calculation with wider starting OTM (MKT-024)
    # =========================================================================

    def _snap_to_grid(self, value: float) -> float:
        """Round to the nearest strike-grid increment (MKT-024/027 candidate
        generation). Was a hardcoded 5pt grid; now self.strike_increment, so a
        different-increment underlying can be configured. With increment 5
        (the default) this is byte-identical to the old round(x / 5) * 5.
        """
        inc = self.strike_increment
        return round(value / inc) * inc

    def _calculate_strikes(self, entry: HydraIronCondorEntry) -> bool:
        """
        Override base MEIC strike calculation to apply MKT-024 wider starting OTM.

        Uses separate multipliers for call and put starting OTM distances.
        At 2× multiplier, the starting distance is doubled — MKT-020/MKT-022
        then scan inward from there to find the widest viable strike at or
        above the minimum credit threshold.

        This gives puts more breathing room on volatile days (put skew means
        put credit is found much further OTM) while calls still tighten to
        reach the active regime call minimum (with MKT-029 fallback to
        min_credit - $0.10). Credit thresholds are VIX-regime-dependent —
        see _apply_vix_regime_overrides().

        Args:
            entry: HydraIronCondorEntry to populate with strikes

        Returns:
            True if strikes calculated successfully
        """
        spx = self.current_price
        if spx <= 0:
            logger.error("Cannot calculate strikes - no SPX price")
            return False

        vix = self.current_vix
        if vix <= 0:
            logger.warning("No VIX available - using default VIX=15 for strike calculation")
            vix = 15.0

        # Round SPX to nearest 5 (SPX strikes are 5-point increments)
        rounded_spx = self._snap_to_grid(spx)

        # Same base OTM calculation as parent MEIC
        base_distance_at_vix15 = 40  # Points OTM for ~8 delta at VIX 15
        delta_adjustment = 8.0 / self.target_delta
        vix_factor = max(0.7, min(2.5, vix / 15.0))
        otm_distance = base_distance_at_vix15 * vix_factor * delta_adjustment
        otm_distance = self._snap_to_grid(otm_distance)
        otm_distance = max(25, min(120, otm_distance))

        # MKT-024: Apply separate multipliers for wider starting distance.
        # Upper clamp 180 covers max observed settled OTM (Mar 3 VIX 26.5
        # call settled at 116pt) with margin and the theoretical 8-delta
        # strike at VIX 50 (~133pt). Larger clamps just waste MKT-020/022
        # scan distance — settled strikes don't actually land further OTM.
        call_otm = self._snap_to_grid(otm_distance * self.call_starting_otm_multiplier)
        call_otm = max(25, min(180, call_otm))
        put_otm = self._snap_to_grid(otm_distance * self.put_starting_otm_multiplier)
        put_otm = max(25, min(180, put_otm))

        # MKT-027/028: Asymmetric VIX-adjusted spread widths
        call_spread_width = self._get_vix_adjusted_spread_width(vix, "call")
        put_spread_width = self._get_vix_adjusted_spread_width(vix, "put")

        logger.info(
            f"MKT-024 strike calc: VIX={vix:.1f}, base_otm={otm_distance}pt, "
            f"call_otm={call_otm}pt (×{self.call_starting_otm_multiplier}), "
            f"put_otm={put_otm}pt (×{self.put_starting_otm_multiplier}), "
            f"call_spread={call_spread_width}pt, put_spread={put_spread_width}pt"
        )

        # Call side (above current price) — starts wider than base MEIC
        entry.short_call_strike = rounded_spx + call_otm
        entry.long_call_strike = entry.short_call_strike + call_spread_width

        # Put side (below current price) — starts wider than base MEIC
        entry.short_put_strike = rounded_spx - put_otm
        entry.long_put_strike = entry.short_put_strike - put_spread_width

        # MKT-007: Check liquidity and adjust strikes if needed
        expiry = self._get_todays_expiry()
        if expiry:
            # Check short call liquidity (move closer to ATM if illiquid)
            adjusted_call, call_msg = self._adjust_strike_for_liquidity(
                entry.short_call_strike, "Call", expiry,
                adjustment_direction=-1  # Move closer to ATM (lower for calls)
            )
            if adjusted_call and adjusted_call != entry.short_call_strike:
                entry.short_call_strike = adjusted_call
                entry.long_call_strike = adjusted_call + call_spread_width
                logger.info(f"MKT-007: {call_msg}")

            # Check short put liquidity (move closer to ATM if illiquid)
            adjusted_put, put_msg = self._adjust_strike_for_liquidity(
                entry.short_put_strike, "Put", expiry,
                adjustment_direction=1  # Move closer to ATM (higher for puts)
            )
            if adjusted_put and adjusted_put != entry.short_put_strike:
                entry.short_put_strike = adjusted_put
                entry.long_put_strike = adjusted_put - put_spread_width
                logger.info(f"MKT-007: {put_msg}")

            # MKT-008: Check long wing liquidity and reduce spread width if needed
            adjusted_long_call, call_adjusted = self._adjust_long_wing_for_liquidity(
                entry.long_call_strike, entry.short_call_strike,
                "Call", expiry, is_call=True
            )
            if call_adjusted:
                entry.long_call_strike = adjusted_long_call
                entry.call_wing_illiquid = True

            adjusted_long_put, put_adjusted = self._adjust_long_wing_for_liquidity(
                entry.long_put_strike, entry.short_put_strike,
                "Put", expiry, is_call=False
            )
            if put_adjusted:
                entry.long_put_strike = adjusted_long_put
                entry.put_wing_illiquid = True

        # Fix #44: Check for strike conflicts with existing entries
        self._adjust_for_strike_conflicts(entry)

        # Fix #50/MKT-013: Check for same-strike overlap with existing entries
        self._adjust_for_same_strike_overlap(entry)

        # Fix #66: Re-run Fix #44 after MKT-013
        self._adjust_for_strike_conflicts(entry)

        # MKT-015: Check for long-long strike overlap
        self._adjust_for_long_strike_overlap(entry)

        logger.info(
            f"Strikes calculated for SPX {spx:.2f}: "
            f"Call {entry.short_call_strike}/{entry.long_call_strike}, "
            f"Put {entry.short_put_strike}/{entry.long_put_strike}"
        )

        return True

    # =========================================================================
    # OVERRIDE: Entry time parsing for shifted schedule
    # =========================================================================

    def _parse_entry_times(self):
        """
        Override: MKT-034 VIX-scaled entry time shifting + early close cutoff.

        When vix_time_shift is enabled, uses ALL_ENTRY_SLOTS[:5] as default entry
        times (:14:30/:44:30 offset for execution precision). VIX gate checks at
        :14:00/:44:00 determine E#1 start slot based on VIX level.

        Early close cutoff at 12:30 PM (allows 12:14:30 entry on high VIX days).
        """
        # MKT-034: Read VIX gate config
        vts = self.config.get("vix_time_shift", {})
        self.vix_gate_enabled = vts.get("enabled", False)
        self.vix_medium_threshold = vts.get("medium_vix_threshold", 20.0)
        self.vix_high_threshold = vts.get("high_vix_threshold", 23.0)
        self._vix_gate_resolved = False
        self._vix_gate_start_slot = 0

        if self.vix_gate_enabled:
            # MKT-034: Use pre-defined slots with 30s offset for execution precision
            self.entry_times = list(ALL_ENTRY_SLOTS[:5])
            logger.info(
                f"MKT-034: VIX gate enabled (thresholds: {self.vix_medium_threshold}/{self.vix_high_threshold}), "
                f"default schedule: [{', '.join(t.strftime('%H:%M:%S') for t in self.entry_times)}]"
            )
        else:
            # Legacy: parse from config (same as base)
            entry_time_strs = self.strategy_config.get("entry_times", None)
            if entry_time_strs:
                self.entry_times = [
                    dt_time(int(p[0]), int(p[1]))
                    for p in (t.split(":") for t in entry_time_strs)
                ]
            else:
                # Fallback: 3 base entries (v1.19.0 walk-forward optimized)
                self.entry_times = [
                    dt_time(10, 15), dt_time(10, 45), dt_time(11, 15)
                ]

        # MKT-035: Record base entry count before appending conditional entries
        self._base_entry_count = len(self.entry_times)

        # MKT-035: Append conditional entry times (only fire on down days as call-only)
        if self._conditional_entry_times:
            self.entry_times.extend(self._conditional_entry_times)
            cond_str = ", ".join(t.strftime('%H:%M') for t in self._conditional_entry_times)
            logger.info(f"MKT-035: {len(self._conditional_entry_times)} conditional entries appended: [{cond_str}]")

        # Day-of-week max entries cap (e.g., Fri=2e)
        if self.dow_max_entries:
            today_dow = get_us_market_time().weekday()
            dow_cap = self.dow_max_entries.get(today_dow)
            if dow_cap is not None and self._base_entry_count > dow_cap:
                self.entry_times = self.entry_times[:dow_cap] + self.entry_times[self._base_entry_count:]
                self._base_entry_count = dow_cap
                day_names = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri"}
                logger.info(f"  DoW cap: {day_names.get(today_dow, str(today_dow))} capped to {dow_cap} base entries")

        if is_early_close_day():
            early_cutoff = dt_time(12, 30)  # Allows entries up to 12:15 (12:14:30 with MKT-034 offset)
            first_entry = self.entry_times[0] if self.entry_times else dt_time(10, 15)
            self.entry_times = [t for t in self.entry_times if t < early_cutoff]
            if not self.entry_times:
                self.entry_times = [first_entry]
            # Recalculate base count after cutoff (conditional entries after cutoff are dropped)
            self._base_entry_count = min(self._base_entry_count, len(self.entry_times))
            logger.info(f"HYDRA early close schedule: {[t.strftime('%H:%M:%S') for t in self.entry_times]}")

    # =========================================================================
    # SKIP WEEKDAYS — override idle state to respect DAILY_COMPLETE on restart
    # =========================================================================

    def _handle_idle_state(self) -> str:
        """Override: prevent trading on skip days even after restart."""
        result = super()._handle_idle_state()
        # If base class transitioned to WAITING_FIRST_ENTRY, check skip days
        if self.state == MEICState.WAITING_FIRST_ENTRY and self.skip_weekdays:
            today_dow = get_us_market_time().weekday()
            if today_dow in self.skip_weekdays:
                day_names = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri"}
                logger.info(f"Skip weekday: {day_names.get(today_dow, str(today_dow))} — overriding to DAILY_COMPLETE")
                self.state = MEICState.DAILY_COMPLETE
                return "Skip day — no trading today"
        return result

    # =========================================================================
    # ENTRY GATING (MKT-021 + MKT-031)
    # =========================================================================

    def _should_attempt_entry(self, now: datetime) -> bool:
        """
        Override: MKT-021 ROC gate + MKT-031 smart entry windows.

        MKT-021: After min_entries_before_roc_gate entries placed, if ROC on
        existing positions >= early_close_roc_threshold, skip remaining entries.

        MKT-031: Opens a scouting window before each entry. Scores market
        conditions (post-spike calm + momentum pause). If score >= threshold,
        enter early. Otherwise, enter at scheduled time as usual.
        """
        # Apply VIX regime overrides once per day (after VIX is known)
        self._apply_vix_regime_overrides()

        # MKT-021: Pre-entry ROC gate (only when MKT-018 early close is enabled)
        if self._roc_gate_triggered:
            return False

        if (self.early_close_enabled
            and not self._roc_gate_triggered
            and len(self.daily_state.entries) >= self.min_entries_before_roc_gate
            and len(self.daily_state.active_entries) > 0):

            # Calculate current ROC (same formula as _check_early_close)
            unrealized = self._get_total_saxo_pnl()
            total_pnl = self.daily_state.total_realized_pnl + unrealized
            net_pnl = total_pnl - self.daily_state.total_commission
            active_legs = self._count_active_position_legs()
            close_cost = active_legs * self.early_close_cost_per_position
            capital_deployed = self._calculate_capital_deployed()

            if capital_deployed > 0:
                roc = (net_pnl - close_cost) / capital_deployed
                if roc >= self.early_close_roc_threshold:
                    self._roc_gate_triggered = True
                    remaining = max(0, len(self.entry_times) - self._next_entry_index)
                    logger.warning(
                        f"MKT-021 PRE-ENTRY ROC GATE: ROC {roc*100:.2f}% >= "
                        f"{self.early_close_roc_threshold*100:.1f}% threshold with "
                        f"{len(self.daily_state.entries)} entries placed - "
                        f"skipping {remaining} remaining entries to preserve ROC"
                    )
                    self._log_safety_event(
                        "MKT-021_ROC_GATE",
                        f"ROC {roc*100:.2f}% on {len(self.daily_state.entries)} entries, "
                        f"skipped {remaining} remaining"
                    )
                    self.daily_state.entries_skipped += remaining
                    self._next_entry_index = len(self.entry_times)
                    return False

        # MKT-031: Smart entry windows (+ MKT-034 VIX gate integration)
        if not self.smart_entry_enabled:
            # MKT-034: VIX gate still needs checking even without smart entry
            if self.vix_gate_enabled and not self._vix_gate_resolved:
                scheduled_time = self.entry_times[self._next_entry_index] if self._next_entry_index < len(self.entry_times) else None
                if scheduled_time:
                    vix_result = self._check_vix_gate(now)
                    if vix_result == "blocked":
                        return False
                    # "resolved" or "not_yet" → fall through to base class
            return super()._should_attempt_entry(now)

        if self._next_entry_index >= len(self.entry_times):
            return False

        scheduled_time = self.entry_times[self._next_entry_index]
        scheduled_dt = now.replace(
            hour=scheduled_time.hour, minute=scheduled_time.minute,
            second=scheduled_time.second, microsecond=0
        )
        scout_start = scheduled_dt - timedelta(minutes=self.scout_window_minutes)
        window_end = scheduled_dt + timedelta(minutes=ENTRY_WINDOW_MINUTES)

        # Before scouting window → wait
        if now < scout_start:
            self._deactivate_scouting()
            return False

        # Past retry window → base class handles skip
        if now > window_end:
            self._deactivate_scouting()
            return False

        # At or past scheduled time → enter (standard behavior)
        if now >= scheduled_dt:
            # MKT-034: VIX gate check at scheduled time (E#1 only)
            if self.vix_gate_enabled and not self._vix_gate_resolved:
                vix_result = self._check_vix_gate(now)
                if vix_result == "blocked":
                    self._deactivate_scouting()
                    return False  # Slot popped, next loop iteration uses next slot
                # "resolved" → proceed with entry
            if self._scouting_active:
                logger.info(
                    f"MKT-031: Scout window expired for Entry #{self._next_entry_index + 1} "
                    f"(best score: {self._last_scout_score}). Default entry."
                )
                self._deactivate_scouting()
            return True

        # Within scouting window → score and decide
        if not self._scouting_active:
            self._activate_scouting(now)

        score, details = self._score_entry_conditions(now)
        self._last_scout_score = max(self._last_scout_score, score)
        self._last_scout_details = details

        if score >= self.scout_score_threshold:
            # MKT-034: Early entry must check VIX gate first (Audit Bug #2)
            if self.vix_gate_enabled and not self._vix_gate_resolved:
                vix_result = self._check_vix_gate(now, allow_early=True)
                if vix_result == "resolved":
                    pass  # VIX allows → proceed with early entry below
                else:
                    # "not_yet": VIX too high or unavailable — keep scouting,
                    # don't enter early. Slot NOT popped (scheduled-time check does that).
                    return False

            logger.info(
                f"MKT-031: EARLY ENTRY Entry #{self._next_entry_index + 1} "
                f"Score={score}/{self.scout_score_threshold} "
                f"[spike={details['post_spike']}, momentum={details['momentum']}] "
                f"({(scheduled_dt - now).total_seconds():.0f}s early)"
            )
            self._deactivate_scouting()
            return True

        return False  # Still scouting, not triggered

    def _is_entry_time(self) -> bool:
        """
        Override: extend entry window for (1) MKT-031 smart-entry scouting and
        (2) directional-pivot defer-and-watch (introduced 2026-05-01, currently disabled across all variants).

        Without (1): if early entry triggers at 11:07 for 11:15 slot, the retry
        loop calls base _is_entry_time() which checks 11:15 <= 11:07 → False →
        retries abort immediately.

        Without (2): a deferred entry can't be re-evaluated past the standard
        ENTRY_WINDOW_MINUTES (5 min). The pivot gate sets a defer record with
        deadline = scheduled_time + pre_entry_defer_minutes (default 15), so
        we extend the window when an active defer record exists.
        """
        # Pivot defer extension: any time the current entry index has an
        # active defer record, the entry window stays open until the defer
        # deadline. Independent of MKT-031 — this works even when smart_entry
        # is disabled.
        if (self.directional_pivot_enabled
                and self._next_entry_index < len(self.entry_times)
                and self._next_entry_index in self.daily_state.deferred_entries):
            now = get_us_market_time()
            try:
                deadline_dt = datetime.fromisoformat(
                    self.daily_state.deferred_entries[self._next_entry_index]["deadline"]
                )
                if deadline_dt.tzinfo is None and now.tzinfo is not None:
                    deadline_dt = deadline_dt.replace(tzinfo=now.tzinfo)
                if now < deadline_dt:
                    return True
            except (KeyError, ValueError, TypeError):
                pass  # malformed defer record — fall through to standard checks

        if not self.smart_entry_enabled:
            return super()._is_entry_time()
        if self._next_entry_index >= len(self.entry_times):
            return False
        now = get_us_market_time()
        scheduled_time = self.entry_times[self._next_entry_index]
        scheduled_dt = now.replace(
            hour=scheduled_time.hour, minute=scheduled_time.minute,
            second=scheduled_time.second, microsecond=0
        )
        scout_start = scheduled_dt - timedelta(minutes=self.scout_window_minutes)
        window_end = scheduled_dt + timedelta(minutes=ENTRY_WINDOW_MINUTES)
        return scout_start <= now <= window_end

    def _entry_window_remaining_sec(self) -> Optional[float]:
        """Seconds left in the CURRENT entry's PLACEMENT window
        (scheduled_time + ENTRY_WINDOW_MINUTES), or None when there is no
        current entry index. Used to cap the MKT-043 calm wait so it leaves
        headroom to actually place the order (forensic: the calm wait could
        otherwise consume the whole window → entry never placed). Negative when
        the window has already closed.
        """
        if self._next_entry_index >= len(self.entry_times):
            return None
        now = get_us_market_time()
        scheduled_time = self.entry_times[self._next_entry_index]
        scheduled_dt = now.replace(
            hour=scheduled_time.hour, minute=scheduled_time.minute,
            second=scheduled_time.second, microsecond=0,
        )
        window_end = scheduled_dt + timedelta(minutes=ENTRY_WINDOW_MINUTES)
        return (window_end - now).total_seconds()

    def _is_daily_loss_limit_reached(self) -> bool:
        """Disabled for HYDRA — the bot always attempts all entries.

        MEASURED before leaving it that way (2026-09-27, B's 32-day live era,
        `scripts/halt_criteria_counterfactual.py`):

            halt at -$400/contract OR >=3 stops -> 1 entry blocked, on 1 day
            halt at -$600/contract OR >=3 stops -> 0 entries blocked, ever

        The one blocked entry was 2026-09-24 e#7, which collected $280 and
        never stopped — so automating this would have COST $280, not saved
        anything.

        THE STRUCTURAL REASON, which matters more than the number: the only
        lever a daily-loss halt has is refusing to open NEW entries, and B's
        grid runs 09:45-12:45, so entries are finished before the afternoon in
        which losses accumulate. On 2026-09-21 — the day that breached both H1
        and H3 — the threshold was crossed at 13:19, after the last entry at
        12:47. A same-day entry-blocking halt is close to inert for this
        strategy by construction of the schedule, not by choice of threshold.

        So do NOT un-stub this as a reaction to a bad session. Re-run the
        counterfactual first; if a later sample makes the blocked-entry count
        materially positive, the conclusion changes. The halt criteria that CAN
        bite are the next-day ones (H2/H4 shape) — see
        docs/migration/LIVE_HALT_CRITERIA.md.
        """
        return False

    # =========================================================================
    # MKT-034: VIX-SCALED ENTRY TIME SHIFTING
    # =========================================================================

    def _check_vix_gate(self, now, allow_early: bool = False) -> str:
        """
        MKT-034: Check VIX level and decide whether to allow E#1 at current slot.

        Args:
            allow_early: If True (MKT-031 scouting), skip the check_time guard
                and return "not_yet" instead of "blocked" when VIX is too high
                (don't pop the slot — let the scheduled-time check do that).

        Returns:
            "blocked"  - VIX too high, slot removed from entry_times
            "resolved" - VIX allows entry, schedule locked
            "not_yet"  - Too early for VIX check / VIX too high during scouting
        """
        if not self.entry_times:
            return "resolved"

        # Trim any entry_times slots whose windows have already ended
        # (handles desync when _skip_missed_entries advances _next_entry_index
        # but doesn't pop from entry_times — e.g., bot restart after slot 0 window)
        while len(self.entry_times) > 1:
            slot = self.entry_times[0]
            slot_dt = now.replace(
                hour=slot.hour, minute=slot.minute,
                second=slot.second, microsecond=0
            )
            window_end = slot_dt + timedelta(minutes=ENTRY_WINDOW_MINUTES)
            if now > window_end:
                self.entry_times.pop(0)
                logger.info(f"MKT-034: Trimming passed slot {slot.strftime('%H:%M:%S')}")
            else:
                break

        current_slot_time = self.entry_times[0]
        # Check time is VIX_GATE_CHECK_SECONDS_BEFORE (30s) before entry
        # :14:30 → check at :14:00, :44:30 → check at :44:00
        check_time = now.replace(
            hour=current_slot_time.hour,
            minute=current_slot_time.minute,
            second=current_slot_time.second,
            microsecond=0
        ) - timedelta(seconds=VIX_GATE_CHECK_SECONDS_BEFORE)

        if now < check_time and not allow_early:
            return "not_yet"

        # Find which slot index this is in ALL_ENTRY_SLOTS
        try:
            slot_index = ALL_ENTRY_SLOTS.index(current_slot_time)
        except ValueError:
            # Custom time not in standard slots — resolve immediately
            self._resolve_vix_gate(0)
            return "resolved"

        # Floor: slot 2+ always enters
        if slot_index >= VIX_GATE_FLOOR_SLOT:
            self._resolve_vix_gate(slot_index)
            return "resolved"

        # Use current VIX from heartbeat (already populated by _update_market_data)
        vix = self.current_vix
        if not vix:  # None or 0.0 (initial state before first fetch)
            logger.warning("MKT-034: VIX unavailable, using default schedule")
            self._resolve_vix_gate(slot_index)
            return "resolved"

        # Determine threshold for this slot
        if slot_index == 0:
            threshold = self.vix_medium_threshold  # 20.0
        elif slot_index == 1:
            threshold = self.vix_high_threshold    # 23.0
        else:
            threshold = self.vix_high_threshold    # Safety fallback

        if vix >= threshold:
            if allow_early:
                # During scouting: VIX too high for early entry, but don't pop
                # the slot — let the scheduled-time check make that decision
                return "not_yet"
            next_slot = ALL_ENTRY_SLOTS[slot_index + 1]
            logger.info(
                f"MKT-034: VIX={vix:.1f} >= {threshold:.1f}, "
                f"skipping {current_slot_time.strftime('%H:%M:%S')}. "
                f"Next check at {next_slot.strftime('%H:%M:%S')}"
            )
            # Remove blocked slot so standard time check won't trigger it
            self.entry_times.pop(0)
            return "blocked"
        else:
            logger.info(
                f"MKT-034: VIX={vix:.1f} < {threshold:.1f}, "
                f"allowing entry at {current_slot_time.strftime('%H:%M:%S')}"
            )
            self._resolve_vix_gate(slot_index)
            return "resolved"

    def _resolve_vix_gate(self, start_slot_index: int):
        """MKT-034: Lock entry schedule to 5 consecutive slots from start_slot_index."""
        self.entry_times = list(ALL_ENTRY_SLOTS[start_slot_index : start_slot_index + 5])
        # Re-apply early close filter if applicable (don't override _parse_entry_times cutoff)
        if is_early_close_day():
            early_cutoff = dt_time(12, 30)
            self.entry_times = [t for t in self.entry_times if t < early_cutoff]
            if not self.entry_times:
                self.entry_times = [ALL_ENTRY_SLOTS[start_slot_index]]
        self._next_entry_index = 0
        self._vix_gate_resolved = True
        self._vix_gate_start_slot = start_slot_index
        schedule_str = ", ".join(t.strftime('%H:%M:%S') for t in self.entry_times)
        logger.info(f"MKT-034: VIX gate resolved -> schedule: [{schedule_str}]")

    # =========================================================================
    # MKT-031: SMART ENTRY WINDOWS — Scouting Lifecycle
    # =========================================================================

    def _activate_scouting(self, now):
        """MKT-031: Begin scouting for next entry."""
        self._scouting_active = True
        self._scouting_window_start = now
        self._scouting_entry_index = self._next_entry_index
        self._last_scout_score = 0
        self._last_scout_details = {}
        self._refresh_chart_data_for_scouting()
        logger.info(
            f"MKT-031: Scouting OPEN for Entry #{self._next_entry_index + 1} "
            f"(threshold: {self.scout_score_threshold})"
        )

    def _deactivate_scouting(self):
        """MKT-031: End scouting."""
        if self._scouting_active:
            self._scouting_active = False
            self._cached_chart_bars = None

    @staticmethod
    def _normalize_chart_bar(raw_bar: Dict[str, Any]) -> Dict[str, Any]:
        """Translate an IBKR-raw chart bar into HYDRA's normalized shape.

        Returns a dict with keys:
          open, high, low, close: float (0.0 if missing/bad)
          volume: int (0 if missing/bad)
          timestamp_ms: int (epoch ms, 0 if missing or unparseable)

        Args:
            raw_bar: a bar dict from IBClient.get_chart_data — a flat
                list of entries with lowercase compact keys (o/h/l/c/v/t).

        Defensive: missing/null/empty/malformed values gracefully degrade
        to 0 rather than raising. Caller filters out zero-priced bars
        downstream (see ATR + EMA loops).

        Static so it's unit-testable without HydraStrategy construction.

        Item 3: the pure logic lives in shared.market_data_adapter; this is a
        thin delegating wrapper so existing call sites stay unchanged.
        """
        return market_data_adapter.normalize_chart_bar(raw_bar)

    def _read_recent_bars(
        self,
        *,
        horizon_min: int,
        count: int,
    ) -> Optional[List[Dict[str, Any]]]:
        """Fetch the most recent `count` OHLC bars at `horizon_min` granularity.

        Returns a list of normalized bars (see _normalize_chart_bar for
        shape) ordered oldest-first. Returns None on fetch failure or
        empty broker response — caller falls back to NEUTRAL trend / 0
        ATR score.

        Translates IBKR's flat list + compact key format to the
        normalized shape. The IBKR `period` parameter is a lookback
        window; we request a buffer beyond `count` minutes then slice
        the last N bars.

        Errors are logged and converted to None — chart fetch is best-
        effort, not a trading-blocking dependency.
        """
        try:
            # 1-min bars over a window large enough to cover `count`
            # entries. IBKR's `period` accepts "Nmin" / "Nh" / etc. —
            # we use a generous window then slice.
            bar_arg = (
                f"{horizon_min}min" if horizon_min < 60
                else f"{max(horizon_min // 60, 1)}h"
            )
            # Request count + buffer for resilience (closed-market
            # gaps, partial bars). 60-min floor handles short
            # lookbacks.
            period_minutes = max(count * horizon_min + 10, 60)
            # IBKR's CP API caps the "min" period unit at 30; a
            # larger lookback MUST be expressed in hours (1-8h) or
            # it is rejected and the IB-path chart fetch silently
            # fails (→ NEUTRAL trend / 0 ATR for the whole session).
            if period_minutes <= 30:
                period_arg = f"{period_minutes}min"
            else:
                period_hours_unclamped = (period_minutes + 59) // 60
                period_hours = min(period_hours_unclamped, 8)
                # P7-audit L2: log when the IBKR 8-hour ceiling clamps
                # the requested window — silent clamping would mask a
                # caller asking for more history than IBKR's CP API can
                # serve (which on a Monday morning could mean missing
                # Friday's session entirely).
                if period_hours_unclamped > 8:
                    logger.warning(
                        "_read_recent_bars: requested lookback "
                        "%d minutes (~%dh) exceeds IBKR's 8h ceiling — "
                        "clamping to 8h. Caller may receive fewer bars "
                        "than requested.",
                        period_minutes, period_hours_unclamped,
                    )
                period_arg = f"{period_hours}h"
            raw_bars = self.broker.get_chart_data(
                symbol=self.underlying_symbol, bar=bar_arg, period=period_arg,
                outside_rth=False,
            )
            if not raw_bars:
                return None
            tail = raw_bars[-count:] if len(raw_bars) > count else raw_bars
            return [
                self._normalize_chart_bar(b)
                for b in tail
                if isinstance(b, dict)
            ]
        except Exception as e:
            logger.warning(
                f"_read_recent_bars: chart fetch failed "
                f"({type(e).__name__}: {e})"
            )
            return None

    def _read_option_quote(self, instrument_id) -> Optional[Dict[str, Any]]:
        """Fetch a single option's quote from the active broker, returning
        normalized fields.

        Returns dict or None on fetch failure / no data:
            {
              "bid": Optional[float],   # best bid; None if not quoted
              "ask": Optional[float],   # best ask; None if not quoted
              "last": Optional[float],  # last traded; None if no trades
              "mid": Optional[float],   # (bid+ask)/2; None if either side missing
              "mark": Optional[float],  # broker's mark price
            }

        ``IBClient.get_quote`` returns a flat dict already in normalized
        shape — we just slice the price fields we use.

        Why None instead of 0.0 for missing fields: a 0 bid is
        semantically different from "no bid available". Callers must
        null-check before computing spreads or comparing thresholds.
        """
        def _f(v):
            if v is None or v == "":
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        try:
            raw = self.broker.get_quote(int(instrument_id))
            if not raw:
                return None
            # IBKR-audit #11: surface the broker freshness flag (6509) on the
            # legs we actually trade. First char R=RealTime / D=Delayed /
            # Z=Frozen / Y=Frozen-Delayed / N=Not-Subscribed. Callers gate on it
            # via _option_quote_is_realtime(); a non-'R' option quote during RTH
            # means a delayed/frozen/unentitled OPRA feed — do not price a trade
            # off it. Warns on every non-'R' read (no rate-limit) so a feed-
            # entitlement problem stays visible; expected to be silent in
            # steady state, so the volume itself signals a problem.
            avail = raw.get("availability")
            self.note_option_feed_availability(avail)   # DATA-002b
            if avail and str(avail)[:1].upper() != "R":
                logger.warning(
                    "DATA_QUALITY: option %s quote NOT real-time (6509=%r) — "
                    "delayed/frozen/unentitled OPRA feed?", instrument_id, avail
                )
            return {
                "bid": _f(raw.get("bid")),
                "ask": _f(raw.get("ask")),
                "last": _f(raw.get("last")),
                "mid": _f(raw.get("mid")),
                "mark": _f(raw.get("mark")),
                "availability": avail,
            }
        except Exception as e:
            logger.warning(
                f"_read_option_quote({instrument_id}) failed "
                f"({type(e).__name__}: {e})"
            )
            return None

    def _option_quote_is_realtime(self, quote: Optional[Dict[str, Any]]) -> bool:
        """True if an option quote is real-time enough to price a trade off.

        IBKR-audit #11: gates on field 6509 (``availability``). The first char
        ``R`` (RealTime) passes; ``D``/``Z``/``Y``/``N``
        (Delayed/Frozen/Frozen-Delayed/Not-Subscribed) are blocked so a
        delayed/frozen/unentitled OPRA feed never drives strike selection or a
        salvage decision.

        Semantics chosen to FAIL CLOSED without destabilizing the common case:
        - ``None``/falsy quote (no quote at all) → ``False`` (unusable).
        - quote present but ``availability`` missing/None → ``True``. IBKR's
          batch endpoint does not always populate 6509; mirroring
          ``MarketData.update_spx``, we reject only an EXPLICIT non-'R' flag so
          a normal RTH session (where 6509 is 'R' or absent) is unaffected.
        - ``availability`` present → ``True`` iff its first char is 'R'.
        """
        if not quote:
            return False
        avail = quote.get("availability")
        if avail is None:
            return True
        return str(avail)[:1].upper() == "R"

    def _read_option_quotes_batch(
        self,
        instrument_ids: List,
    ) -> Dict[Any, Dict[str, Any]]:
        """Fetch many option quotes from the active broker in one batch.

        Returns ``{instrument_id: {"bid","ask","last","mid","mark",
        "availability"}}`` — the same per-quote shape as
        :meth:`_read_option_quote`, keyed by instrument id. Instruments the
        broker returns nothing for are simply absent from the result. Returns
        ``{}`` on a batch-level failure (the MKT-020/022 call sites already
        handle empty maps).

        ``IBClient.get_quotes_batch`` returns a list of flat normalized
        dicts. The CP API caps a batch at 100 conids, so this chunks at
        100/call and re-keys by conid.

        Why None (not 0.0) for missing fields: a 0 bid means something
        different from "not quoted". Callers null-check before computing
        spreads — see :meth:`_read_option_quote`.

        Args:
            instrument_ids: IBKR conids, typically from
                :meth:`_read_option_chain`.

        Returns:
            ``{instrument_id: {bid, ask, last, mid, mark}}``.
        """
        def _f(v):
            if v is None or v == "":
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        if not instrument_ids:
            return {}

        out: Dict[Any, Dict[str, Any]] = {}
        try:
            # Chunk at 100 conids (CP API batch cap).
            conids = [int(i) for i in instrument_ids]
            for start in range(0, len(conids), 100):
                chunk = conids[start:start + 100]
                rows = self.broker.get_quotes_batch(chunk) or []
                rows_with_conid = 0
                for row in rows:
                    cid = row.get("conid")
                    if cid is None:
                        continue
                    rows_with_conid += 1
                    out[int(cid)] = {
                        "bid": _f(row.get("bid")),
                        "ask": _f(row.get("ask")),
                        "last": _f(row.get("last")),
                        "mid": _f(row.get("mid")),
                        "mark": _f(row.get("mark")),
                        # IBKR-audit #11: surface the freshness flag (6509) on
                        # batch legs too, so candidate-strike pricing can gate on
                        # it via _option_quote_is_realtime (parity with the
                        # single-quote _read_option_quote path).
                        "availability": row.get("availability"),
                    }
                    # DATA-002b: the entry path prices off THIS reader, so the
                    # OPRA observation has to be taken here too — the
                    # single-quote reader is not on the entry critical path.
                    self.note_option_feed_availability(row.get("availability"))
                # P7-audit L3: surface row drops. Two distinct shapes:
                # (a) rows we got but couldn't key (no `conid` field) —
                # signals an ibind response-shape change. (b) chunk size
                # vs returned rows — signals IBKR didn't quote some
                # requested conids (illiquid, halted, stale conid). Both
                # are diagnostically useful; debug-level so steady-state
                # quiet, but operators can flip to DEBUG when investigating.
                rows_dropped = len(rows) - rows_with_conid
                if rows_dropped:
                    logger.warning(
                        "_read_option_quotes_batch: %d/%d rows had no "
                        "conid field (ibind response-shape change?). "
                        "Investigate first row sample: %r",
                        rows_dropped, len(rows), rows[0] if rows else None,
                    )
                if rows_with_conid < len(chunk):
                    logger.debug(
                        "_read_option_quotes_batch: requested %d conids, "
                        "broker returned %d quoted rows — %d missing "
                        "(illiquid / halted / invalid conid).",
                        len(chunk), rows_with_conid,
                        len(chunk) - rows_with_conid,
                    )
            return out
        except Exception as e:
            logger.warning(
                f"_read_option_quotes_batch failed "
                f"({type(e).__name__}: {e})"
            )
            return {}

    def _fetch_entry_greeks(self, entry) -> dict:
        """Greeks for an entry's two short legs, retrying the EMPTY sides.

        Extracted from the analytics daemon thread on 2026-10-06 so the retry
        is reachable by a test — it had been a closure inside a thread, which is
        how a one-shot fetch silently lost ~1 entry in 4 on variants G and F for
        weeks without anyone being able to exercise it.

        The cause is a warmup race: the fetch fires the instant the entry
        completes, straight into the snapshot-warmup window where a fresh conid
        answers with a row carrying no greek fields at all. Analytics-only and
        off the trading path, so waiting is free. Only sides that came back
        empty are retried, so the cost to the (96%-saturated) rate gate is
        bounded at a few calls per entry, and zero when the first attempt works.

        Never raises.
        """
        out: dict = {}
        pending = {s: u for s, u in
                   (("call", getattr(entry, "short_call_uic", None)),
                    ("put", getattr(entry, "short_put_uic", None))) if u}
        for attempt in range(1, GREEKS_FETCH_ATTEMPTS + 1):
            for side in list(pending):
                try:
                    g = self._read_option_greeks(pending[side])
                except Exception:  # noqa: BLE001 - analytics must not escalate
                    g = None
                if g:
                    out[side] = g
                    pending.pop(side)
            if not pending or attempt == GREEKS_FETCH_ATTEMPTS:
                break
            time.sleep(GREEKS_RETRY_DELAY_S * attempt)
        if pending:
            logger.warning(
                "Greeks still empty after %d attempt(s) for entry #%s side(s) %s "
                "— those delta/theta/vega columns stay NULL",
                GREEKS_FETCH_ATTEMPTS, getattr(entry, "entry_number", "?"),
                sorted(pending))
        return out

    def _read_option_greeks(self, instrument_id) -> Optional[Dict[str, Any]]:
        """Fetch an option's greeks from the active broker, normalized.

        Returns ``{"delta","gamma","theta","vega","iv","open_interest"}``
        or None on fetch failure / no data. Greeks are written to the
        analytics DB only (``trade_entries`` greek columns) — never used
        for trading decisions, so a None here is harmless.

        ``IBClient.get_option_greeks`` already returns lowercase greek
        fields — sliced directly.

        Args:
            instrument_id: IBKR conid.

        Returns:
            ``{delta, gamma, theta, vega, iv, open_interest}`` or None.
        """
        def _f(v):
            if v is None or v == "":
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        try:
            raw = self.broker.get_option_greeks(int(instrument_id))
            if not raw:
                logger.warning(
                    "_read_option_greeks(%s): broker returned nothing", instrument_id)
                return None
            vals = {
                "delta": _f(raw.get("delta")),
                "gamma": _f(raw.get("gamma")),
                "theta": _f(raw.get("theta")),
                "vega": _f(raw.get("vega")),
                "iv": _f(raw.get("iv")),
                "open_interest": _f(raw.get("open_interest")),
            }
            # 2026-10-06: an EMPTY greeks row is truthy. IBKR answers a
            # not-yet-warm conid with a row carrying no greek fields at all
            # (observed: {'55','conidEx','_updated','conid','6119','31'}), so
            # every value parsed to None, the dict was still truthy, the caller
            # treated it as success and wrote delta=NULL — with no log line
            # anywhere. That is why variant G's delta_call was NULL on both of
            # 2026-10-05's entries and on ~1 in 4 entries for weeks, while B
            # (which quotes the same conids repeatedly across 7 slots, so they
            # are warm) never missed once in 29.
            #
            # Returning None here makes the caller's `if g:` mean what it reads
            # as, and lets it RETRY — the whole point, since the cause is a
            # warmup race and the data is analytics-only.
            if vals["delta"] is None and vals["theta"] is None and vals["vega"] is None:
                logger.warning(
                    "_read_option_greeks(%s): row carried no greeks (keys=%s) — "
                    "conid likely not warm yet", instrument_id,
                    sorted(raw.keys())[:8] if hasattr(raw, "keys") else "?")
                return None
            return vals
        except Exception as e:
            logger.warning(
                f"_read_option_greeks({instrument_id}) failed "
                f"({type(e).__name__}: {e})"
            )
            return None

    @staticmethod
    def _quote_mid(quote: Optional[Dict[str, Any]]) -> float:
        """Mid price from a normalized quote dict.

        Consumes the :meth:`_read_option_quote` / :meth:`_read_option_quotes_batch`
        shape. Prefers the broker's ``mid``; falls back to
        ``(bid + ask) / 2``, then to ``last`` / ``mark``. Returns
        ``0.0`` when nothing is quotable.
        """
        if not quote:
            return 0.0
        mid = quote.get("mid")
        if mid is not None:
            return mid
        bid, ask = quote.get("bid"), quote.get("ask")
        if bid is not None and ask is not None and bid <= ask:
            # L-M7: only average a SANE (uncrossed) book. During fast moves a
            # quote can be crossed (bid > ask); (bid+ask)/2 on a crossed market
            # is nonsense and can drive a false stop or mask a real one. Mirror
            # the L9 guard in _parse_quote_row — fall through to last/mark.
            return (bid + ask) / 2
        return quote.get("last") or quote.get("mark") or 0.0

    # ---------------------------------------------------------------
    # B2 (2026-09-24): position-read micro-cache.
    #
    # `portfolio/<acct>/positions/0` was 32% of the broker's shared IBKR
    # request budget — 904 calls in a 600s window — and that gate runs 85%
    # saturated, which is what stop DETECTION queues behind. The callers are
    # get_detailed_position_status() (the status log), _get_total_saxo_pnl()
    # (the P&L banner) and get_dashboard_metrics(): display, on a per-tick
    # cadence, all re-fetching the same rows.
    #
    # A very short TTL is safe here for a reason IBKR states itself, recorded
    # in ib_client.get_balance: the underlying risk engine only updates about
    # every 3s, "so polling faster than that is pointless". The cache is
    # therefore bounded by the broker's own refresh rate, not by our appetite.
    #
    # TWO SAFETY PROPERTIES, both load-bearing:
    #   1. `strict=True` NEVER reads the cache. Those callers (settlement,
    #      overnight checks, the EMERGENCY-001 "already closed?" probe) make
    #      irreversible decisions, and a stale "flat" would abandon an open
    #      position. They still REFRESH it — a strict read is the freshest
    #      data available.
    #   2. Any order action invalidates. A read taken right after a fill must
    #      never be served from before it (see _place_leg_order/_cancel_order).
    # Set strategy.positions_cache_ttl_s = 0 to disable entirely.
    # ---------------------------------------------------------------
    def _positions_cache_ttl(self) -> float:
        cfg = getattr(self, "strategy_config", None) or {}
        try:
            return float(cfg.get("positions_cache_ttl_s", 3.0))
        except (TypeError, ValueError, AttributeError):
            return 3.0

    def _invalidate_positions_cache(self) -> None:
        """Drop the cached rows. Cheap, idempotent, never raises."""
        self._positions_cache = None

    def _positions_cache_get(self) -> Optional[List[Dict[str, Any]]]:
        ttl = self._positions_cache_ttl()
        if ttl <= 0:
            return None
        entry = getattr(self, "_positions_cache", None)
        if not entry:
            return None
        stamped_at, rows = entry
        if (time.monotonic() - stamped_at) > ttl:
            return None
        # Hand back copies: a caller mutating a row must not poison the cache.
        return [dict(r) for r in rows]

    def _positions_cache_put(self, rows: List[Dict[str, Any]]) -> None:
        if self._positions_cache_ttl() <= 0:
            return
        self._positions_cache = (time.monotonic(), [dict(r) for r in rows])

    def _read_open_positions(self, *, strict: bool = False) -> List[Dict[str, Any]]:
        """All open option positions from the active broker, normalized.

        Returns a list of dicts with stable broker-agnostic keys:
            instrument_id  : int            # IBKR conid / Saxo UIC
            quantity       : int            # signed — negative = short
            side           : str            # "LONG" | "SHORT" | "FLAT"
            strike         : Optional[float]
            right          : Optional[str]  # "C" | "P"
            expiry         : Optional[date] | Optional[str]
            unrealized_pnl : Optional[float]
            position_id    : Optional[str]  # always None on IBKR
            raw            : dict           # untouched broker row

        Returns ``[]`` on a fetch failure — every F4 call site treats an
        empty list as "the broker shows no positions".

        ``IBClient.get_positions()`` returns raw IBKR rows; each is run
        through ``_normalize_position_dict`` and the option rows kept.
        IBKR has no per-leg position id, so ``position_id`` is None — F4
        reconciliation keys on ``(instrument_id, right, quantity)``
        instead (see ``docs/migration/F4_POSITION_FLOW_DESIGN.md``).

        Args:
            strict: when False (default) a fetch failure is swallowed and
                ``[]`` returned — fine for callers that treat empty
                defensively. When True a fetch failure re-raises, so
                settlement / overnight checks can tell a real empty
                account apart from a broker outage and halt
                conservatively instead of mistaking failure for "all
                settled".

        Returns:
            list of normalized open-option-position dicts.
        """
        # B2: serve non-strict reads from the micro-cache (see the block above).
        if not strict:
            cached = self._positions_cache_get()
            if cached is not None:
                return cached

        out: List[Dict[str, Any]] = []
        try:
            raw_list = self.broker.get_positions() or []
            for raw in raw_list:
                try:
                    norm = _normalize_position_dict(raw)
                except ValueError as e:
                    # WAS logger.debug until 2026-10-01. A skipped position is
                    # not routine: this list feeds reconciliation and
                    # naked-short detection, so a leg we cannot parse is a leg
                    # the bot believes it does not hold. Being unable to see a
                    # position is the premise of RB-6, not a parsing nicety.
                    logger.warning(
                        "_read_open_positions: SKIPPING an unparseable IB "
                        "position — it is invisible to reconciliation and "
                        "naked-short detection (%s). Raw: %.200s",
                        e, raw,
                    )
                    continue
                if norm.get("asset_type") != "OPT":
                    continue  # HYDRA only reconciles option legs
                # 2026-06-03 fix: IBKR PAPER leaves an expired 0DTE in the
                # position list as a quantity-0 "zombie" row (settled, but not
                # purged for up to ~a day). A zero-qty row is NOT an open
                # position — including it false-triggered the STATE-004
                # overnight-0DTE halt at the new-day reset (which froze the bot
                # all day and would recur, since 0DTE expires daily). A genuine
                # open leg always carries a non-zero SIGNED quantity, so real
                # overnight positions still trip the halt as intended.
                _q = norm.get("quantity")
                if _q is None or _q == 0:
                    logger.debug(
                        "_read_open_positions: skipping settled/zombie row "
                        "conid=%s qty=%s (expired 0DTE not yet purged by IBKR)",
                        norm.get("instrument_id"), _q,
                    )
                    continue
                out.append({
                    "instrument_id": norm["instrument_id"],
                    "quantity": norm["quantity"],
                    "side": norm["side"],
                    "strike": norm.get("strike"),
                    "right": norm.get("right"),
                    "expiry": norm.get("expiry"),
                    "unrealized_pnl": norm.get("unrealized_pnl"),
                    # IBKR has no per-leg position id — see docstring.
                    "position_id": None,
                    "raw": norm.get("raw", raw),
                })
            # Populate from strict reads too — a strict read is by definition
            # the freshest data we have, so the next display tick can use it.
            self._positions_cache_put(out)
            return out
        except Exception as e:
            logger.warning(
                f"_read_open_positions failed ({type(e).__name__}: {e})"
            )
            if strict:
                # strict callers (settlement / overnight checks) must be
                # able to tell a fetch failure apart from a genuine empty
                # account — re-raise so they can halt conservatively
                # rather than mistake a failure for "all settled".
                raise
            return []

    def _position_is_open(
        self,
        instrument_id,
        *,
        right: Optional[str] = None,
        positions: Optional[List[Dict[str, Any]]] = None,
        min_abs_qty: int = 1,
    ) -> bool:
        """True if the broker shows an open option position at
        ``instrument_id`` with absolute quantity >= ``min_abs_qty``.

        The F4 reconciliation primitive. Saxo gave every leg a stable
        per-leg ``PositionId`` and reconciliation was set membership;
        IBKR positions are conid-keyed with a signed *net* quantity
        (same-strike legs merge into one row). This predicate answers
        the quantity question — the form both brokers can answer — and
        replaces the Saxo ``PositionId in actual_ids`` checks. See
        ``docs/migration/F4_POSITION_FLOW_DESIGN.md`` §4.

        Args:
            instrument_id: IBKR conid / Saxo UIC of the leg. None → False.
            right: optional ``"C"``/``"P"`` filter — when given, a
                position only counts if its right matches. Defensive; a
                conid already implies a right on IBKR.
            positions: a pre-fetched :meth:`_read_open_positions` list,
                to avoid a re-fetch when checking many legs. None fetches
                fresh.
            min_abs_qty: minimum ``|quantity|`` to count as open
                (default 1).

        Returns:
            True if a matching open position is found.
        """
        if instrument_id is None:
            return False
        if positions is None:
            positions = self._read_open_positions()
        target = str(instrument_id)
        for p in positions:
            if str(p.get("instrument_id")) != target:
                continue
            if right is not None and p.get("right") != right:
                continue
            if abs(p.get("quantity") or 0) >= min_abs_qty:
                return True
        return False

    def _read_fx_rate(
        self, base_currency: str, account_currency: str
    ) -> Optional[float]:
        """FX rate (``base_currency`` → ``account_currency``) from the
        active broker (F5.3). Returns None on failure — callers treat a
        missing rate as "skip the currency conversion".

        ``IBClient.get_fx_rate`` takes ``(source, target)`` and returns
        a float, so this is a thin wrapper + failure guard.
        """
        try:
            return self.broker.get_fx_rate(base_currency, account_currency)
        except Exception as e:
            logger.warning(
                f"_read_fx_rate({base_currency}->{account_currency}) failed "
                f"({type(e).__name__}: {e})"
            )
            return None

    def _read_closed_position_price(
        self, instrument_id, *, buy_or_sell: str,
        not_before: Any = None, expect_quantity: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """Closing execution price of a recently-closed leg, from the
        active broker (F5.3).

        Returns the broker's dict — ``IBClient.get_closed_position_price``
        returns a mapping with a ``"closing_price"`` key — or None when
        there is no match / on a fetch failure.

        ``IBClient.get_closed_position_price`` takes a conid and scans
        `/iserver/account/trades`.

        ``not_before`` / ``expect_quantity`` (2026-09-10) are the
        opening-vs-closing disambiguation hints. PASS THEM: matching on
        (conid, side) alone is systematically wrong on a Brandon variant,
        where the butterfly hedge's long leg sits at the threatened short's
        own strike by construction, so its OPENING buy is indistinguishable
        from the short's CLOSING buy. Without the hints the client refuses to
        report a price whenever more than one execution matches — safe, but it
        means P&L goes unbooked, so give it what you know.
        """
        if instrument_id is None:
            return None
        try:
            return self.broker.get_closed_position_price(
                int(instrument_id), buy_or_sell=buy_or_sell,
                not_before=not_before, expect_quantity=expect_quantity,
            )
        except Exception as e:
            logger.warning(
                f"_read_closed_position_price({instrument_id}) failed "
                f"({type(e).__name__}: {e})"
            )
            return None

    def _read_index_price(self, symbol: str):
        """Spot price + broker freshness flag of an index (``"SPX"`` / ``"VIX"``)
        from the active broker (F7.1). Returns ``(price, availability)`` —
        ``availability`` is IBKR's 6509 flag (first char R=RealTime / D=Delayed /
        Z=Frozen / Y=Frozen-Delayed / N=Not-Subscribed, possibly with secondary
        chars) — or ``(None, None)`` on failure.

        IBKR-audit #10: this used to return a bare float, so the ``availability``
        plumbed into ``update_spx``/``update_vix`` (via ``_split_index_read``)
        was always None and the freshness gate never fired. Now both SPX and VIX
        resolve the index conid + ``get_quote`` and take mid → last → mark (the
        same fallback ladder as ``get_vix_price`` — VIX's cash index delivers
        only ``mark``), returning the broker's availability alongside.

        Used by GAP-C ``_update_market_data`` and GAP-E ``_check_market_halt``.
        """
        try:
            # Per-symbol sec_type: the UNDERLYING may be an ETF (E/H trade SPY),
            # while the volatility symbol is a cash index on every variant. A
            # single hardcoded "IND" asked IBKR for a "SPY index" — it resolved
            # the ETF only by falling through to the first search candidate,
            # which is why E carries an OHLC-backfill workaround for a spot read
            # its own docstring says "never resolves". Default is IND, so SPX
            # variants (A/B/C/G and D) are byte-identical.
            sec_type = ("IND" if symbol != getattr(self, "underlying_symbol", None)
                        else getattr(self, "underlying_sec_type", "IND"))
            conid = self.broker.qualify_contract(symbol, sec_type=sec_type, exchange=self.exchange)
            q = self.broker.get_quote(conid)
            if not q:
                return (None, None)
            avail = q.get("availability")
            # P7-audit M10: explicit `is not None` ladder, not an `or`-chain —
            # a legitimate 0.0 quote (rare for an index but possible during a
            # halt) is a price, not a fallback trigger.
            for key in ("mid", "last", "mark"):
                v = q.get(key)
                if v is not None:
                    return (v, avail)
            return (None, avail)
        except Exception as e:
            logger.warning(
                f"_read_index_price({symbol}) failed "
                f"({type(e).__name__}: {e})"
            )
            return (None, None)

    def _read_account_balance(self) -> Dict[str, Any]:
        """Account balance from the active broker (F7.1), keyed with the
        field names :meth:`_check_buying_power` (ORDER-004) reads.
        ``{}`` on failure.

        Maps ``IBClient.get_balance()['tradable']`` to
        ``MarginAvailableForTrading``.

        ⚠️ CORRECTION (2026-10-01). This docstring, and the comment in
        ``_check_buying_power``, both claimed "IBKR's balance does not surface
        per-position margin-used / utilization". **It does.** The
        ``account/summary`` payload already returned here under ``_raw`` carries
        ``fullinitmarginreq`` (margin committed), ``netliquidation``,
        ``fullexcessliquidity`` and ``buyingpower`` — verified live against the
        paper account. What IBKR does not surface is a pre-computed
        *percentage*, which is not the same thing, and the difference left
        ``trade_entries.margin_utilization_pct`` NULL on every IBKR-era row
        while the inputs sat unread in this very dict.

        So the percentage is derived here. Utilization is
        ``fullinitmarginreq / netliquidation`` — margin committed against total
        account value — which answers "how much of the account is working",
        the question capital-efficiency work needs.

        **Only diagnostic fields are added.** ``MarginUsedByCurrentPositions``
        and ``MarginUtilizationPct`` are read by ``_check_buying_power`` via
        ``.get()`` and feed a log line plus ``_last_margin_snapshot``; the BP
        GATE decides on ``MarginAvailableForTrading`` alone. Deliberately NOT
        adding ``NetEquityForMargin``: it sits in that method's field-priority
        list, so introducing it could change which field the gate reads and
        therefore whether a trade is allowed. A telemetry fix must not move a
        trading decision.

        ``{}`` on failure; ``None`` (never 0.0) when a field is genuinely
        absent, so the column stays honestly NULL rather than reading as a
        misleading "0% used".
        """
        try:
            # with_ledger=False (2026-10-19): this path reads ONLY `tradable`,
            # and it runs on every heartbeat. The gate attribution measured
            # `portfolio:get_ledger` at 13.8% of ALL IBKR acquisitions — fetched
            # ~1,500x/day per variant here and consumed exactly once per
            # settlement, by BROKER-RECONCILE's independent P&L anchor (which
            # keeps the default and is untouched). The opt-out is lazy inside
            # `get_balance`, so any branch that genuinely needs the ledger still
            # fetches it; this cannot produce a wrong number, only skip a call.
            bal = self.broker.get_balance(with_ledger=False) or {}
            out = {
                "MarginAvailableForTrading": bal.get("tradable"),
                "_raw": bal,
            }
            summary = bal.get("raw_summary") or {}

            def _amt(key):
                """A finite float, or None.

                The finite check is not decoration: `float("nan")` SUCCEEDS, so
                a NaN from the broker passed both guards below and wrote NaN
                into margin_utilization_pct. Found by fuzzing this function
                after the fact (2026-10-01) — it is the one defect the
                post-hoc audit of the day's changes turned up. NaN is not a
                measurement, so it must read as absent.
                """
                v = summary.get(key)
                if isinstance(v, dict):
                    v = v.get("amount")
                if v is None:
                    return None
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    return None
                return f if math.isfinite(f) else None

            used = _amt("fullinitmarginreq")
            total = _amt("netliquidation")
            if used is not None:
                out["MarginUsedByCurrentPositions"] = used
            if used is not None and total is not None and total > 0:
                out["MarginUtilizationPct"] = round(100.0 * used / total, 4)
            return out
        except Exception as e:
            logger.warning(
                f"_read_account_balance failed ({type(e).__name__}: {e})"
            )
            return {}

    # ──────────────────────────────────────────────────────────────────
    # F6 — order WRITE-path helpers (IBKR)
    #
    # These wrap IBClient's write primitives. The orchestration methods
    # (`_place_option_order`, `_close_position_with_retry`, …) delegate
    # leg placement / close to these helpers. See
    # docs/migration/F6_ORDER_WRITE_PATH_DESIGN.md.
    # ──────────────────────────────────────────────────────────────────

    def _place_leg_order(
        self,
        *,
        instrument_id,
        side: str,
        quantity: int,
        order_type: str = "LMT",
        limit_price: Optional[float] = None,
        coid: Optional[str] = None,
        ambiguous_on_timeout: bool = False,
        is_exit: bool = False,
    ) -> Dict[str, Any]:
        """Place ONE option leg on IBKR; place→poll-to-fill in one call.

        Returns a normalized result dict:
            ``{success, filled, order_id, fill_price, position_id, raw}``
        — ``position_id`` is always None (IBKR has no per-leg position
        id). ``filled`` is True only when the broker reports the full
        ``quantity`` filled.

        IBKR-only — callers branch on ``self.broker`` first; a None
        broker is a programming error.

        Args:
            instrument_id: IBKR conid of the option leg.
            side: ``"BUY"`` or ``"SELL"``.
            quantity: contracts (positive int).
            order_type: ``"LMT"`` or ``"MKT"``.
            limit_price: required for LMT; ignored for MKT.
            coid: optional client-order-id for retry-safety.
            is_exit: True when this order CLOSES exposure (stop close, unwind,
                partial flatten). Selects the short exit fill budget instead of
                the size-scaled entry one — see the timeout block below.
        """
        if self.broker is None:
            raise RuntimeError(
                "_place_leg_order is IBKR-only — caller must branch on "
                "self.broker"
            )
        # B2: any order changes the position book. Invalidate BEFORE placing so
        # that even an exception mid-flight cannot leave a pre-order snapshot
        # readable — the conservative direction is an extra fetch, never a
        # stale one.
        self._invalidate_positions_cache()
        ib_type = "MKT" if str(order_type).upper().startswith("M") else "LMT"
        # Fill timeout scales modestly with size. A serial multi-contract 0DTE
        # fill needs more poll time than a 1-lot — the 2026-06-08 forensic found
        # a 7-lot leg cut off mid-fill at the flat 30s default (a contributor to
        # the partial-fill entry-blocker). fill-the-remainder (ORDER-010) handles
        # anything beyond this, so the cap stays tight enough that 4 legs still
        # fit the entry window. The BrokerClient HTTP read timeout tracks this
        # per-call (broker_client._http_transport) so a still-filling order does
        # NOT trip an L-H1 transport-timeout abort.
        if is_exit:
            # B3 (2026-09-24): an EXIT must not inherit the ENTRY budget.
            #
            # The size-scaled value below was calibrated for entries by the
            # 2026-06-08 partial-fill forensic — a 7-lot entry legging in needs
            # poll time, and ORDER-010 fills any remainder afterwards. An exit
            # has the opposite economics: the position is moving against us (or,
            # once the short is bought back, the remaining long is riskless and
            # purely decaying), and waiting costs money at the rate the market
            # moves.
            #
            # Measured on B, 2026-09-24: after the short call was covered in 4s,
            # the long-call sale sat the full 45s budget without filling, and
            # attempt 2 filled $1.20 lower — about $560, the single largest exit
            # slippage in the variant's history (25 stops since 2026-07-24:
            # mean $43.10, total $1,077.50).
            #
            # THE DEFAULT IS MEASURED, not guessed (2026-09-25, all retained
            # logs, 15 close fills + 6 attempts that never filled):
            #     fill latency: median 2s, p90 5s, MAX 12s
            #     a 10s budget cuts 1 of 15 fills (7%) short needlessly
            #     a 15s budget cuts ZERO, and still detects a genuine non-fill
            #     30s earlier than the old 45s
            # WIDENED 15s -> 25s the same day, after the sample proved too
            # small to see the tail. On the first stop under the 15s budget
            # (2026-09-25 12:05) the cancelled order filled AFTER its cancel —
            # so it was live somewhere past 20s, well outside that measured
            # max of 12s. Fifteen fills cannot characterise a tail.
            #
            # That race left the live seat LONG 7 calls it never intended (see
            # `_correct_over_close`).
            #
            # 30s, set with MARGIN rather than at a boundary. The walk was
            # 45 -> 10 -> 15 -> 25 -> 30, and every step before this one put the
            # value AT the highest number the sample happened to contain — which
            # is how 15s got shipped against a tail it could not see. The only
            # hard facts are that 45s never raced and 20s did, so the honest
            # placement is inside that range with room, not just above the last
            # thing that broke. 30s still detects a dead order 15s sooner than
            # 45s; the over-close correction, not the timeout, is the defence.
            #
            # Re-placing sooner is safe here because the retry loop that owns
            # this call (_close_position_with_retry_ib) re-checks the broker
            # position with strict=True before every attempt after the first, so
            # a cancel that raced a fill ends the close instead of double-closing.
            try:
                fill_timeout = float(
                    (getattr(self, "strategy_config", None) or {})
                    .get("exit_fill_timeout_s", 30.0)
                )
            except (TypeError, ValueError, AttributeError):
                fill_timeout = 30.0
            fill_timeout = max(1.0, fill_timeout)
        else:
            fill_timeout = min(30.0 + 3.0 * max(0, int(quantity) - 1), 45.0)
        try:
            res = self.broker.place_and_wait_for_fill(
                conid=int(instrument_id),
                side=str(side).upper(),
                quantity=int(quantity),
                order_type=ib_type,
                limit_price=limit_price,
                timeout_seconds=fill_timeout,
                coid=coid,
            )
        except AmbiguousOrderError as e:
            # The POST may have landed but is unconfirmed. Surface a distinct
            # `ambiguous` flag so the caller ABORTS instead of re-placing under
            # a new cOID (which would double-fill). Logged CRITICAL so ARGUS /
            # the watchdog page it.
            logger.critical(
                f"_place_leg_order({instrument_id} {side} x{quantity} "
                f"{ib_type}) AMBIGUOUS — order may be LIVE but unconfirmed "
                f"(coid={coid}): {e}. Aborting leg, NOT resubmitting."
            )
            return {
                "success": False, "filled": False, "ambiguous": True,
                "order_id": None, "fill_price": None, "position_id": None,
                "raw": None,
            }
        except Exception as e:
            # L-H1: on an ENTRY place (ambiguous_on_timeout=True), a TRANSPORT /
            # timeout failure means the order MAY have landed server-side — the
            # broker runs place_and_wait_for_fill in a threadpool the client
            # timeout does NOT cancel, so the POST can fill late. Re-placing
            # under a new cOID would double-fill, so surface as AMBIGUOUS (the
            # caller aborts the leg + reconciles) instead of a clean failure.
            # We match transport-level signatures only ("unreachable",
            # "transport failed", "timeout/timed out") so a legitimate broker
            # REJECTION (e.g. insufficient margin — order never landed) still
            # returns a clean, retry-safe failure. Closes/flattens pass
            # ambiguous_on_timeout=False (they WANT a retry, not an abort).
            msg_l = str(e).lower()
            is_transport_ambiguous = (
                "timeout" in msg_l
                or "timed out" in msg_l
                or "unreachable" in msg_l
                or "transport failed" in msg_l
            )
            if ambiguous_on_timeout and is_transport_ambiguous:
                logger.critical(
                    f"_place_leg_order({instrument_id} {side} x{quantity} "
                    f"{ib_type}) TRANSPORT FAILURE on entry place — order may be "
                    f"LIVE but unconfirmed (coid={coid}): {type(e).__name__}: {e}. "
                    f"Treating as AMBIGUOUS; aborting leg, NOT resubmitting."
                )
                return {
                    "success": False, "filled": False, "ambiguous": True,
                    "order_id": None, "fill_price": None, "position_id": None,
                    "raw": None,
                    # A4 (2026-10-09): carry WHY. See the plain-failure return
                    # below for the incident that motivated it.
                    "submitted": False, "error": f"{type(e).__name__}: {e}",
                }
            logger.warning(
                f"_place_leg_order({instrument_id} {side} x{quantity} "
                f"{ib_type}) failed ({type(e).__name__}: {e})"
            )
            return {
                "success": False, "filled": False, "order_id": None,
                "fill_price": None, "position_id": None, "raw": None,
                # ── A4 (2026-10-09): carry WHY the place failed. ─────────────
                # The reason used to be logged here and then DISCARDED, so a
                # caller could only see `filled=False` and had no way to tell
                # "the order was never submitted" from "it didn't fill". On
                # 2026-10-08 that made the close loop report "did not fill" five
                # times when the truth was that every order had been REFUSED at
                # an unmappable IBKR prompt and never reached the market — a
                # misdirection that cost real diagnosis time. `submitted` is
                # False because an exception here means the place did not
                # complete; the ambiguous branch above says the same but adds
                # `ambiguous` so callers still abort rather than retry.
                "submitted": False, "error": f"{type(e).__name__}: {e}",
            }
        filled_qty = res.get("filled_quantity") or 0
        return {
            "success": bool(res.get("order_id")),
            "filled": filled_qty >= int(quantity),
            # Surface the partial-fill count so callers can detect a leg
            # that filled SOME but not all contracts (ORDER-010) instead of
            # treating it as a clean miss and silently dropping the filled
            # contracts into an untracked naked position.
            "filled_quantity": int(filled_qty),
            "requested_quantity": int(quantity),
            "order_id": res.get("order_id"),
            "fill_price": res.get("avg_fill_price"),
            "position_id": None,  # IBKR has no per-leg position id
            "raw": res,
        }

    def _close_leg_order(
        self, *, instrument_id, side: str, quantity: int,
        coid: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Close ONE option leg on IBKR with a market order.

        Thin wrapper over :meth:`_place_leg_order` — IBKR has no
        open/close order flag; a close is just a market order in the
        opposite direction (``side`` = the close direction: BUY to
        close a short, SELL to close a long). Same normalized result.
        """
        return self._place_leg_order(
            instrument_id=instrument_id, side=side, quantity=quantity,
            order_type="MKT", coid=coid, is_exit=True,
        )

    def _cancel_order(self, order_id) -> bool:
        """Cancel a working order on the active broker. False on
        failure."""
        # B2: a cancel can race a fill (the ORDER-010 case), so the book may
        # have moved either way. Drop the cache.
        self._invalidate_positions_cache()
        try:
            return bool(self.broker.cancel_order(str(order_id)))
        except Exception as e:
            logger.warning(
                f"_cancel_order({order_id}) failed ({type(e).__name__}: {e})"
            )
            return False

    def _get_order_status(self, order_id) -> Dict[str, Any]:
        """Current status of an order from the active broker. ``{}`` on
        failure."""
        try:
            return self.broker.get_order_status(str(order_id)) or {}
        except Exception as e:
            logger.warning(
                f"_get_order_status({order_id}) failed "
                f"({type(e).__name__}: {e})"
            )
            return {}

    def _get_open_orders(self) -> List[Dict[str, Any]]:
        """All live orders on the active broker. ``[]`` on failure."""
        try:
            return self.broker.get_open_orders() or []
        except Exception as e:
            logger.warning(
                f"_get_open_orders failed ({type(e).__name__}: {e})"
            )
            return []

    def _refresh_chart_data_for_scouting(self):
        """MKT-031: Fetch 1-min OHLC bars for ATR calculation. Caches result.

        Stores NORMALIZED bars (keys: open/high/low/close/volume/timestamp_ms)
        in self._cached_chart_bars — broker-independent shape so downstream
        ATR/EMA code doesn't need to know whether IB or Saxo provided them.
        """
        bars = self._read_recent_bars(
            horizon_min=self.chart_horizon_minutes,
            count=self.chart_bars_count,
        )
        if bars:
            self._cached_chart_bars = bars
            self._cached_chart_time = get_us_market_time()

    # =========================================================================
    # MKT-031: SMART ENTRY WINDOWS — Scoring Engine
    # =========================================================================

    def _score_entry_conditions(self, now) -> Tuple[int, Dict[str, int]]:
        """
        MKT-031: Score 2 parameters for smart entry timing.

        Parameters:
          1. Post-spike calm (ATR declining from elevated) — 0-70 pts
          2. Momentum pause (price calm over 2 min) — 0-30 pts

        Returns:
            (total_score, {"post_spike": N, "momentum": N})
        """
        # Refresh chart data if stale (> 2 min old)
        if (self._cached_chart_bars and self._cached_chart_time
                and (now - self._cached_chart_time).total_seconds() > 120):
            self._refresh_chart_data_for_scouting()

        spike = self._score_post_spike_calm()
        momentum = self._score_momentum_pause()

        details = {"post_spike": spike, "momentum": momentum}
        return spike + momentum, details

    def _score_post_spike_calm(self) -> int:
        """
        Parameter 1: ATR(3) declining from elevated level (0-70 pts).

        Uses cached 1-min OHLC bars. Compares recent ATR(3) vs prior ATR(3).
        Full points when ATR is declining from a recently elevated level
        (market had a spike but is now consolidating — the "Henry Schwartz pattern").

        Scoring:
          ATR declining 50%+ from elevated peak → 70
          ATR declining 25%+ from elevated peak → 55
          ATR declining 10%+ from elevated peak → 40
          ATR declining but no clear prior spike → 20
          ATR rising or flat → 0

        "Elevated" = previous ATR(3) > 1.5× long-term ATR(14).
        """
        if not self._cached_chart_bars or len(self._cached_chart_bars) < 15:
            return 0

        bars = self._cached_chart_bars

        # Cached bars are normalized by _read_recent_bars — keys are
        # open/high/low/close/volume/timestamp_ms regardless of broker.
        highs = [b.get("high", 0) for b in bars]
        lows = [b.get("low", 0) for b in bars]
        closes = [b.get("close", 0) for b in bars]

        # Filter zero prices
        valid = [(h, l, c) for h, l, c in zip(highs, lows, closes) if h > 0 and l > 0 and c > 0]
        if len(valid) < 15:
            return 0

        vh, vl, vc = zip(*valid)

        # Current ATR(3) from most recent 4 bars, prev ATR(3) from 4 bars before that
        current_atr = calculate_atr(list(vh[-4:]), list(vl[-4:]), list(vc[-4:]), period=3)
        prev_atr = calculate_atr(list(vh[-8:-4]), list(vl[-8:-4]), list(vc[-8:-4]), period=3)
        long_atr = calculate_atr(list(vh), list(vl), list(vc), period=min(14, len(valid) - 1))

        if current_atr <= 0 or prev_atr <= 0:
            logger.debug(f"MKT-031 ATR: zero values (current={current_atr:.4f}, prev={prev_atr:.4f})")
            return 0

        is_declining = current_atr < prev_atr
        was_elevated = prev_atr > (long_atr * 1.5) if long_atr > 0 else False
        decline_pct = (prev_atr - current_atr) / prev_atr if is_declining else 0

        logger.debug(
            f"MKT-031 ATR: current={current_atr:.4f}, prev={prev_atr:.4f}, "
            f"long={long_atr:.4f}, declining={is_declining}, "
            f"elevated={was_elevated} (threshold={long_atr * 1.5:.4f}), "
            f"decline={decline_pct*100:.1f}%"
        )

        if is_declining and was_elevated:
            if decline_pct >= 0.50:
                return 70
            elif decline_pct >= 0.25:
                return 55
            else:
                return 40
        elif is_declining:
            return 20
        return 0

    def _score_momentum_pause(self) -> int:
        """
        Parameter 2: |price_change| over 2 min (0-30 pts). In-memory only.

        Uses MarketData.price_history deque. Zero API cost.

        Scoring (default threshold = 0.05%):
          < 0.025% (~$1.50 at SPX 6000) → 30
          < 0.05% (~$3) → 25
          < 0.10% (~$6) → 10
          >= 0.10% → 0
        """
        history = self.market_data.price_history
        if len(history) < 3 or self.current_price <= 0:
            return 0

        cutoff = get_us_market_time() - timedelta(minutes=2)
        oldest = None
        for ts, price in history:
            if ts >= cutoff:
                oldest = price
                break

        if not oldest or oldest <= 0:
            logger.debug(f"MKT-031 Momentum: no price found in 2min window (history={len(history)})")
            return 0

        pct = abs((self.current_price - oldest) / oldest) * 100
        threshold = self.scout_momentum_threshold
        delta = self.current_price - oldest

        logger.debug(
            f"MKT-031 Momentum: price={self.current_price:.2f}, "
            f"2min_ago={oldest:.2f}, delta={delta:+.2f}, "
            f"pct={pct:.4f}% (thresholds: {threshold*0.5:.3f}/{threshold:.3f}/{threshold*2:.3f})"
        )

        if pct < threshold * 0.5:
            return 30   # Very calm (< 0.025%)
        if pct < threshold:
            return 25   # Calm (< 0.05%)
        if pct < threshold * 2:
            return 10   # Mild (< 0.10%)
        return 0

    # =========================================================================
    # MKT-018: EARLY CLOSE BASED ON RETURN ON CAPITAL (ROC)
    # =========================================================================

    def _handle_monitoring(self) -> str:
        """
        Override parent to add MKT-018 early close check after stop loss monitoring.

        Flow: parent handles stops + entry scheduling → then we check ROC threshold.
        Early close only runs AFTER all entries are placed and if positions are open.
        """
        # Run parent monitoring (stop checks, entry scheduling, etc.)
        result = super()._handle_monitoring()

        # MKT-033: Check if any surviving long legs can be sold for profit
        # Only relevant when short_only_stop is enabled (longs stay open after stop)
        if self.short_only_stop:
            self._check_long_salvage()

        # MKT-018: Check early close AFTER parent monitoring completes
        # Only check if:
        # 1. Early close is enabled
        # 2. Not already triggered
        # 3. All entries have been placed (or skipped/failed)
        # 4. There are active positions to close
        # 5. Not in last 15 minutes before close (positions will expire naturally)
        if (self.early_close_enabled
            and not self._early_close_triggered
            and self._next_entry_index >= len(self.entry_times)
            and len(self.daily_state.active_entries) > 0):

            now = get_us_market_time()
            if now.hour < 15 or (now.hour == 15 and now.minute < 45):
                early_close_result = self._check_early_close()
                if early_close_result:
                    return early_close_result

        # MKT-047: EOD safety flatten. INTENTIONALLY fires in the final minutes
        # (after MKT-018's < 15:45 window), force-closing any still-open 0DTE
        # short before the un-closable expiry race. One-shot per day.
        if (self.eod_flatten_enabled
                and not self._eod_flatten_done
                and len(self.daily_state.active_entries) > 0):
            flatten_result = self._check_eod_flatten()
            if flatten_result:
                return flatten_result

        # MKT-047 continuous re-check (2026-08-20): after the primary sweep
        # above has fired once, keep watching every side it left riding —
        # see _check_eod_flatten_recheck's docstring for the real near-miss
        # that motivated this. Runs on the same per-tick cadence as
        # everything else in this method; a no-op return (None) on every
        # tick where nothing has drifted into danger.
        if (self.eod_flatten_enabled
                and self._eod_flatten_done
                and len(self.daily_state.active_entries) > 0):
            recheck_result = self._check_eod_flatten_recheck()
            if recheck_result:
                return recheck_result

        return result

    def _check_early_close(self) -> Optional[str]:
        """
        MKT-018: Check if Return on Capital threshold is met for early close.

        Calculates: ROC = (net_pnl - close_cost) / capital_deployed
        If ROC >= threshold, triggers _execute_early_close().

        Returns:
            Action string if early close triggered, None otherwise.
        """
        # Calculate current net P&L (same as heartbeat: realized + unrealized - commission)
        unrealized = self._get_total_saxo_pnl()
        total_pnl = self.daily_state.total_realized_pnl + unrealized
        net_pnl = total_pnl - self.daily_state.total_commission

        # Count active position LEGS (not entries)
        active_legs = self._count_active_position_legs()
        close_cost = active_legs * self.early_close_cost_per_position

        # Calculate ROC
        capital_deployed = self._calculate_capital_deployed()
        if capital_deployed <= 0:
            return None

        pnl_after_close = net_pnl - close_cost
        roc = pnl_after_close / capital_deployed

        if roc >= self.early_close_roc_threshold:
            # MKT-023: Check if holding is better than closing now
            if self.hold_check_enabled:
                should_close, hold_details = self._check_hold_vs_close(pnl_after_close)
                if not should_close:
                    wc = hold_details['worst_case_hold_pnl']
                    advantage = wc - pnl_after_close
                    logger.info(
                        f"MKT-023 HOLD CHECK: ROC {roc*100:.2f}% >= threshold, "
                        f"BUT holding is better | close_now=${pnl_after_close:.2f} vs "
                        f"worst_hold=${wc:.2f} (+${advantage:.2f}) | "
                        f"Lean: {hold_details['market_lean']} | "
                        f"Cushion: Call {hold_details['avg_call_cushion']:.0f}% / "
                        f"Put {hold_details['avg_put_cushion']:.0f}%"
                    )
                    self._log_safety_event(
                        "MKT-023_HOLD",
                        f"ROC {roc*100:.2f}% but hold better by ${advantage:.2f} "
                        f"({hold_details['market_lean']})"
                    )
                    return None  # Don't close — hold is better

            logger.warning(
                f"MKT-018 EARLY CLOSE TRIGGERED: ROC {roc*100:.2f}% >= "
                f"{self.early_close_roc_threshold*100:.1f}% threshold | "
                f"net_pnl=${net_pnl:.2f} - close_cost=${close_cost:.2f} = "
                f"${pnl_after_close:.2f} / capital=${capital_deployed:.0f}"
            )
            return self._execute_early_close(roc)

        return None

    def _check_hold_vs_close(self, close_now_pnl: float) -> Tuple[bool, Dict[str, Any]]:
        """
        MKT-023: Compare close-now P&L vs worst-case hold P&L.

        Determines market lean from average cushion per side, then calculates
        what happens if the stressed side gets fully stopped and the safe side
        expires worthless. If holding is better even in that worst case, returns
        should_close=False.

        Args:
            close_now_pnl: Net P&L if we close all positions now (net_pnl - close_cost)

        Returns:
            (should_close, details_dict) where details_dict has diagnostic data.
        """
        details: Dict[str, Any] = {
            'close_now_pnl': close_now_pnl,
        }

        # --- Step A: Collect per-side cushions across active entries ---
        call_cushions: List[float] = []
        put_cushions: List[float] = []
        # (entry, side_name, credit, stop_level)
        active_sides: List[Tuple[Any, str, float, float]] = []

        for entry in self.daily_state.active_entries:
            call_active = not (
                entry.call_side_stopped
                or getattr(entry, 'call_side_expired', False)
                or getattr(entry, 'call_side_skipped', False)
            )
            put_active = not (
                entry.put_side_stopped
                or getattr(entry, 'put_side_expired', False)
                or getattr(entry, 'put_side_skipped', False)
            )

            if call_active and entry.call_side_stop > 0:
                cushion = (entry.call_side_stop - entry.call_spread_value) / entry.call_side_stop * 100
                call_cushions.append(cushion)
                active_sides.append((entry, "call", entry.call_spread_credit, entry.call_side_stop))

            if put_active and entry.put_side_stop > 0:
                cushion = (entry.put_side_stop - entry.put_spread_value) / entry.put_side_stop * 100
                put_cushions.append(cushion)
                active_sides.append((entry, "put", entry.put_spread_credit, entry.put_side_stop))

        # --- Step B: Determine market lean ---
        avg_call = sum(call_cushions) / len(call_cushions) if call_cushions else 0
        avg_put = sum(put_cushions) / len(put_cushions) if put_cushions else 0
        details['avg_call_cushion'] = avg_call
        details['avg_put_cushion'] = avg_put

        # Can't determine lean if only one side exists (all one-sided entries)
        if not call_cushions or not put_cushions:
            details['market_lean'] = 'ONE_SIDED'
            details['reason'] = 'all_one_sided'
            return (True, details)  # Let MKT-018 close

        # No clear lean if cushions are nearly equal
        if abs(avg_call - avg_put) < self.hold_check_lean_tolerance:
            details['market_lean'] = 'EQUAL'
            details['reason'] = 'no_clear_lean'
            return (True, details)  # Let MKT-018 close

        # Lower cushion = stressed
        if avg_call < avg_put:
            stressed_side = "call"
            details['market_lean'] = 'CALLS_STRESSED'
        else:
            stressed_side = "put"
            details['market_lean'] = 'PUTS_STRESSED'

        # --- Step C: Calculate worst-case hold P&L ---
        safe_credit_sum = 0.0
        stressed_credit_sum = 0.0
        stressed_net_sum = 0.0
        stressed_sides_count = 0
        # v8: commission for potential stops scales by each entry's stamped count.
        # Mixed-contract days (if config flips) need per-entry contribution, not a
        # single self.contracts_per_entry multiplier.
        stressed_commission_contracts = 0

        for entry, side, credit, stop_level in active_sides:
            if side == stressed_side:
                # Worst case: this side gets stopped
                # Net = credit collected - cost to close at stop level
                stressed_credit_sum += credit
                stressed_net_sum += (credit - stop_level)
                stressed_sides_count += 1
                stressed_commission_contracts += entry.contracts
            else:
                # Safe side expires worthless = keep full credit
                safe_credit_sum += credit

        # Commission for stop closes (2 legs per stopped side × that entry's contracts)
        stop_close_commission = (
            stressed_commission_contracts * 2 * self.commission_per_leg
        )

        worst_case_hold_pnl = (
            self.daily_state.total_realized_pnl   # Already-realized P&L
            + safe_credit_sum                      # Safe sides expire worthless
            + stressed_net_sum                     # Stressed sides get stopped
            - self.daily_state.total_commission    # Commission already incurred
            - stop_close_commission                # Additional commission for stops
        )

        # Best case: ALL active sides expire worthless (no stops at all)
        all_expire_pnl = (
            self.daily_state.total_realized_pnl
            + safe_credit_sum + stressed_credit_sum  # All credits kept
            - self.daily_state.total_commission
        )

        details['worst_case_hold_pnl'] = worst_case_hold_pnl
        details['all_expire_pnl'] = all_expire_pnl
        details['safe_credit_sum'] = safe_credit_sum
        details['stressed_credit_sum'] = stressed_credit_sum
        details['stressed_net_sum'] = stressed_net_sum
        details['stressed_sides_count'] = stressed_sides_count
        details['stop_close_commission'] = stop_close_commission

        # --- Step D: Decision ---
        # Strictly > : if equal, close (bird-in-hand principle)
        if worst_case_hold_pnl > close_now_pnl:
            details['decision'] = 'HOLD'
            return (False, details)
        else:
            details['decision'] = 'CLOSE'
            return (True, details)

    def _count_active_position_legs(self) -> int:
        """Count individual position legs still open across all active entries."""
        # Count by the CONID (uic), not position_id: IBKR has no per-leg
        # position id (always None) so a pos_id count returns 0 on every live
        # leg (06-04 audit). uic falls back to pos_id for the dry-run DRY_* ids.
        count = 0
        for entry in self.daily_state.active_entries:
            if not entry.call_side_stopped and not entry.call_side_expired and not getattr(entry, 'call_side_skipped', False):
                if entry.short_call_uic or entry.short_call_position_id:
                    count += 1
                if entry.long_call_uic or entry.long_call_position_id:
                    count += 1
            if not entry.put_side_stopped and not entry.put_side_expired and not getattr(entry, 'put_side_skipped', False):
                if entry.short_put_uic or entry.short_put_position_id:
                    count += 1
                if entry.long_put_uic or entry.long_put_position_id:
                    count += 1
        return count

    def _execute_early_close(self, roc: float) -> str:
        """
        MKT-018: Close ALL active positions to lock in profit.

        This is an IRREVERSIBLE action — once triggered, all positions are closed
        via market orders and the daily summary is sent immediately.

        Args:
            roc: Return on Capital that triggered the close
        """
        now = get_us_market_time()
        self._early_close_triggered = True
        self._early_close_time = now

        logger.info("=" * 60)
        logger.info("MKT-018: EXECUTING EARLY CLOSE - closing all active positions")
        logger.info("=" * 60)

        # Phase 1: Close each active entry's open legs
        entries_closed = 0
        legs_closed = 0
        legs_failed = 0
        deferred_legs = []  # For async fill lookup

        # Take a snapshot of active entries (list may change as we mark sides)
        active_snapshot = list(self.daily_state.active_entries)

        for entry in active_snapshot:
            # Dry-run cost correction, mirroring _execute_eod_flatten and
            # _check_eod_flatten_recheck. _close_entry_early books the side via
            # _book_early_close_side_pnl UNCONDITIONALLY, and in dry-run there
            # is no simulated fill — side_close_cost arrives as 0, so it books
            # the FULL credit as though the position closed for free.
            #
            # MKT-018 is disabled on all seven variants and defaults False in
            # code, so this path is dormant; the correction is added anyway
            # because the omission was a trap armed for whoever re-enables it.
            # Found 2026-09-18 by sweeping every caller of _close_entry_early
            # rather than by tripping over it — the same defect cost variant A
            # a day that read +$24.85 against a true ~-$40 on 2026-08-20.
            call_expired_before = entry.call_side_expired
            put_expired_before = entry.put_side_expired
            entry_legs_closed, entry_legs_failed, entry_deferred = self._close_entry_early(entry)
            if entry.call_side_expired and not call_expired_before:
                self._eod_flatten_dry_run_correct(entry, "call")
            if entry.put_side_expired and not put_expired_before:
                self._eod_flatten_dry_run_correct(entry, "put")
            legs_closed += entry_legs_closed
            legs_failed += entry_legs_failed
            deferred_legs.extend(entry_deferred)
            if entry_legs_closed > 0 or entry_legs_failed > 0:
                entries_closed += 1

        # Phase 2: Run deferred fill lookup in background thread if any legs had fill_price=None
        if deferred_legs:
            self._spawn_async_early_close_fill_correction(deferred_legs)

        # Phase 3: Unregister positions from registry
        # Only clear position IDs for sides that were successfully closed.
        # If a leg failed to close, keep its position_id/uic so it remains
        # trackable (settlement will handle it as a normal expiration).
        for entry in self.daily_state.entries:
            # Call side: only clear if marked as early-closed (expired flag set by _close_entry_early)
            if entry.call_side_expired or entry.call_side_stopped or getattr(entry, 'call_side_skipped', False):
                for leg in ["short_call", "long_call"]:
                    pos_id = getattr(entry, f"{leg}_position_id", None)
                    if pos_id:
                        try:
                            self.registry.unregister(pos_id)
                        except Exception:
                            pass
                        setattr(entry, f"{leg}_position_id", None)
                        setattr(entry, f"{leg}_uic", 0)
            # Put side: same logic
            if entry.put_side_expired or entry.put_side_stopped or getattr(entry, 'put_side_skipped', False):
                for leg in ["short_put", "long_put"]:
                    pos_id = getattr(entry, f"{leg}_position_id", None)
                    if pos_id:
                        try:
                            self.registry.unregister(pos_id)
                        except Exception:
                            pass
                        setattr(entry, f"{leg}_position_id", None)
                        setattr(entry, f"{leg}_uic", 0)

        # Phase 4: Mark bot state
        self.state = MEICState.DAILY_COMPLETE
        self._settlement_reconciliation_complete = True  # No settlement needed
        self._daily_summary_sent = True  # Prevent duplicate alert in _handle_daily_complete

        # Phase 5: Record the locked-in P&L
        final_net_pnl = self.daily_state.total_realized_pnl - self.daily_state.total_commission
        self._early_close_pnl = final_net_pnl

        # Phase 6: Save state before any logging (crash safety)
        self._save_state_to_disk()

        # Phase 7: Send alert (MEDIUM priority — profit locked in)
        try:
            capital_deployed = self._calculate_capital_deployed()
            self.alert_service.send_alert(
                alert_type=AlertType.PROFIT_TARGET,
                title=f"MKT-018 Early Close: +${final_net_pnl:.2f} ({roc*100:.1f}% ROC)",
                message=(
                    f"Closed all {entries_closed} entries ({legs_closed} legs) at {now.strftime('%I:%M %p ET')}\n"
                    f"ROC: {roc*100:.2f}% (threshold: {self.early_close_roc_threshold*100:.1f}%)\n"
                    f"Net P&L: ${final_net_pnl:.2f} | Capital: ${capital_deployed:,.0f}"
                ),
                priority=AlertPriority.MEDIUM,
                contracts=self.contracts_per_entry,
            )
        except Exception as e:
            logger.error(f"MKT-018: Alert failed: {e}")

        # Phase 8: Log daily summary IMMEDIATELY
        # No need to wait for settlement — all positions are already closed.
        # Wait for async fill corrections first (base class waits 15s, but early close
        # can have many deferred legs needing 3s sleep + retries each).
        if deferred_legs:
            wait_time = min(3.0 + len(deferred_legs) * 5.0, 60.0)  # Scale with legs, cap at 60s
            self._wait_for_pending_fill_corrections(timeout=wait_time)
        try:
            self.log_daily_summary()
            self.log_account_summary()
            self.log_performance_metrics()
            self.log_position_snapshot()
        except Exception as e:
            logger.error(f"MKT-018: Daily summary logging failed: {e}")

        logger.info("=" * 60)
        logger.info(
            f"MKT-018: EARLY CLOSE COMPLETE | {entries_closed} entries, "
            f"{legs_closed} legs closed, {legs_failed} failed | "
            f"Net P&L: ${final_net_pnl:.2f} | ROC: {roc*100:.2f}%"
        )
        logger.info("=" * 60)

        return (
            f"MKT-018 EARLY CLOSE: +${final_net_pnl:.2f} ({roc*100:.1f}% ROC) - "
            f"all positions closed at {now.strftime('%I:%M %p ET')}"
        )

    def _check_eod_flatten(self) -> Optional[str]:
        """MKT-047: at the EOD cutoff (earlier on FOMC announcement days),
        force-close every open 0DTE short so a late breach can't ride to max loss
        in the un-closable final minutes before expiry. Idempotent per ET day —
        returns an action string if it flattens, else None.

        0DTE-ONLY (2026-06-18 fix): this is meaningless — and HARMFUL — for the
        multi-day calendar variants (D/E), which inherit this monitoring path but
        hold positions for DAYS, not to a 4pm expiry. On 06-18 it force-closed D's
        calendar at 15:50; on a day D transforms it would flatten the risk-free IC
        the same afternoon and destroy the multi-day hold. Calendars set
        requires_protective_wings=False (the 0DTE ICs keep it True), so gate on it
        and let the calendars manage their own EOD via _dc_manage_calendar."""
        if not getattr(self, "requires_protective_wings", True):
            return None  # multi-day calendar — never EOD-flatten (D/E own their close)
        if not self.eod_flatten_enabled or self._eod_flatten_done:
            return None
        if not self.daily_state.active_entries:
            return None
        now = get_us_market_time()
        try:
            from shared.event_calendar import is_fomc_announcement_day
            is_fomc = is_fomc_announcement_day(now.date())
        except Exception:
            is_fomc = False
        cutoff = self.eod_flatten_time_fomc_et if is_fomc else self.eod_flatten_time_et
        try:
            ch, cm = (int(x) for x in str(cutoff).split(":"))
        except Exception:
            ch, cm = 15, 50
        if (now.hour, now.minute) < (ch, cm):
            return None  # not yet at the cutoff
        return self._execute_eod_flatten(cutoff_label=cutoff, is_fomc=is_fomc)

    def _eod_flatten_can_skip(self, entry) -> bool:
        """OTM-skip gate (MKT-047, 2026-06-25): True iff EVERY still-alive SHORT in
        ``entry`` is at least ``eod_flatten_skip_otm_pts`` OTM, so the entry will
        cash-settle worthless and need NOT be closed in the un-closable window
        (it just reverts to the normal ride-to-expiry + settlement path).

        Conservative — returns False (i.e. CLOSE the entry) when the skip is
        disabled (pts <= 0), the spot/strikes are unreadable, OR any alive short is
        within the cushion. Requires >= 1 alive short (nothing to skip otherwise).
        SPXW is cash-settled (no assignment risk) and the final-10-min reversal
        study shows ~0% touch at >= 20pt, so a >= 20pt-OTM short settles worthless
        safely; closing it only burns the close cost + commission.

        NOTE: this is the whole-entry gate (True only if EVERY alive short is safe).
        When only ONE side is safe, the per-side gate `_eod_flatten_can_skip_side`
        lets that side ride while the at-risk side is still flattened — added
        2026-07-06 after the per-entry all-or-nothing gate needlessly bought back C's
        72-77pt-OTM puts because the call side was ~18pt OTM."""
        cushion = getattr(self, "eod_flatten_skip_otm_pts", 20.0)
        if cushion <= 0:
            return False  # skip disabled → always close (pre-2026-06-25 behavior)
        spot = getattr(self, "current_price", None)
        if not (isinstance(spot, (int, float)) and spot > 0):
            return False  # no usable spot → can't assess → close to be safe
        any_alive_short = False
        for side, strike_attr in (("call", "short_call_strike"), ("put", "short_put_strike")):
            if (getattr(entry, f"{side}_side_stopped", False)
                    or getattr(entry, f"{side}_side_expired", False)
                    or getattr(entry, f"{side}_side_skipped", False)
                    or getattr(entry, f"{side}_side_pivot_closed", False)):
                continue  # not an alive short (incl. a directional-pivot close)
            strike = getattr(entry, strike_attr, None)
            if not (isinstance(strike, (int, float)) and strike > 0):
                return False  # unreadable short strike → close to be safe
            any_alive_short = True
            otm = (strike - spot) if side == "call" else (spot - strike)
            if otm < cushion:
                return False  # a short within the cushion → close the whole entry
        return any_alive_short

    def _eod_flatten_can_skip_side(self, entry, side_name: str) -> bool:
        """Per-SIDE OTM-skip gate (MKT-047, 2026-07-06). True iff ``side_name``'s
        (``"call"``/``"put"``) alive short is at least ``eod_flatten_skip_otm_pts``
        OTM, so THAT side cash-settles worthless and need NOT be bought back in the
        un-closable window — even when the sibling side on the same entry is at-risk.

        This is what fixes the 2026-07-06 C leak: the per-ENTRY gate above returns
        False (close the whole entry) the moment ANY short is within the cushion, so
        a ~18pt-OTM short call forced a needless buy-back of the 72-77pt-OTM put side
        (~$215 of profit given back). Flattening only the at-risk side, and leaving
        the safe side to ride to free worthless expiry, keeps the pre-expiry tail
        protection where it matters without the bleed.

        Same conservative failure posture as the whole-entry gate: returns False (=>
        CLOSE the side) when the skip is disabled, the spot/strike is unreadable, the
        side is not an alive short, or the short is within the cushion."""
        cushion = getattr(self, "eod_flatten_skip_otm_pts", 20.0)
        if cushion <= 0:
            return False  # skip disabled → always close
        spot = getattr(self, "current_price", None)
        if not (isinstance(spot, (int, float)) and spot > 0):
            return False  # no usable spot → can't assess → close to be safe
        # Only an ALIVE short can be skipped (a stopped/expired/skipped/pivot-closed
        # side is already handled and is not in _close_entry_early's sides_to_close).
        if (getattr(entry, f"{side_name}_side_stopped", False)
                or getattr(entry, f"{side_name}_side_expired", False)
                or getattr(entry, f"{side_name}_side_skipped", False)
                or getattr(entry, f"{side_name}_side_pivot_closed", False)):
            return False
        strike = getattr(entry, f"short_{side_name}_strike", None)
        if not (isinstance(strike, (int, float)) and strike > 0):
            return False  # unreadable short strike → close to be safe
        otm = (strike - spot) if side_name == "call" else (spot - strike)
        return otm >= cushion

    # Space between retries of a re-check close that transacted 0 legs —
    # mirrors brandon/strategy.py's _BRANDON_FAILED_CLOSE_COOLDOWN_S exactly
    # (same rationale: don't hammer the broker + re-alert every tick on a
    # doomed close; the side stays alive and monitored either way).
    _EOD_RECHECK_FAILED_COOLDOWN_S = 90.0

    def _eod_recheck_failed_store(self) -> dict:
        """(entry_number, side) -> last-failed-close timestamp. Lazily
        created so a bare __new__-constructed test instance is safe."""
        store = getattr(self, "_eod_recheck_failed_at", None)
        if store is None:
            store = {}
            self._eod_recheck_failed_at = store
        return store

    def _eod_recheck_in_cooldown(self, entry, side: str) -> bool:
        last = self._eod_recheck_failed_store().get((entry.entry_number, side))
        if last is None:
            return False
        try:
            elapsed = (get_us_market_time() - last).total_seconds()
        except Exception:
            return False
        return elapsed < self._EOD_RECHECK_FAILED_COOLDOWN_S

    def _eod_recheck_mark_failed(self, entry, side: str) -> None:
        self._eod_recheck_failed_store()[(entry.entry_number, side)] = get_us_market_time()

    def _eod_recheck_clear_failed(self, entry, side: str) -> None:
        self._eod_recheck_failed_store().pop((entry.entry_number, side), None)

    @staticmethod
    def _eod_side_is_live_short(entry, side_name: str) -> bool:
        """True iff ``side_name`` is a genuine alive short _close_entry_early
        would actually attempt to close — mirrors its own internal gate
        EXACTLY (strategy.py sides_to_close, not skip_sides-dependent).

        Needed because `_eod_flatten_can_skip_side` returning False is
        overloaded: it means EITHER "genuinely at risk" OR "not an alive
        short at all" (already stopped/expired/skipped/pivot-closed, or —
        critically for a put-only/call-only entry — a side that was simply
        NEVER PLACED). The primary flatten doesn't need to tell these apart
        (closing a not-alive side is already a safe no-op inside
        `_close_entry_early`), but the re-check's failure/cooldown tracking
        does — without this, a put-only entry's never-placed call side gets
        misdiagnosed as a "close FAILED" every tick forever.
        """
        return bool(
            not getattr(entry, f"{side_name}_side_stopped", False)
            and not getattr(entry, f"{side_name}_side_expired", False)
            and not getattr(entry, f"{side_name}_side_skipped", False)
            and not getattr(entry, f"{side_name}_side_pivot_closed", False)
            and (getattr(entry, f"short_{side_name}_uic", None)
                 or getattr(entry, f"short_{side_name}_position_id", None))
        )

    def _check_eod_flatten_recheck(self) -> Optional[str]:
        """MKT-047 continuous safety net (2026-08-20 execution audit finding).

        The primary flatten (_check_eod_flatten / _execute_eod_flatten) makes
        its OTM-skip decision ONCE, at the 15:50 ET cutoff — a single point-in-
        time snapshot. Real 2026-08-20 near-miss on variant B (live paper
        money): two short puts measured 11pt OTM at that single check and were
        left to ride to free expiry, but SPX kept drifting in the final
        minutes and the cushion shrank to 0.84pt (essentially at-the-money) at
        15:57:30 ET before recovering to 1.4pt by the 16:00 close. No loss
        resulted, but a decision made once, 10 minutes before close, never
        got re-evaluated as price kept moving in that window.

        This re-checks every side that was left riding, on EVERY tick from
        the moment the primary flatten fires until market close — reusing the
        bot's existing monitoring cadence (already runs every ~2-12s during
        market hours depending on mode/variant; see get_recommended_check_
        interval) rather than a new timer. Deliberately NOT a restructure of
        the primary flatten itself (which stays exactly as before, one-shot,
        fully covered by its existing tests) — this is a narrowly-scoped
        second layer with its own cooldown/logging, calling the SAME
        `_eod_flatten_can_skip_side` gate and the SAME `_close_entry_early`
        close path, both of which are already correctly idempotent at side
        granularity (a side that's closed/expired/skipped is permanently
        excluded from `_close_entry_early`'s `sides_to_close`), so repeated
        calls cannot double-close a side. Silent on every tick where nothing
        changes — only logs/alerts/saves state when a side actually closes or
        a close attempt fails.
        """
        if not getattr(self, "requires_protective_wings", True):
            return None  # multi-day calendar — never applies
        if not self.eod_flatten_enabled or not self._eod_flatten_done:
            return None  # only runs AFTER the primary sweep has fired once
        if not self.daily_state.active_entries:
            return None
        now = get_us_market_time()
        try:
            close_t = get_market_close_time(now)
            mins_to_close = ((close_t.hour * 60 + close_t.minute)
                              - (now.hour * 60 + now.minute))
        except Exception:
            # Conservative fallback: assume a normal 16:00 ET close rather
            # than silently disabling the re-check on an unexpected error.
            mins_to_close = (16 * 60) - (now.hour * 60 + now.minute)
        if mins_to_close <= 0:
            return None  # market closed — the primary/settlement path takes over

        # Bound how much wall-clock time a single tick can spend blocked in
        # retrying `_close_entry_early` across MULTIPLE entries. A single
        # stuck leg can still take up to ~2.7min (pre-existing risk, shared
        # with the primary sweep) — this budget only prevents that cost from
        # COMPOUNDING serially across several entries within one tick, which
        # would otherwise starve every OTHER entry's safety checks for the
        # remainder of the ~10min re-check window. Any entry not reached this
        # tick is picked up on the next one.
        _RECHECK_TICK_BUDGET_S = 60.0
        tick_budget_start = time.monotonic()

        # Round-2 review finding: iterating active_entries in the SAME fixed
        # order every tick means a single entry that blows the budget on
        # EVERY tick (e.g. a stuck leg whose price keeps oscillating across
        # the cushion boundary, repeatedly re-arming via the cooldown-clear-
        # on-safe logic above) can perpetually sit first in line and starve
        # every LATER entry of its own recheck coverage for a large fraction
        # of the ~10min window — exactly the failure mode this budget exists
        # to prevent, reopened across ticks instead of within one. Rotating
        # the start point to just past wherever the PREVIOUS tick left off
        # means a persistently-stuck entry gets pushed to the back of the
        # queue next tick instead of perpetually blocking the front of it.
        entries_this_tick = list(self.daily_state.active_entries)
        n_entries = len(entries_this_tick)
        start_idx = (getattr(self, "_eod_recheck_next_start_idx", 0) % n_entries) if n_entries else 0
        ordered_entries = entries_this_tick[start_idx:] + entries_this_tick[:start_idx]

        legs_closed = legs_failed = 0
        reached = 0
        for entry in ordered_entries:
            if time.monotonic() - tick_budget_start >= _RECHECK_TICK_BUDGET_S:
                logger.warning(
                    "MKT-047-RECHECK: tick time budget (%.0fs) exhausted — "
                    "deferring remaining entries to the next tick",
                    _RECHECK_TICK_BUDGET_S,
                )
                break
            reached += 1
            # A side that failed to close and is now OTM-safe again no longer
            # needs its cooldown — clearing it here (rather than only on a
            # future successful close) means a side that drifts back at-risk
            # WITHIN the 90s window is re-attempted immediately instead of
            # staying silently unprotected until the cooldown expires.
            can_skip = {s: self._eod_flatten_can_skip_side(entry, s) for s in ("call", "put")}
            for s, safe in can_skip.items():
                if safe:
                    self._eod_recheck_clear_failed(entry, s)
            skip_sides = {
                s for s in ("call", "put")
                if can_skip[s] or self._eod_recheck_in_cooldown(entry, s)
            }
            # Only a genuinely alive short is a real target — a put-only
            # entry's call side (say) is never live, so it must never be
            # mistaken for an attempted-and-failed close below.
            live_sides = {s for s in ("call", "put") if self._eod_side_is_live_short(entry, s)}
            targeted_sides = {s for s in ("call", "put") if s not in skip_sides} & live_sides
            if not targeted_sides:
                continue

            call_expired_before = entry.call_side_expired
            put_expired_before = entry.put_side_expired
            c, f, d = self._close_entry_early(entry, skip_sides=skip_sides)
            if not (c or f):
                continue  # nothing actually happened this tick — stay silent

            legs_closed += c
            legs_failed += f
            if d:
                self._spawn_async_early_close_fill_correction(d)
            if not getattr(entry, "close_reason", ""):
                entry.close_reason = "EOD_FLATTEN"

            for side_name, was_expired in (
                ("call", call_expired_before), ("put", put_expired_before)
            ):
                if side_name not in targeted_sides:
                    continue
                if getattr(entry, f"{side_name}_side_expired", False):
                    if not was_expired:
                        self._eod_flatten_dry_run_correct(entry, side_name)
                        self._eod_recheck_clear_failed(entry, side_name)
                        logger.warning(
                            "MKT-047-RECHECK: E#%s %s side drifted back within "
                            "%.0fpt cushion after the primary flatten — late "
                            "force-closed at %s ET",
                            entry.entry_number, side_name,
                            self.eod_flatten_skip_otm_pts, now.strftime("%H:%M:%S"),
                        )
                else:
                    self._eod_recheck_mark_failed(entry, side_name)
                    logger.error(
                        "MKT-047-RECHECK: E#%s %s side close FAILED — will retry "
                        "in %.0fs (side remains live-monitored)",
                        entry.entry_number, side_name,
                        self._EOD_RECHECK_FAILED_COOLDOWN_S,
                    )

        # Persist the rotation point regardless of whether anything closed
        # this tick — this is what gives a later entry its fair turn at the
        # FRONT of the next tick's order once an earlier entry has occupied
        # a full tick's budget. Unchanged (== start_idx) when every entry
        # was reached this tick.
        if n_entries:
            self._eod_recheck_next_start_idx = (start_idx + reached) % n_entries

        if not (legs_closed or legs_failed):
            return None

        # Unregister fully-closed sides (mirror the primary flatten's Phase 3).
        for entry in self.daily_state.entries:
            for side, legs in (("call", ["short_call", "long_call"]),
                               ("put", ["short_put", "long_put"])):
                if (getattr(entry, f"{side}_side_expired", False)
                        or getattr(entry, f"{side}_side_stopped", False)
                        or getattr(entry, f"{side}_side_skipped", False)):
                    for leg in legs:
                        pid = getattr(entry, f"{leg}_position_id", None)
                        if pid:
                            try:
                                self.registry.unregister(pid)
                            except Exception:
                                pass
                            setattr(entry, f"{leg}_position_id", None)
                            setattr(entry, f"{leg}_uic", 0)

        self._save_state_to_disk()
        try:
            self.alert_service.send_alert(
                alert_type=AlertType.POSITION_CLOSED,
                title="MKT-047-RECHECK: late EOD flatten",
                message=(
                    f"Late force-close at {now.strftime('%I:%M:%S %p ET')} — "
                    f"{legs_closed} leg(s) closed, {legs_failed} failed. A side "
                    f"left riding at the 15:50 check drifted back within the "
                    f"{self.eod_flatten_skip_otm_pts:.0f}pt cushion."
                ),
                priority=AlertPriority.HIGH if legs_failed else AlertPriority.MEDIUM,
                contracts=self.contracts_per_entry,
            )
        except Exception as e:
            logger.error(f"MKT-047-RECHECK: Alert failed: {e}")

        return (
            f"MKT-047-RECHECK: late flatten at {now.strftime('%I:%M:%S %p ET')} "
            f"| {legs_closed} legs closed, {legs_failed} failed"
        )

    def _execute_eod_flatten(self, *, cutoff_label: str, is_fomc: bool) -> str:
        """MKT-047: force-close ALL open legs as a pre-expiry SAFETY flatten,
        reusing the MKT-018 leg-closer (which books real fill-based P&L, honors
        the B2 naked-short guard + Fix #81 worthless-long skip). Unlike MKT-018
        this is NOT profit-gated — it can realize a loss; the point is to exit
        while the position is still CLOSABLE. Does NOT force DAILY_COMPLETE /
        settlement-complete: any leg that fails to close stays active and is
        handled by the normal stop monitoring (now with MARKET escalation) or
        natural expiry; settlement skips the sides we already marked expired."""
        now = get_us_market_time()
        self._eod_flatten_done = True  # one-shot: don't re-flatten (avoid spam)

        logger.warning("=" * 60)
        logger.warning(
            f"MKT-047: EOD SAFETY FLATTEN at {now:%H:%M:%S} ET "
            f"(cutoff {cutoff_label}{', FOMC' if is_fomc else ''}) — "
            f"force-closing {len(self.daily_state.active_entries)} open entr(ies) "
            f"before the un-closable final-minutes window"
        )
        logger.warning("=" * 60)

        legs_closed = legs_failed = entries_closed = entries_skipped_otm = 0
        sides_skipped_otm = 0
        deferred_legs: list = []
        for entry in list(self.daily_state.active_entries):
            # OTM-skip: a comfortably-OTM entry cash-settles worthless for free —
            # don't pay to close it in the un-closable window (it reverts to the
            # normal ride-to-expiry + settlement path, exactly as before MKT-047).
            if self._eod_flatten_can_skip(entry):
                entries_skipped_otm += 1
                logger.info(
                    "  MKT-047: SKIP flatten of E#%s — every alive short >= %.0fpt OTM "
                    "(cash-settles worthless; saves the close cost). Rides to expiry.",
                    entry.entry_number, self.eod_flatten_skip_otm_pts,
                )
                continue
            # Per-SIDE OTM-skip (2026-07-06): the whole-entry gate above is False, so
            # at least one side is at-risk — but the SIBLING side may be comfortably
            # OTM. Leave any such side to ride to free worthless expiry instead of
            # dragging it into the flatten (the per-entry gate used to buy back C's
            # 72-77pt-OTM puts just because the calls were ~18pt OTM: ~$215 given back).
            skip_sides = {s for s in ("call", "put")
                          if self._eod_flatten_can_skip_side(entry, s)}
            if skip_sides:
                sides_skipped_otm += len(skip_sides)
                logger.info(
                    "  MKT-047: PARTIAL flatten of E#%s — %s side >= %.0fpt OTM rides "
                    "to worthless expiry; closing only the at-risk side(s).",
                    entry.entry_number, "+".join(sorted(skip_sides)),
                    self.eod_flatten_skip_otm_pts,
                )
            call_expired_before = entry.call_side_expired
            put_expired_before = entry.put_side_expired
            c, f, d = self._close_entry_early(entry, skip_sides=skip_sides)
            legs_closed += c
            legs_failed += f
            deferred_legs.extend(d)
            # 2026-08-20: dry-run cost correction — see _eod_flatten_dry_run_correct.
            if entry.call_side_expired and not call_expired_before:
                self._eod_flatten_dry_run_correct(entry, "call")
            if entry.put_side_expired and not put_expired_before:
                self._eod_flatten_dry_run_correct(entry, "put")
            if c or f:
                entries_closed += 1
                # Dashboard (2026-06-25): tag the EOD-flatten close so the UI
                # renders it as "flattened", NOT a spurious "expired" (the
                # early-close reuses *_side_expired) or a red stop dot. Don't
                # overwrite a real close reason already set by TP/breach.
                if not getattr(entry, "close_reason", ""):
                    entry.close_reason = "EOD_FLATTEN"

        if deferred_legs:
            self._spawn_async_early_close_fill_correction(deferred_legs)

        # Unregister fully-closed sides (mirror MKT-018 Phase 3); a side that
        # FAILED to close keeps its uic so it stays trackable to expiry.
        for entry in self.daily_state.entries:
            for side, legs in (("call", ["short_call", "long_call"]),
                               ("put", ["short_put", "long_put"])):
                if (getattr(entry, f"{side}_side_expired", False)
                        or getattr(entry, f"{side}_side_stopped", False)
                        or getattr(entry, f"{side}_side_skipped", False)):
                    for leg in legs:
                        pid = getattr(entry, f"{leg}_position_id", None)
                        if pid:
                            try:
                                self.registry.unregister(pid)
                            except Exception:
                                pass
                            setattr(entry, f"{leg}_position_id", None)
                            setattr(entry, f"{leg}_uic", 0)

        final_net_pnl = self.daily_state.total_realized_pnl - self.daily_state.total_commission
        self._save_state_to_disk()

        # Alert ONLY when the flatten actually closed (or failed) a leg. When every
        # entry was skipped (all shorts >= cushion OTM → ride to free worthless
        # expiry), NOTHING happened and an email is pure noise ("0 entr(ies)
        # closed"); the EOD FLATTEN COMPLETE log line below still records the skip.
        # And do NOT put a day-P&L in this ACTION alert: at 15:50, pre-settlement,
        # it is just the commission paid and reads as a phantom loss (variant C
        # 07-07: "0 closed | Net P&L $-64.40" while the real OTM-settled day was
        # ~+$566). The real number is the DAILY_SUMMARY alert, after settlement.
        if entries_closed or legs_failed:
            try:
                _msg = (
                    f"Force-closed {entries_closed} open 0DTE entr(ies) "
                    f"({legs_closed} legs) at {now.strftime('%I:%M %p ET')} "
                    f"(cutoff {cutoff_label}{', FOMC' if is_fomc else ''}) — pre-expiry safety."
                )
                if legs_failed:
                    _msg += f"\n⚠ {legs_failed} leg(s) FAILED to close — check the position."
                self.alert_service.send_alert(
                    alert_type=AlertType.POSITION_CLOSED,
                    title=f"MKT-047 EOD Flatten: {entries_closed} entr(ies) closed",
                    message=_msg,
                    priority=AlertPriority.HIGH if legs_failed else AlertPriority.MEDIUM,
                    contracts=self.contracts_per_entry,
                )
            except Exception as e:
                logger.error(f"MKT-047: Alert failed: {e}")

        _skip_pts = getattr(self, "eod_flatten_skip_otm_pts", 20.0)
        logger.warning(
            f"MKT-047: EOD FLATTEN COMPLETE | {entries_closed} entries, "
            f"{legs_closed} legs closed, {legs_failed} failed | "
            f"{entries_skipped_otm} entries + {sides_skipped_otm} side(s) skipped "
            f"(>= {_skip_pts:.0f}pt OTM, ride to worthless expiry) | "
            f"Net P&L: ${final_net_pnl:.2f}"
        )
        return (
            f"MKT-047 EOD FLATTEN: {entries_closed} entr(ies) closed at "
            f"{now.strftime('%I:%M %p ET')} | {legs_closed} legs, "
            f"{legs_failed} failed | Net P&L: ${final_net_pnl:.2f}"
        )

    def _book_early_close_side_pnl(self, entry, side_name: str, credit: float,
                                   side_close_cost: float) -> None:
        """Book ONE early-closed side's realized P&L (Brandon TP / GEX-breach /
        MKT-018) into ``total_realized_pnl``. Net for the side = credit −
        side_close_cost, for ANY credit sign.

        2026-06-09 fix (10-agent verification): the old ``credit > 0`` gate
        silently DROPPED a NEGATIVE-credit side — a spread sold at a net DEBIT,
        e.g. a down-day legged call spread whose long cost more than the short
        collected (E#1 today: call_spread_credit = −$385) — from
        total_realized_pnl, OVERSTATING the day's P&L by the omitted loss
        ($525 today). The DB recorder (`_record_stop_to_db`) always booked it
        unconditionally, so the DB + broker were correct and only the in-memory
        realized total drifted. Book every closed side regardless of sign.
        """
        if side_close_cost != 0:
            # side_close_cost is positive when we spent more buying back the
            # short than we received selling the long (net outflow to close).
            self._book_realized_pnl(credit - side_close_cost, entry)
            logger.info(
                f"  Entry #{entry.entry_number} {side_name} side early-closed: "
                f"credit=${credit:.2f}, close_cost=${side_close_cost:.2f}, "
                f"net=${credit - side_close_cost:.2f}"
            )
        else:
            # No close fill yet — book the credit (any sign); the deferred fill
            # lookup corrects the close cost later.
            self._book_realized_pnl(credit, entry)
            logger.info(
                f"  Entry #{entry.entry_number} {side_name} side early-closed: "
                f"credit=${credit:.2f} (fill prices deferred)"
            )

    def _eod_flatten_dry_run_correct(self, entry, side_name: str) -> None:
        """2026-08-20 (execution audit finding, variants A/C): in DRY-RUN,
        ``_close_position_with_retry`` (SAFETY-DRY-04) never produces a
        simulated fill price for an early close, so ``side_close_cost`` stays
        0 and ``_book_early_close_side_pnl`` books the FULL credit as if the
        side closed for free — silently overstating dry-run P&L by the real
        cost that would have been paid to buy back the short. Real incident:
        variant A's day flipped from a reported +$24.85 to a true ~-$40/-$55;
        variant C overstated by ~$490 (+$619.50 reported vs ~+$129.50 true).
        Brandon's own TP/GEX-breach handlers already correct for this exact
        gap (brandon/strategy.py's TP handler, ~1174-1199) by falling back to
        the pre-close spread-value MARK; MKT-047's EOD-flatten never got the
        same correction since it shares ``_close_entry_early`` ->
        ``_book_early_close_side_pnl`` with MKT-018 but has no per-caller
        override. Mirrors that exact pattern.

        Call ONLY once per side, immediately after confirming THIS call just
        transitioned that side from open to closed (compare ``*_side_expired``
        before/after ``_close_entry_early`` — see call sites) — calling it on
        an already-corrected side would double-subtract the estimated cost.
        No-ops outside dry-run, and no-ops if a real fill cost is already
        known (``actual_*_stop_debit`` already set) or no live mark exists.

        KNOWN GAP (inherited from Brandon's pre-existing TP/breach correction
        pattern, not introduced here, out of scope for this fix): the
        per-event ``trade_stops`` SQLite row for this close is written by
        ``_record_stop_to_db`` BEFORE this correction runs, so that row keeps
        the pre-correction (free-close) numbers permanently — there is no
        UPDATE path. Day-total P&L and real dry-run bookkeeping above
        (``total_realized_pnl`` via ``_book_realized_pnl``) ARE correct; only
        the individual event record in the DB is stale, which can mislead a
        per-event dashboard/agent narrative for this one row.
        """
        if not self.dry_run:
            return
        if getattr(entry, f"actual_{side_name}_stop_debit", 0):
            return  # a real fill cost is already known — nothing to correct
        close_cost = float(getattr(entry, f"{side_name}_spread_value", 0) or 0)
        if close_cost <= 0:
            return  # no usable mark — leave the credit-only booking as-is
        setattr(entry, f"actual_{side_name}_stop_debit", close_cost)
        self._book_realized_pnl(-close_cost, entry)
        logger.info(
            "  MKT-047: dry-run cost correction for Entry #%s %s side — "
            "subtracted mark-estimated close cost $%.2f (was booked as free)",
            entry.entry_number, side_name, close_cost,
        )

    def _close_entry_early(self, entry, skip_sides=None) -> Tuple[int, int, list]:
        """
        Close all open legs of an entry for MKT-018 early close / MKT-047 flatten.

        ``skip_sides`` (a set/collection of {"call", "put"}) leaves those sides
        UNTOUCHED — used by the MKT-047 per-side OTM-skip so a comfortably-OTM side
        rides to free worthless expiry while the at-risk side is flattened. A skipped
        side is NOT marked expired/closed, so it keeps its uic and stays fully stop-
        monitored + settlement-booked, exactly as before MKT-047. Default (None/empty)
        closes both sides — the MKT-018 behavior, unchanged.

        Returns: (legs_closed, legs_failed, deferred_legs)
            deferred_legs: List of (entry, side_name, leg_name, order_id, uic) for async lookup
        """
        skip_sides = skip_sides or set()
        legs_closed = 0
        legs_failed = 0
        deferred_legs = []

        sides_to_close = []

        # Check call side
        # P7-audit C1 (06-04): gate on the CONID (uic), NOT the per-leg
        # position_id. IBKR has no per-leg position id — short_call_position_id
        # is ALWAYS None on the live path — so gating on it skipped EVERY live
        # close (Brandon TP + GEX breach exit), orphaning the position while the
        # caller marked the side stopped. position_id kept as the dry-run
        # fallback (_simulate_* sets truthy DRY_* ids). Mirrors the fix already
        # in _execute_stop_loss.
        if ("call" not in skip_sides
            and not entry.call_side_stopped and not entry.call_side_expired
            and not getattr(entry, 'call_side_skipped', False)
            and (entry.short_call_uic or entry.short_call_position_id)):
            sides_to_close.append(("call", [
                ("short_call", entry.short_call_position_id, entry.short_call_uic),
                ("long_call", entry.long_call_position_id, entry.long_call_uic),
            ]))

        # Check put side
        if ("put" not in skip_sides
            and not entry.put_side_stopped and not entry.put_side_expired
            and not getattr(entry, 'put_side_skipped', False)
            and (entry.short_put_uic or entry.short_put_position_id)):
            sides_to_close.append(("put", [
                ("short_put", entry.short_put_position_id, entry.short_put_uic),
                ("long_put", entry.long_put_position_id, entry.long_put_uic),
            ]))

        for side_name, legs in sides_to_close:
            side_close_cost = 0.0
            side_legs_closed = 0
            # L-M2: leg_names ACTUALLY closed at the broker (qty→0). Worthless
            # longs skipped via Fix #81 are NOT added here — they stay open to
            # 0DTE expiry, so their uic must remain set for reconciliation.
            closed_leg_names: set = set()
            # B2 (2026-06-10): legs are ordered short-first. If the SHORT buy-back
            # fails, we must NOT then sell the long — that would leave a NAKED short
            # (unbounded risk) that the close path used to mark "expired" and drop
            # from stop monitoring. Tracking this lets us abort the long close and
            # keep the FULL defined-risk spread intact; the side stays alive and the
            # TP / breach / credit+buffer stop retries it next tick.
            short_close_failed = False

            for leg_name, pos_id, uic in legs:
                # Gate on uic OR pos_id: pos_id is always None on the live IBKR
                # path (close keys on uic via _close_position_with_retry_ib);
                # pos_id is the truthy DRY_* fallback in dry-run.
                if not (uic or pos_id):
                    continue

                # B2: short failed earlier this pass → do NOT close the long; keep
                # the hedge so we never create a naked short. Alert once per side.
                if leg_name.startswith("long") and short_close_failed:
                    logger.critical(
                        f"  B2: Entry #{entry.entry_number} {side_name} short close FAILED "
                        f"— SKIPPING the long close to preserve the hedge (no naked short). "
                        f"Side left intact + alive; will retry."
                    )
                    self._alert_short_close_failed(entry, side_name)
                    continue

                # Fix #81: Skip closing long legs with $0 bid (worthless, expire naturally)
                # Deeply OTM long legs often have no market - Saxo rejects market orders
                # with 409 Conflict and limit orders at $0.05 can also fail. These legs
                # expire worthless at 4 PM, so closing them wastes API calls for ~$0 value.
                if leg_name.startswith("long") and uic:
                    try:
                        quote = self._read_option_quote(uic)
                        bid = (quote or {}).get("bid") or 0
                        if bid <= 0:
                            logger.info(
                                f"  Fix #81: Skipping {leg_name} close for Entry #{entry.entry_number} "
                                f"(bid=${bid:.2f}, expires worthless) — avoiding 409 risk"
                            )
                            # Count as closed (it will expire worthless, no P&L impact)
                            legs_closed += 1
                            side_legs_closed += 1
                            continue
                    except Exception as e:
                        logger.warning(f"  Fix #81: Quote check failed for {leg_name}: {e}, proceeding with close")

                # v8: pass entry.contracts — MKT-018 early close of a mid-day-flipped
                # entry must still target the contracts actually open.
                success, fill_price, order_id = self._close_position_with_retry(
                    pos_id, leg_name, uic=uic, entry_number=entry.entry_number,
                    contracts=entry.contracts,
                )
                if success:
                    legs_closed += 1
                    side_legs_closed += 1
                    closed_leg_names.add(leg_name)  # L-M2: closed at broker
                    if fill_price and fill_price > 0:
                        cost = fill_price * 100 * entry.contracts
                        if leg_name.startswith("short"):
                            side_close_cost += cost  # Pay to buy back short
                        else:
                            side_close_cost -= cost  # Receive from selling long
                    else:
                        # Deferred fill lookup needed — capture UIC now before Phase 3 clears it
                        deferred_legs.append((entry, side_name, leg_name, order_id, uic))
                    # Track close commission (scaled by contracts — this entry was placed
                    # at entry.contracts, so its commission is per-leg × contracts)
                    entry.close_commission += self.commission_per_leg * entry.contracts
                    self.daily_state.total_commission += self.commission_per_leg * entry.contracts
                else:
                    legs_failed += 1
                    if leg_name.startswith("short"):
                        short_close_failed = True  # B2: abort this side's long close
                    logger.error(f"MKT-018: Failed to close {leg_name} for Entry #{entry.entry_number}")

            # Mark side as early-closed (reuse expired flag for compatibility)
            if side_legs_closed > 0:
                credit = getattr(entry, f"{side_name}_spread_credit", 0)
                setattr(entry, f"{side_name}_side_expired", True)
                entry.early_closed = True
                # L-M2: clear the uics of legs ACTUALLY closed at the broker so
                # they drop out of _expected_position_quantities. Otherwise a
                # normally-closed Brandon TP/breach side lingers in the expected
                # set and reconciliation raises a spurious POS-003 "manual
                # review" mismatch every tick (broker shows qty 0 for a leg we
                # still 'expect'). Worthless longs skipped via Fix #81 are NOT
                # in closed_leg_names, so their uic stays set (they remain open
                # at the broker until 0DTE expiry → expected == actual).
                for closed_leg in closed_leg_names:
                    setattr(entry, f"{closed_leg}_uic", None)
                # Record the actual close moment so capital-deployed
                # sweep-line and any other timing-aware metric can pick it
                # up. HYDRA stop paths set call_stop_time / put_stop_time;
                # Brandon TP / breach close paths route through here, where
                # neither of those got set — leaving capital_deployed
                # treating closed entries as still-open through EOD. Single
                # `close_time` field consolidates both shapes; first close
                # wins so we don't overwrite when the other side closes
                # later.
                if not getattr(entry, "close_time", ""):
                    entry.close_time = get_us_market_time().isoformat()

                # Persist the REAL fill-based net close cost so the dashboard's
                # actual_*_stop_debit holds the actual debit, not the pre-close
                # spread MARK. The Brandon TP path used to overwrite this field
                # with entry.*_spread_value (the trigger mark) → live cards
                # overstated a take-profit's P&L (e.g. mark $87.50 vs real $140).
                # Only when a real fill cost is known (>0); a 0 (dry-run /
                # fully-deferred) leaves the field for the Brandon mark estimate.
                if side_close_cost > 0:
                    setattr(entry, f"actual_{side_name}_stop_debit", side_close_cost)

                self._book_early_close_side_pnl(
                    entry, side_name, credit, side_close_cost
                )

                # Record this early-close (Brandon TP / GEX-breach exit / MKT-018)
                # to trade_stops with the REAL net close cost. Critical for B/C:
                # the Brandon variants bypass _execute_stop_loss (the usual recorder
                # site), so without this every live TP/breach close would write ZERO
                # rows. Passing side_close_cost (real synchronous IBKR fills, not the
                # theoretical spread_value mark) makes actual_debit + slippage_on_close
                # real; _record_stop_to_db books net_pnl = -(cost - credit), so a TP
                # is recorded as a profit and a breach close as a loss, correctly.
                # v11: tag the early-close reason so analytics can separate a
                # profitable take-profit from a real stop-loss. close_reason is
                # already set to "TP"/"BREACH" by the Brandon strategy before this.
                _early_reason = {"TP": "take_profit", "BREACH": "gex_breach"}.get(
                    getattr(entry, "close_reason", None) or "", "early_close")
                # A4 (2026-09-24): in DRY-RUN there is no fill, so
                # side_close_cost arrives as 0 and this row records
                # net_pnl = +credit — the full credit, as though the position
                # closed for free. Measured on F that day: the row said $167.50
                # where the true result was $92.50, a $75 overstatement, with
                # the correct cost sitting in quoted_mid_at_stop on the SAME row.
                #
                # The callers (Ghauri's TP, Brandon's TP/breach) already correct
                # the in-memory total by subtracting the pre-close MARK, but they
                # run AFTER this write — the documented KNOWN GAP in
                # _eod_flatten_dry_run_correct. Substitute the same mark here so
                # the row is right at write time.
                #
                # ONLY the DB row: _book_early_close_side_pnl above keeps the raw
                # side_close_cost, so each caller's own correction still applies
                # exactly once. No-op on the live seat, where a real fill makes
                # side_close_cost > 0.
                _recorded_cost = side_close_cost
                # getattr-defensive: this is the first line in this method
                # to read `dry_run`, and callers exist that never set it. An
                # unknown mode means "don't substitute" — i.e. keep today's
                # behaviour — which is the conservative direction. (Same class
                # as the 2026-09-24 _metrics_epoch_date attribute read.)
                if getattr(self, "dry_run", False) and not side_close_cost:
                    _mark = getattr(entry, f"{side_name}_spread_value", 0.0) or 0.0
                    if _mark > 0:
                        _recorded_cost = float(_mark)
                self._record_stop_to_db(
                    entry, side_name,
                    getattr(entry, f"{side_name}_side_stop", None) or 0.0,
                    _recorded_cost,
                    exit_reason=_early_reason,
                )

            # Mark entry complete if all sides now done
            call_done = entry.call_side_stopped or entry.call_side_expired or getattr(entry, 'call_side_skipped', False)
            put_done = entry.put_side_stopped or entry.put_side_expired or getattr(entry, 'put_side_skipped', False)
            if getattr(entry, 'call_only', False):
                entry.is_complete = call_done
            elif getattr(entry, 'put_only', False):
                entry.is_complete = put_done
            else:
                entry.is_complete = call_done and put_done

        return legs_closed, legs_failed, deferred_legs

    def _spawn_async_early_close_fill_correction(self, deferred_legs: list):
        """
        MKT-018: Deferred fill-price correction for early-close legs — no-op.

        On IBKR this is intentionally a no-op. IBKR closes route through
        ``place_and_wait_for_fill``, which polls to a terminal state and
        returns the actual ``avg_fill_price`` synchronously — there is no
        activity-stream sync lag, so no deferred correction is ever
        needed. (MKT-018 early close is also disabled.)

        The method is kept (rather than removed) so the MKT-018
        ``_execute_early_close`` call site stays intact in case early
        close is ever re-enabled.
        """
        return

    # =========================================================================
    # ANTI-WHIPSAW FILTER
    # =========================================================================

    def _expected_daily_move(self) -> Optional[float]:
        """The VIX-implied one-day move in points, off the session's open.

        Computed on demand rather than read back from a `_last_expected_move`
        attribute. That attribute is what `trade_entries.expected_move` used
        to read, and **nothing ever assigned it** — so the column wrote NULL
        on all 315 rows while the whipsaw filter computed the very same
        quantity a few lines away and discarded it. An on-demand read has no
        ordering dependency on a side effect having already happened, which is
        the failure mode that produced the NULLs.

        Returns None when the inputs are not yet known, so "not computable"
        stays distinguishable from "computed, and small".
        """
        md = getattr(self, "market_data", None)
        if md is None:
            return None
        spx_open = getattr(md, "spx_open", None)
        vix_open = getattr(md, "vix_open", None)
        if not spx_open or spx_open <= 0 or not vix_open or vix_open <= 0:
            return None
        return spx_open * (vix_open / 100) / (252 ** 0.5)

    def _check_whipsaw_filter(self) -> Optional[str]:
        """
        Anti-whipsaw: skip entry if SPX intraday range (high - low) exceeds
        whipsaw_range_skip_mult × expected daily move.

        Expected daily move = SPX_open × VIX_open / 100 / sqrt(252)

        Returns skip reason string if should skip, None if OK to enter.
        """
        if self.whipsaw_range_skip_mult is None:
            return None

        vix_open = self.market_data.vix_open
        spx_high = self.market_data.spx_high
        spx_low = self.market_data.spx_low

        expected_move = self._expected_daily_move()
        if expected_move is None:
            return None  # No data, don't block

        if spx_low == float('inf') or spx_low <= 0 or spx_high <= 0:
            return None  # No range data yet
        intraday_range = spx_high - spx_low
        threshold = self.whipsaw_range_skip_mult * expected_move

        if intraday_range > threshold:
            reason = (
                f"whipsaw_filter (range={intraday_range:.0f}pt > "
                f"{self.whipsaw_range_skip_mult}×EM={threshold:.0f}pt, "
                f"VIX={vix_open:.1f})"
            )
            logger.warning(f"Anti-whipsaw: SKIPPING entry — {reason}")
            return reason

        return None

    # =========================================================================
    # DIRECTIONAL PIVOT (directional_pivot, introduced 2026-05-01)
    #
    # Pre-entry defer gate + continuous breach monitor. When SPX moves >=
    # threshold from session open, base entries (E#1, E#2) are either deferred
    # (if not yet placed) or actively closed (if already open). The conditional
    # E#3 at 14:00 (Upday-035 / Downday-035) is unaffected — it evaluates
    # SPX-vs-open at 14:00 independently of pivot history.
    # =========================================================================

    def _check_directional_breach(self) -> Optional[str]:
        """Return the direction of the breach, or None if within band.

        Returns:
            "up"   if SPX >= +threshold from session open
            "down" if SPX <= -threshold from session open
            None   if within +/-threshold band (or no data available)

        Uses self.market_data.spx_open as the reference. After the 2026-05-01
        fix to anchor spx_open to >= 9:30 ET, this is the actual regular-session
        open. Returns None pre-market (when spx_open is still 0.0) to avoid
        firing on stale or pre-market data.
        """
        if not self.directional_pivot_enabled:
            return None
        spx_ref = self.market_data.spx_open
        if not spx_ref or spx_ref <= 0:
            return None
        current = self.current_price
        if current <= 0:
            return None
        change = (current - spx_ref) / spx_ref
        if change >= self.directional_pivot_threshold_pct:
            return "up"
        if change <= -self.directional_pivot_threshold_pct:
            return "down"
        return None

    def _apply_directional_pivot_pre_entry_gate(self, entry_num: int) -> Optional[str]:
        """Pre-entry breach gate with defer-and-watch behavior.

        Returns:
            None: proceed with entry placement
            "deferred": entry is being deferred; caller should NOT increment
                ``_next_entry_index`` and should re-check on the next
                heartbeat cycle (within the extended entry window honored by
                ``_is_entry_time``).
            "skipped:<reason>": entry should be permanently skipped this slot;
                caller should increment counters + ``_next_entry_index``.

        Idempotent re-entry semantics:
          - First call when breach active: sets defer_record, returns "deferred".
          - Subsequent calls before deadline + breach still active: returns
            "deferred" without re-creating the record.
          - Subsequent calls before deadline + breach cleared: clears the
            defer record and returns None (caller proceeds to place the entry).
          - Calls after deadline expires: returns "skipped:directional_bias_defer_timeout".

        If the continuous monitor has already fired (`directional_pivot_fired`),
        all remaining base entries cascade-skip immediately — no point placing
        an entry that would be closed on the next heartbeat anyway.
        """
        if not self.directional_pivot_enabled:
            return None

        # CONDITIONAL E#3 EXEMPTION (2026-05-01 fix): the pivot pre-entry gate
        # applies ONLY to base entries (E#1, E#2). The conditional E#3 at 14:00
        # has its own trigger logic (Upday-035 / Downday-035 evaluating
        # SPX-vs-open AT 14:00) that is INDEPENDENT of pivot history. If we
        # gated conditional E#3 on `directional_pivot_fired`, then on any
        # directional day where the pivot fires earlier in the day, the
        # conditional E#3 would be incorrectly cascade-skipped — exactly the
        # opposite of the strategy's intent. So bail out of the gate for
        # conditional entries and let the standard conditional-trigger path
        # in _initiate_entry / _handle_conditional_entry decide.
        if self._is_conditional_entry(entry_num):
            return None

        # Cascade: pivot already fired today → don't even start a new BASE entry.
        # Conditional entries are exempted above; this cascade applies to the
        # remaining base entries (E#1, E#2) only.
        if self.daily_state.directional_pivot_fired:
            return f"skipped:pivot_already_fired_today_{self.daily_state.directional_pivot_direction}"

        entry_idx = entry_num - 1  # _next_entry_index is 0-based
        defer_record = self.daily_state.deferred_entries.get(entry_idx)
        now = get_us_market_time()
        breach = self._check_directional_breach()

        # No defer record yet: this is the first attempt
        if defer_record is None:
            if breach is None:
                return None  # No breach, proceed normally
            # First time deferring — record + return "deferred"
            deadline = now + timedelta(minutes=self.directional_pivot_defer_minutes)
            self.daily_state.deferred_entries[entry_idx] = {
                "deferred_at": now.isoformat(),
                "deadline": deadline.isoformat(),
                "direction": breach,
            }
            logger.info(
                f"DIRECTIONAL_PIVOT: Entry #{entry_num} DEFERRED at "
                f"{now.strftime('%H:%M:%S')} — SPX {breach}-breach detected "
                f"(deadline {deadline.strftime('%H:%M:%S')}, "
                f"{self.directional_pivot_defer_minutes}min window)"
            )
            # LOW-priority informational Telegram so the user can see deferrals
            # in real time. Failure here is non-fatal — defer logic is in state.
            try:
                if getattr(self, "alert_service", None):
                    self.alert_service.send_alert(
                        alert_type=AlertType.ENTRY_SKIPPED,
                        title=f"Entry #{entry_num} Deferred (directional bias)",
                        message=(
                            f"SPX {breach}-breach detected at {now.strftime('%H:%M:%S')} ET. "
                            f"Watching for band re-entry until {deadline.strftime('%H:%M:%S')} "
                            f"({self.directional_pivot_defer_minutes}min window). Entry will "
                            f"place if SPX returns inside +/-{self.directional_pivot_threshold_pct*100:.2f}% "
                            f"from open before deadline."
                        ),
                        priority=AlertPriority.LOW,
                        contracts=getattr(self, "contracts_per_entry", 1),
                    )
            except Exception as e:
                logger.warning(f"Defer alert send failed (non-fatal): {e}")
            return "deferred"

        # Already have a defer record — check deadline first
        deadline_dt = datetime.fromisoformat(defer_record["deadline"])
        # iso strings drop tz info if naive; market time is tz-aware. Normalize.
        if deadline_dt.tzinfo is None and now.tzinfo is not None:
            deadline_dt = deadline_dt.replace(tzinfo=now.tzinfo)

        if now >= deadline_dt:
            # Window expired — permanent skip. Clear the defer record.
            del self.daily_state.deferred_entries[entry_idx]
            logger.info(
                f"DIRECTIONAL_PIVOT: Entry #{entry_num} SKIPPED after defer "
                f"timeout ({self.directional_pivot_defer_minutes}min window expired, "
                f"breach was {defer_record.get('direction')})"
            )
            return "skipped:directional_bias_defer_timeout"

        # Still within window — check if breach has cleared
        if breach is None:
            # Band re-entered → place the entry NOW
            del self.daily_state.deferred_entries[entry_idx]
            elapsed = (now - datetime.fromisoformat(defer_record["deferred_at"]).replace(
                tzinfo=now.tzinfo if now.tzinfo else None
            )).total_seconds() / 60
            logger.info(
                f"DIRECTIONAL_PIVOT: Entry #{entry_num} band re-entered after "
                f"{elapsed:.1f}min defer (breach was {defer_record.get('direction')}); "
                f"placing now"
            )
            return None  # proceed with placement

        # Breach still active and within window — keep waiting
        remaining = (deadline_dt - now).total_seconds() / 60
        logger.debug(
            f"DIRECTIONAL_PIVOT: Entry #{entry_num} still deferred — "
            f"{remaining:.1f}min remaining, breach={breach}"
        )
        return "deferred"

    def _check_directional_pivot_continuous(self) -> Optional[str]:
        """Continuous breach monitor — closes any open base entries on breach.

        Called from the main loop's heartbeat. Idempotent: once fired today,
        won't re-fire. Skip-cascades any pending deferred entries (they would
        have been closed on the next heartbeat anyway, so save the round-trip).

        Returns the breach direction ("up"/"down") if it fired, else None.
        Conditional E#3 (14:00) is NOT a base entry and is unaffected.
        """
        if not self.directional_pivot_enabled:
            return None
        if self.daily_state.directional_pivot_fired:
            return None  # already fired today (idempotent)

        breach = self._check_directional_breach()
        if breach is None:
            return None

        now = get_us_market_time()
        # Mark fired BEFORE the close loop so re-entrant heartbeat ticks during
        # close fills don't re-evaluate.
        self.daily_state.directional_pivot_fired = True
        self.daily_state.directional_pivot_direction = breach
        self.daily_state.directional_pivot_fired_at = now.isoformat()

        # Identify open BASE entries (not conditional E#3+). _is_conditional_entry
        # is parent-class helper that checks entry_num > self._base_entry_count.
        open_base_entries = [
            e for e in self.daily_state.entries
            if not self._is_conditional_entry(e.entry_number)
            and any([
                getattr(e, "short_call_position_id", None),
                getattr(e, "long_call_position_id", None),
                getattr(e, "short_put_position_id", None),
                getattr(e, "long_put_position_id", None),
            ])
        ]

        logger.info(
            f"DIRECTIONAL_PIVOT FIRED at {now.strftime('%H:%M:%S')} — "
            f"SPX {breach}-breach (>={self.directional_pivot_threshold_pct*100:.2f}%); "
            f"closing {len(open_base_entries)} open base entries via "
            f"close_mode={self.directional_pivot_close_mode}"
        )

        for entry in open_base_entries:
            try:
                self._close_entry_via_pivot(entry, direction=breach)
            except Exception as e:
                logger.error(f"DIRECTIONAL_PIVOT close failed for Entry #{entry.entry_number}: {e}")

        # Cascade-skip any deferred (not-yet-placed) base entries
        if self.daily_state.deferred_entries:
            cascade_count = len(self.daily_state.deferred_entries)
            for idx in list(self.daily_state.deferred_entries.keys()):
                self.daily_state.entries_skipped += 1
            self.daily_state.deferred_entries.clear()
            logger.info(
                f"DIRECTIONAL_PIVOT: cascade-skipped {cascade_count} pending deferred entries"
            )

        # One-shot Telegram alert summarizing the pivot fire
        try:
            if getattr(self, "alert_service", None):
                self.alert_service.send_alert(
                    alert_type=AlertType.POSITION_CLOSED,
                    title=f"Directional Pivot Fired ({breach.upper()}-breach)",
                    message=(
                        f"SPX moved {breach} >= {self.directional_pivot_threshold_pct*100:.2f}% "
                        f"from session open. Closing {len(open_base_entries)} open base entries "
                        f"({self.directional_pivot_close_mode}). Conditional E#3 at 14:00 "
                        f"will fire if breach is sustained."
                    ),
                    priority=AlertPriority.MEDIUM,
                    contracts=getattr(self, "contracts_per_entry", 1),
                )
        except Exception as e:
            logger.warning(f"DIRECTIONAL_PIVOT alert send failed (non-fatal): {e}")

        return breach

    def _close_entry_via_pivot(self, entry, direction: str) -> None:
        """Close one entry due to the directional pivot trigger.

        ``direction``: "up" (call side faces the move) or "down" (put side).
        ``self.directional_pivot_close_mode``:
          - "stressed_only": close only the side facing the move
          - "both_sides":    close all 4 legs of the IC

        Stop-already-fired interaction (Option 1 precedence): if a side has
        already been stopped before pivot fires, this method skips that side.
        For "both_sides" with one side stopped, only the surviving side closes
        — net effect equivalent to "stressed_only" on the unstopped side.

        In dry-run mode, ``_close_position_with_retry`` is gated by
        SAFETY-DRY-04 and short-circuits without sending Saxo orders. The
        bookkeeping (set *_pivot_closed flag, update realized P&L) still runs.
        """
        sides_to_close = []
        if self.directional_pivot_close_mode == "stressed_only":
            sides_to_close = ["call"] if direction == "up" else ["put"]
        else:  # "both_sides"
            sides_to_close = ["call", "put"]

        for side in sides_to_close:
            already_done_attr = f"{side}_side_stopped"
            already_pivot_attr = f"{side}_side_pivot_closed"
            if getattr(entry, already_done_attr, False) or getattr(entry, already_pivot_attr, False):
                logger.info(
                    f"DIRECTIONAL_PIVOT: Entry #{entry.entry_number} {side} side "
                    f"already closed (stopped or prior pivot) — skipping"
                )
                continue
            self._execute_pivot_side_close(entry, side)

    def _execute_pivot_side_close(self, entry, side: str) -> None:
        """Close one side of an entry (both legs of that vertical spread).

        Uses the existing _close_position_with_retry path which handles dry-run
        gating, retries, fill-price reconciliation, registry unregistration,
        and commission tracking. After both legs close, marks the entry's
        ``{side}_side_pivot_closed`` flag and books realized P&L from
        actual close cost minus that side's credit.
        """
        # Map side → leg attributes
        if side == "call":
            short_pid = entry.short_call_position_id
            long_pid = entry.long_call_position_id
            short_uic = getattr(entry, "short_call_uic", None)
            long_uic = getattr(entry, "long_call_uic", None)
            credit_attr = "call_spread_credit"
            stop_time_attr = "call_stop_time"
            flag_attr = "call_side_pivot_closed"
        else:
            short_pid = entry.short_put_position_id
            long_pid = entry.long_put_position_id
            short_uic = getattr(entry, "short_put_uic", None)
            long_uic = getattr(entry, "long_put_uic", None)
            credit_attr = "put_spread_credit"
            stop_time_attr = "put_stop_time"
            flag_attr = "put_side_pivot_closed"

        credit_received = getattr(entry, credit_attr, 0) or 0
        contracts = entry.contracts

        # Close short leg first (the high-premium side; long leg may be
        # essentially worthless on the unstressed side or only modestly valued
        # on the stressed side. Close-short-then-long matches the existing
        # MKT-025 short-only stop pattern). Signature matches all other
        # call sites in HYDRA: positional (position_id, leg_name) + keyword
        # uic/entry_number/contracts. Returns (success, fill_price, order_id).
        actual_close_cost = 0.0  # accumulator for short_cost - long_revenue
        legs_closed = 0

        # Gate on the CONID (uic), not position_id: pos_id is always None on
        # the live IBKR path, so `if short_pid:` closed nothing live (06-04
        # audit, same C1 class as _close_entry_early). pos_id kept as dry-run
        # fallback; _close_position_with_retry keys on uic.
        if short_uic or short_pid:
            ok, fill, _ = self._close_position_with_retry(
                short_pid,
                f"E#{entry.entry_number} {side} short (pivot)",
                uic=short_uic,
                entry_number=entry.entry_number,
                contracts=contracts,
            )
            if ok:
                legs_closed += 1
                if fill is not None:
                    actual_close_cost += fill * 100 * contracts

        if long_uic or long_pid:
            ok, fill, _ = self._close_position_with_retry(
                long_pid,
                f"E#{entry.entry_number} {side} long (pivot)",
                uic=long_uic,
                entry_number=entry.entry_number,
                contracts=contracts,
            )
            if ok:
                legs_closed += 1
                if fill is not None:
                    actual_close_cost -= fill * 100 * contracts  # selling long → revenue offsets debit

        # Bookkeeping: set flag, log, update realized P&L
        setattr(entry, flag_attr, True)
        setattr(entry, stop_time_attr, get_us_market_time().isoformat())

        # Realized P&L on this side: close_cost - credit_received (negative = loss)
        # In dry-run, fills are None (SAFETY-DRY-04), so actual_close_cost stays 0
        # and realized loss can't be computed precisely. Fall back to a flat
        # "estimated as full credit + buffer" loss for dry-run bookkeeping.
        if self.dry_run and actual_close_cost == 0:
            # Estimate realized loss as credit + buffer (worst-case stop-equivalent)
            buffer = (self.call_stop_buffer if side == "call" else self.put_stop_buffer) * contracts
            realized_loss = -buffer  # net P&L = credit kept - close_cost; estimated as -buffer
            self._book_realized_pnl(credit_received - (credit_received + buffer), entry)
        else:
            realized_loss = credit_received - actual_close_cost
            self._book_realized_pnl(realized_loss, entry)

        # Commission: 2 legs × commission_per_leg × contracts
        commission_added = 2 * self.commission_per_leg * contracts
        self.daily_state.total_commission += commission_added

        logger.info(
            f"DIRECTIONAL_PIVOT closed E#{entry.entry_number} {side} side: "
            f"{legs_closed}/2 legs, credit=${credit_received:.2f}, "
            f"close_cost=${actual_close_cost:.2f}, "
            f"realized_pnl_delta=${(realized_loss if not (self.dry_run and actual_close_cost == 0) else -buffer):.2f}, "
            f"commission=+${commission_added:.2f}"
        )

    # MKT-035: DOWN DAY FILTER
    # =========================================================================

    def _call_only_stop_label(self, override: str) -> str:
        """Return human-readable stop formula label for call-only Telegram alerts."""
        # All call-only types use unified formula: call + theo put + buffer
        return f"call + ${self.downday_theoretical_put_credit / 100:.2f} theo put"

    def _check_downday_filter(self) -> bool:
        """
        MKT-035: Check if SPX is down more than threshold from today's open.

        Returns True if call-only should be used (bearish day detected).
        Uses market_data.spx_open as the reference price — a down day means
        SPX has dropped below where it opened, not below an intraday high.
        """
        if not self.downday_callonly_enabled:
            return False

        # Use open price as reference
        spx_ref = self.market_data.spx_open
        ref_label = "open"
        if not spx_ref or spx_ref <= 0:
            logger.warning("MKT-035: No SPX open price available, skipping down-day check")
            return False

        current = self.current_price
        if current <= 0:
            return False

        change_pct = (current - spx_ref) / spx_ref
        threshold = -self.downday_threshold_pct

        is_down = change_pct < threshold
        triggered = "TRIGGERED → call-only" if is_down else "not triggered"
        logger.info(
            f"MKT-035: SPX {change_pct * 100:+.2f}% from {ref_label} "
            f"({current:.1f} vs {spx_ref:.1f}), threshold {threshold * 100:.1f}% — {triggered}"
        )
        return is_down

    def _is_conditional_entry(self, entry_num: int) -> bool:
        """Check if this entry number is a conditional slot (downday OR upday)."""
        return entry_num > self._base_entry_count

    def _is_downday_conditional_entry(self, entry_num: int) -> bool:
        """Check if this entry's time slot is enabled for downday call-only (MKT-035)."""
        if entry_num < 1 or entry_num > len(self.entry_times):
            return False
        return self.entry_times[entry_num - 1] in self._conditional_downday_times_set

    def _is_upday_conditional_entry(self, entry_num: int) -> bool:
        """Check if this entry's time slot is enabled for upday put-only."""
        if entry_num < 1 or entry_num > len(self.entry_times):
            return False
        return self.entry_times[entry_num - 1] in self._conditional_upday_times_set

    def _check_upday_filter(self) -> bool:
        """
        Check if SPX is up more than upday_threshold_pct from today's open.

        Returns True if put-only should be used (bullish day detected).
        Reference is always session open (upday_reference="open" or "low" both
        use spx_open — intraday low tracking not yet implemented in live bot).
        """
        if not self.upday_putonly_enabled:
            return False

        spx_ref = self.market_data.spx_open
        if not spx_ref or spx_ref <= 0:
            logger.warning("Upday-035: No SPX open price available, skipping up-day check")
            return False

        current = self.current_price
        if current <= 0:
            return False

        change_pct = (current - spx_ref) / spx_ref
        is_up = change_pct > self.upday_threshold_pct

        triggered = "TRIGGERED → put-only" if is_up else "not triggered"
        logger.info(
            f"Upday-035: SPX {change_pct * 100:+.2f}% from open "
            f"({current:.1f} vs {spx_ref:.1f}), threshold +{self.upday_threshold_pct * 100:.2f}% — {triggered}"
        )
        return is_up

    def _check_conditional_downday_filter(self) -> bool:
        """
        Downday-035: Check if SPX is down more than conditional_downday_threshold_pct
        from today's open. Returns True if call-only should be used at the conditional
        E6/E7 slot (bearish day detected).

        Mirror of _check_upday_filter() for the down side. Uses the DEDICATED
        conditional_downday_threshold_pct (default 0.0025 = 0.25%), NOT the legacy
        downday_threshold_pct (0.003) which controls the MKT-035 heartbeat display.
        """
        if not self.downday_callonly_conditional_enabled:
            return False

        spx_ref = self.market_data.spx_open
        if not spx_ref or spx_ref <= 0:
            logger.warning("Downday-035: No SPX open price available, skipping down-day check")
            return False

        current = self.current_price
        if current <= 0:
            return False

        change_pct = (current - spx_ref) / spx_ref
        # Strict < (not <=) — mirrors Upday-035 strict > convention. Exactly at -0.25% does NOT trigger.
        is_down = change_pct < -self.conditional_downday_threshold_pct

        triggered = "TRIGGERED → call-only" if is_down else "not triggered"
        logger.info(
            f"Downday-035: SPX {change_pct * 100:+.2f}% from open "
            f"({current:.1f} vs {spx_ref:.1f}), threshold -{self.conditional_downday_threshold_pct * 100:.2f}% — {triggered}"
        )
        return is_down

    # =========================================================================
    # TREND DETECTION
    # =========================================================================

    def _get_trend_signal(self) -> TrendSignal:
        """
        Check 20/40 EMA crossover for trend direction.

        Uses SPX 1-minute bars from the IBKR chart-data API.

        Returns:
            TrendSignal indicating market direction
        """
        if not self.trend_enabled:
            return TrendSignal.NEUTRAL

        try:
            # Fetch 1-minute bars for SPX via the active broker.
            # `bars` are normalized — keys: open/high/low/close/volume/
            # timestamp_ms — broker-independent shape.
            bars = self._read_recent_bars(
                horizon_min=self.chart_horizon_minutes,
                count=self.chart_bars_count,
            )

            if not bars:
                logger.warning("Could not fetch chart data for trend detection")
                return TrendSignal.NEUTRAL

            if len(bars) < self.ema_long_period:
                logger.warning(f"Insufficient bars for EMA: {len(bars)} < {self.ema_long_period}")
                return TrendSignal.NEUTRAL

            # Extract close prices from normalized bars
            closes = []
            for bar in bars:
                close = bar.get("close") or 0
                if close > 0:
                    closes.append(close)

            if len(closes) < self.ema_long_period:
                logger.warning(f"Insufficient valid closes: {len(closes)}")
                return TrendSignal.NEUTRAL

            # Calculate EMAs
            ema_short = get_current_ema(closes, self.ema_short_period)
            ema_long = get_current_ema(closes, self.ema_long_period)

            if ema_short <= 0 or ema_long <= 0:
                logger.warning(f"Invalid EMA values: short={ema_short}, long={ema_long}")
                return TrendSignal.NEUTRAL

            # Calculate percentage difference
            diff_pct = (ema_short - ema_long) / ema_long

            # Store EMA values for heartbeat logging
            self._last_ema_short = ema_short
            self._last_ema_long = ema_long
            self._last_ema_diff_pct = diff_pct

            # MKT-031: Cache raw bars for ATR scoring (zero extra API cost)
            self._cached_chart_bars = bars
            self._cached_chart_time = get_us_market_time()

            logger.info(
                f"Trend detection: EMA{self.ema_short_period}={ema_short:.2f}, "
                f"EMA{self.ema_long_period}={ema_long:.2f}, "
                f"diff={diff_pct*100:.3f}%"
            )

            # Determine trend signal
            if diff_pct > self.ema_neutral_threshold:
                signal = TrendSignal.BULLISH
            elif diff_pct < -self.ema_neutral_threshold:
                signal = TrendSignal.BEARISH
            else:
                signal = TrendSignal.NEUTRAL

            self._current_trend = signal
            self._last_trend_check = get_us_market_time()

            logger.info(f"Trend signal: {signal.value.upper()}")
            return signal

        except Exception as e:
            logger.error(f"Error in trend detection: {e}")
            return TrendSignal.NEUTRAL

    # =========================================================================
    # MKT-011: Credit Gate for HYDRA
    # =========================================================================

    def _build_credit_gate_skip_message(
        self, nonviable_side: str, est_call: float, est_put: float,
        mkt048_veto: Optional[dict] = None,
    ) -> Tuple[str, str]:
        """Build the (skip_reason, skip_details) pair for a credit-gate SKIP.

        Extracted (2026-08-13) from _initiate_entry so this pure formatting
        logic is directly unit-testable without the full entry-orchestration
        harness. Keyed directly off `nonviable_side` — the authoritative,
        final (post-MKT-029-fallback, post-MKT-048-fillability-veto)
        determination from _check_credit_gate itself, not re-derived from the
        raw estimated numbers. Re-deriving from raw numbers alone previously
        produced a factually wrong "both spreads below minimum" message on
        one-sided-disabled skips where only one side had actually failed —
        e.g. C's 2026-08-13 Entry #2, where the put spread was genuinely
        above its own minimum.
        """
        _min_call = self.min_viable_credit_per_side / 100
        _min_put = self.min_viable_credit_put_side / 100

        # MKT-048 flips a side non-viable for UNFILLABILITY, not for a thin
        # credit, and downstream the only signal was the flipped flag. The
        # operator was therefore told "Call spread $0.05 is below our $0.05
        # minimum" — false, and self-contradictory. Live on bl entry #2,
        # 2026-10-22: mid credit $0.05 PASSED, fillable was $0.03/sh.
        if mkt048_veto and mkt048_veto.get("side") == nonviable_side:
            _side = nonviable_side
            _f = mkt048_veto.get("fillable_ps", 0.0)
            _fl = mkt048_veto.get("floor_ps", 0.0)
            _est = est_call if _side == "call" else est_put
            skip_reason = (
                f"The {_side} spread priced fine at the midpoint "
                f"(${_est / 100:.2f}) but could not actually be FILLED as a "
                f"credit: buying the long at its ask and selling the short at "
                f"its bid nets ${_f:.2f}/share, under our ${_fl:.2f} floor. "
                f"Placing it would have failed at the third leg. "
                f"Skipped (fillability, not price)."
            )
            skip_details = (
                f"• {_side.capitalize()} mid est: ${_est / 100:.2f} — passed the minimum\n"
                f"• {_side.capitalize()} FILLABLE: ${_f:.2f}/sh (floor ${_fl:.2f}/sh) — vetoed\n"
                f"• One-sided entries disabled, so the whole entry is skipped"
            )
            return (skip_reason, skip_details)

        if nonviable_side == "unresolved_conids":
            # MKT-011C. NOT a credit decision — nothing was ever priced, so
            # quoting "$0.00 vs the minimum" would assert a measurement that
            # was never taken. This is the same mistake the docstring above
            # records for the one-sided case, in a new place.
            skip_reason = (
                "Could not resolve the option contracts with the broker, so no "
                "order could be placed — the credit was never measured. "
                "Skipped (contract lookup failed)."
            )
            skip_details = (
                "• Conid resolution failed for both sides\n"
                "• No credit estimate taken (not a credit rejection)"
            )
        elif nonviable_side == "both":
            skip_reason = (
                f"Not enough premium — both spreads came in below our minimum credit. "
                f"Call spread ${est_call / 100:.2f} (need ≥ ${_min_call:.2f}), "
                f"put spread ${est_put / 100:.2f} (need ≥ ${_min_put:.2f}). "
                f"Skipped (credit gate)."
            )
            skip_details = (
                f"• Call est: ${est_call / 100:.2f} (min ${_min_call:.2f})\n"
                f"• Put est: ${est_put / 100:.2f} (min ${_min_put:.2f})"
            )
        elif nonviable_side == "call" and self.one_sided_entries_enabled:
            # MKT-032: call non-viable; put-only would otherwise be
            # offered, but VIX is too high to accept an unhedged put.
            skip_reason = (
                f"Call spread too cheap (${est_call / 100:.2f}, need ≥ ${_min_call:.2f}) and "
                f"VIX {self.current_vix:.1f} is above our {self.put_only_max_vix:.1f} ceiling for a "
                f"put-only fallback — we don't run a one-sided put in high volatility. "
                f"Skipped (credit gate + volatility filter)."
            )
            skip_details = (
                f"• Call est: ${est_call / 100:.2f} (min ${_min_call:.2f})\n"
                f"• Put est: ${est_put / 100:.2f} (min ${_min_put:.2f})\n"
                f"• VIX: {self.current_vix:.1f} (max {self.put_only_max_vix:.1f} for a put-only fallback)"
            )
        elif nonviable_side == "call":
            # One-sided entries disabled: only the call side
            # actually failed — the put side may be perfectly
            # viable, but require-both-sides skips the whole entry.
            skip_reason = (
                f"Call spread ${est_call / 100:.2f} is below our ${_min_call:.2f} minimum "
                f"(put spread ${est_put / 100:.2f} was fine) — but one-sided entries are "
                f"disabled, so a full iron condor is required. Skipped (credit gate)."
            )
            skip_details = (
                f"• Call est: ${est_call / 100:.2f} (min ${_min_call:.2f}) — NON-VIABLE\n"
                f"• Put est: ${est_put / 100:.2f} (min ${_min_put:.2f}) — viable, but one-sided entries disabled"
            )
        elif nonviable_side == "put":
            # One-sided entries disabled: only the put side failed.
            skip_reason = (
                f"Put spread ${est_put / 100:.2f} is below our ${_min_put:.2f} minimum "
                f"(call spread ${est_call / 100:.2f} was fine) — but one-sided entries are "
                f"disabled, so a full iron condor is required. Skipped (credit gate)."
            )
            skip_details = (
                f"• Call est: ${est_call / 100:.2f} (min ${_min_call:.2f}) — viable, but one-sided entries disabled\n"
                f"• Put est: ${est_put / 100:.2f} (min ${_min_put:.2f}) — NON-VIABLE"
            )
        else:
            # Defensive fallback — _check_credit_gate's only skip
            # paths set nonviable_side to "both"/"call"/"put", so
            # this should be unreachable. Never assert a specific
            # claim we can't back with the actual determination.
            skip_reason = (
                f"Credit gate rejected this entry (call ${est_call / 100:.2f}, "
                f"put ${est_put / 100:.2f}). Skipped (credit gate)."
            )
            skip_details = (
                f"• Call est: ${est_call / 100:.2f} (min ${_min_call:.2f})\n"
                f"• Put est: ${est_put / 100:.2f} (min ${_min_put:.2f})"
            )
        return skip_reason, skip_details

    def _check_credit_gate(self, entry: HydraIronCondorEntry) -> Tuple[str, bool, float, float, str]:
        """
        MKT-011 + MKT-032/MKT-039/MKT-040: Check if estimated credit is above minimum viable threshold.

        Returns viability assessment with estimated credits. When call side
        is non-viable but put side meets threshold, returns "put_only" only
        if VIX < put_only_max_vix (MKT-032). When put side is non-viable
        but call side meets threshold, returns "call_only" (MKT-040).
        At elevated VIX with no viable put, returns "skip".

        Args:
            entry: HydraIronCondorEntry with strikes calculated

        Returns:
            Tuple of (result, estimation_worked, estimated_call, estimated_put, nonviable_side):
            - result: "proceed", "put_only", "call_only", or "skip"
            - estimation_worked: True if we got valid quotes, False if estimation failed
            - estimated_call: estimated call credit in cents (0.0 if failed)
            - estimated_put: estimated put credit in cents (0.0 if failed)
            - nonviable_side: only meaningful when result=="skip" — "both", "call",
              "unresolved_conids" (MKT-011C: contracts never resolved, so nothing
              was priced and nothing could be placed), or
              "put", naming which side(s) the FINAL (post-MKT-029-fallback,
              post-MKT-048-fillability-veto) viability determination actually
              rejected. "" for every other result. Added (2026-08-13) so callers
              building a human-readable skip message never have to re-derive
              viability from the raw estimated-credit numbers, which can
              disagree with the final decision once MKT-029/MKT-048 have
              flipped a side's viability after the initial threshold check —
              re-deriving from raw numbers alone previously produced a
              factually wrong "both spreads below minimum" message on some
              one-sided-disabled skips where only one side had actually failed.
        """
        estimated_call, estimated_put = self._estimate_entry_credit(entry)

        # DATA-002b (2026-11-11): VETO on a non-real-time OPTION (OPRA) feed.
        #
        # Placed HERE, immediately after the estimate, because the estimate is
        # what reads the option quotes — so the observation behind this veto is
        # at most milliseconds old and refreshes on EVERY attempt. That is what
        # makes it self-healing: unlike a cached flag in the entry gate, a feed
        # that recovers is seen on the next attempt rather than staying latched.
        #
        # Why a veto at all. On 2026-11-02 the account's OPRA subscription
        # lapsed alongside the CBOE index one and option quotes went
        # 6509='DPBd' (delayed 15-20 min). The index half was restored on
        # 11-09; options were not, and the measured effect is total:
        #
        #   Oct 20-27   15 entry attempts   0 failed    0 delayed-option reads
        #   Nov 02-10   30 entry attempts  30 failed  343 delayed-option reads
        #
        # Every short leg sat unfilled at a limit computed from a stale quote
        # while the real market had moved away from it, the protective longs
        # DID fill, and each attempt unwound at a loss — -$1,865 on 11-10 alone
        # plus a stranded orphan. The pre-existing per-candidate check
        # (_option_quote_is_realtime, MKT-020/022) only skipped individual
        # STRIKES, so the entry still proceeded on whatever strike survived.
        # This is the entry-level stop that was missing.
        #
        # Exits are deliberately untouched, matching DATA-002: a stale price is
        # a bad reason to open risk and a terrible reason to be unable to shed
        # it.
        _opra_reason = self.option_feed_degraded()
        if _opra_reason:
            logger.warning(
                f"DATA-002b: Entry #{entry.entry_number} SKIPPED — "
                f"{_opra_reason}"
            )
            return ("skip", False, 0.0, 0.0, "option_feed_not_realtime")

        # MKT-011B (2026-09-18): fall back to MKT-010 only when estimation genuinely
        # FAILED — not merely because it returned zero.
        #
        # This used to branch on `estimated_call == 0.0 and estimated_put == 0.0`, which
        # conflates four different situations the estimator expresses with the same value.
        # One of them is a spread that was priced perfectly well and is worth exactly
        # nothing. Reading that as "could not estimate" turned a correct measurement into
        # a green light, because the fallback route skips the thresholds, the MKT-029
        # ladder AND the MKT-048 fillability veto below.
        #
        # The codebase contradicted itself on what 0.0 means: _estimate_entry_credit_ib
        # sets a side to 0.0 for an unquoted leg and its own comment says it is "treating
        # this side as NON-VIABLE" — don't trade it — while this gate read the same value
        # as "couldn't tell, proceed". Two functions, opposite meanings, and the
        # disagreement resolved in favour of trading.
        #
        # Cost on the live seat, 2026-09-18: VIX 15.4 put the 8-delta strikes far enough
        # out that adjacent strikes quoted IDENTICALLY, so both sides computed to exactly
        # 0.0. Entry #7 proceeded, bought both protective longs, could not sell either
        # short (5 attempts), and GUARD-FLOOR unwound it for -$137.20. Entries #1-#6 the
        # same day priced non-zero, were vetoed by MKT-048, and cost nothing.
        #
        # A genuine (0.0, 0.0) now falls through to the normal path, where both sides are
        # below every threshold and every MKT-029 fallback, and the entry is skipped —
        # which is what entries #1-#6 did.
        if not getattr(entry, "_credit_estimate_ok", False):
            # MKT-011C (2026-10-22): one cause of "could not estimate" makes
            # proceeding structurally FUTILE rather than merely risky.
            #
            # 019f188 fixed the MEASURED-zero half of this. The remaining
            # fall-through is correct when the inputs merely degraded (quotes
            # thin, a leg unquoted) — MKT-010 still checks liquidity and the
            # entry can genuinely fill. It is NOT correct when the thing that
            # failed was CONID RESOLUTION: placement keys on those same conids,
            # so the order cannot be placed no matter what MKT-010 says.
            #
            # Live seat, 2026-10-21 13:17:36 (broker degraded, two 75s
            # ReadTimeouts): qualify_option_strikes timed out -> "Could not
            # resolve call conids" -> "Could not resolve put conids" ->
            # MKT-011 fell back to MKT-010 -> "NEUTRAL -> placing full iron
            # condor" -> it actually attempted "Placing Long Call at 7790.0"
            # and failed 76s later with "no conid for Call 7790.0".
            #
            # Two costs, both avoidable with zero trade-off: an order placement
            # attempted with no conid, and ~76s of extra blocking on the thread
            # the STOP MONITOR shares (run_strategy_check does entries and
            # monitoring sequentially). That attempt sat inside a measured
            # 569-second gap in bl's market_ticks during which no stop check
            # ran while entry #1 was open at 72% call cushion.
            #
            # Declining here is not a new risk envelope: the attempt was
            # already going to fail. It fails sooner, without an order.
            if getattr(entry, "_credit_estimate_fail_reason", None) == "unresolved_conids":
                logger.warning(
                    f"MKT-011C: Entry #{entry.entry_number} SKIPPED — conid "
                    f"resolution failed, so no order can be placed. Not "
                    f"falling through to MKT-010 (placement needs the same "
                    f"conids the estimate could not get)."
                )
                return ("skip", False, 0.0, 0.0, "unresolved_conids")

            logger.warning(
                f"MKT-011: Could not estimate credit for Entry #{entry.entry_number} - "
                f"falling back to MKT-010 illiquidity check"
            )
            return ("proceed", False, 0.0, 0.0, "")  # estimation_worked = False

        # Separate thresholds: calls use min_viable_credit_per_side, puts use
        # min_viable_credit_put_side. Both are VIX-regime-dependent in live config —
        # see _apply_vix_regime_overrides(); base values ($2.00 / $2.75) act only as
        # safety fallbacks if vix_regime.enabled=false.
        call_min = self.min_viable_credit_per_side
        put_min = self.min_viable_credit_put_side
        call_viable = estimated_call >= call_min
        put_viable = estimated_put >= put_min

        # MKT-029: Graduated call fallback — try min-$0.05 (if above floor), then floor.
        # Floor comes from self.call_credit_floor (regime-overwritten to min - $0.10 when
        # vix_regime is active; else from config call_credit_floor, default $0.20).
        if not call_viable:
            call_floor = self.call_credit_floor
            # Only include intermediate step (min-$0.05) if it's above the floor
            call_fallbacks = [f for f in [call_min - 5] if f > call_floor] + [call_floor]
            for fallback in call_fallbacks:
                if estimated_call >= fallback:
                    call_viable = True
                    logger.info(
                        f"MKT-029: Call credit ${estimated_call / 100:.2f} accepted at "
                        f"fallback ${fallback / 100:.2f} (primary: ${call_min / 100:.2f}, "
                        f"floor: ${call_floor / 100:.2f})"
                    )
                    self._log_safety_event(
                        "MKT-029_CALL_FALLBACK",
                        f"Entry #{entry.entry_number}: call ${estimated_call / 100:.2f} "
                        f"at fallback ${fallback / 100:.2f}"
                    )
                    break

        # MKT-029: Graduated put fallback — try min-$0.05 (if above floor), then floor.
        if not put_viable:
            put_floor = self.put_credit_floor
            # Only include intermediate step (min-$0.05) if it's above the floor
            put_fallbacks = [f for f in [put_min - 5] if f > put_floor] + [put_floor]
            for fallback in put_fallbacks:
                if estimated_put >= fallback:
                    put_viable = True
                    logger.info(
                        f"MKT-029: Put credit ${estimated_put / 100:.2f} accepted at "
                        f"fallback ${fallback / 100:.2f} (primary: ${put_min / 100:.2f}, "
                        f"floor: ${put_floor / 100:.2f})"
                    )
                    self._log_safety_event(
                        "MKT-029_PUT_FALLBACK",
                        f"Entry #{entry.entry_number}: put ${estimated_put / 100:.2f} "
                        f"at fallback ${fallback / 100:.2f}"
                    )
                    break

        # MKT-048 (2026-06-22): fillability veto. The checks above all use the
        # MID estimate; but the short fills at its BID and the protective long
        # at ~its MID (its buy-limit starts at mid), so a side can be mid-viable
        # yet UNFILLABLE as a credit spread (short_bid − long_mid is a debit).
        # _estimate_entry_credit stashed each side's per-share fillable credit
        # on the entry (penny-rounded, off a SANE uncrossed book). If a
        # still-viable side can't clear the placement net-credit floor (the
        # same floor _sell_credit_floor_price enforces at leg 3), flip it
        # non-viable HERE so the one-sided routing below books it cleanly — no
        # protective-long bleed, no leg-3 retries, no HIGH watchdog alert (the
        # 2026-06-22 C Entry#1 failure). FAIL-OPEN: only vetoes on a debit the
        # data CONFIRMS (fillable is not None and < floor); a missing / crossed
        # quote (None) never vetoes.
        if self.mkt011_fillability_gate_enabled:
            floor_ps = self.min_net_credit_per_contract  # per-share $, e.g. 0.05
            fill_call_ps = getattr(entry, "_fillable_call_ps", None)
            fill_put_ps = getattr(entry, "_fillable_put_ps", None)
            if call_viable and fill_call_ps is not None and fill_call_ps < floor_ps:
                call_viable = False
                # Record WHY. Downstream the only signal was the flipped flag,
                # so the skip path reported a CREDIT failure — logging
                # "call credit non-viable ($0.05 < $0.05)" when the credit
                # had in fact passed and MKT-048 vetoed on fillability. Live
                # on bl, entry #2, 2026-10-22 12:45:37.
                entry._mkt048_veto = {"side": "call", "fillable_ps": fill_call_ps,
                                      "floor_ps": floor_ps}
                logger.warning(
                    f"MKT-048: Entry #{entry.entry_number} call side unfillable — "
                    f"fillable ${fill_call_ps:.2f}/sh < net-credit floor ${floor_ps:.2f}/sh "
                    f"(mid est ${estimated_call / 100:.2f} passed, but short_bid−long_ask "
                    f"is a debit) → vetoing call (would fail at leg 3)"
                )
                self._log_safety_event(
                    "MKT-048_CALL_UNFILLABLE",
                    f"Entry #{entry.entry_number}: call fillable ${fill_call_ps:.2f}/sh "
                    f"< floor ${floor_ps:.2f}/sh (mid ${estimated_call / 100:.2f})"
                )
            if put_viable and fill_put_ps is not None and fill_put_ps < floor_ps:
                put_viable = False
                # Record WHY. Downstream the only signal was the flipped flag,
                # so the skip path reported a CREDIT failure — logging
                # "put credit non-viable ($0.05 < $0.05)" when the credit
                # had in fact passed and MKT-048 vetoed on fillability. Live
                # on bl, entry #2, 2026-10-22 12:45:37.
                entry._mkt048_veto = {"side": "put", "fillable_ps": fill_put_ps,
                                      "floor_ps": floor_ps}
                logger.warning(
                    f"MKT-048: Entry #{entry.entry_number} put side unfillable — "
                    f"fillable ${fill_put_ps:.2f}/sh < net-credit floor ${floor_ps:.2f}/sh "
                    f"(mid est ${estimated_put / 100:.2f} passed, but short_bid−long_ask "
                    f"is a debit) → vetoing put (would fail at leg 3)"
                )
                self._log_safety_event(
                    "MKT-048_PUT_UNFILLABLE",
                    f"Entry #{entry.entry_number}: put fillable ${fill_put_ps:.2f}/sh "
                    f"< floor ${floor_ps:.2f}/sh (mid ${estimated_put / 100:.2f})"
                )

        if call_viable and put_viable:
            logger.info(
                f"MKT-011: Credit gate PASSED for Entry #{entry.entry_number}: "
                f"Call ${estimated_call / 100:.2f} (min: ${call_min / 100:.2f}), "
                f"Put ${estimated_put / 100:.2f} (min: ${put_min / 100:.2f})"
            )
            return ("proceed", True, estimated_call, estimated_put, "")

        if not call_viable and not put_viable:
            logger.warning(
                f"MKT-011: SKIPPING Entry #{entry.entry_number} - both sides non-viable. "
                f"Call ${estimated_call / 100:.2f} (min: ${call_min / 100:.2f}), "
                f"Put ${estimated_put / 100:.2f} (min: ${put_min / 100:.2f})"
            )
            self._log_safety_event(
                "MKT-011_ENTRY_SKIPPED",
                f"Entry #{entry.entry_number} - call ${estimated_call / 100:.2f}, put ${estimated_put / 100:.2f}",
                "Skipped"
            )
            return ("skip", True, estimated_call, estimated_put, "both")

        # One side viable, other not
        if not call_viable:
            # MKT-032/MKT-039: VIX gate for put-only entries
            # At VIX >= threshold, put-only skipped (no call hedge in volatile conditions).
            # At VIX < threshold, put-only viable (credit + $1.75 buffer prevents false stops).
            vix_allows_put_only = self.current_vix < self.put_only_max_vix
            if self.one_sided_entries_enabled and vix_allows_put_only:
                # Call non-viable, put viable, VIX calm → put-only entry (v1.7.1)
                logger.info(
                    f"MKT-011: Entry #{entry.entry_number} call credit non-viable "
                    f"(${estimated_call / 100:.2f} < ${call_min / 100:.2f}) - "
                    f"put ${estimated_put / 100:.2f} viable, VIX {self.current_vix:.1f} < "
                    f"{self.put_only_max_vix} → converting to put-only"
                )
                self._log_safety_event(
                    "MKT-011_PUT_ONLY",
                    f"Entry #{entry.entry_number} - call ${estimated_call / 100:.2f} non-viable, "
                    f"put ${estimated_put / 100:.2f} → put-only (VIX {self.current_vix:.1f})",
                    "Put-Only"
                )
                return ("put_only", True, estimated_call, estimated_put, "")
            elif self.one_sided_entries_enabled and not vix_allows_put_only:
                # MKT-032: VIX too high for put-only → skip
                logger.warning(
                    f"MKT-032: Entry #{entry.entry_number} call credit non-viable "
                    f"(${estimated_call / 100:.2f} < ${call_min / 100:.2f}) - "
                    f"VIX {self.current_vix:.1f} >= {self.put_only_max_vix} → "
                    f"SKIPPING (put-only too risky at elevated VIX)"
                )
                self._log_safety_event(
                    "MKT-032_VIX_SKIP",
                    f"Entry #{entry.entry_number} - call non-viable, VIX {self.current_vix:.1f} "
                    f">= {self.put_only_max_vix} → skip (no unhedged put-only)",
                    "Skipped"
                )
                return ("skip", True, estimated_call, estimated_put, "call")
            else:
                # One-sided disabled → skip entirely
                _v = getattr(entry, "_mkt048_veto", None)
                if _v and _v.get("side") == "call":
                    logger.warning(
                        f"MKT-011: Entry #{entry.entry_number} SKIPPING "
                        f"(one-sided entries disabled) — call side was vetoed by "
                        f"MKT-048 as UNFILLABLE (fillable ${_v['fillable_ps']:.2f}/sh "
                        f"< floor ${_v['floor_ps']:.2f}/sh); its mid credit "
                        f"${estimated_call / 100:.2f} had PASSED the "
                        f"${call_min / 100:.2f} minimum"
                    )
                else:
                    logger.warning(
                        f"MKT-011: Entry #{entry.entry_number} call credit non-viable "
                        f"(${estimated_call / 100:.2f} < ${call_min / 100:.2f}) - "
                        f"SKIPPING (one-sided entries disabled)"
                    )
                self._log_safety_event(
                    "MKT-011_SKIP",
                    # Derive, do not assert. The log line and the operator
                    # message were corrected on 2026-10-22; this third copy was
                    # missed and still claimed a credit failure on 10-23 entry
                    # #6 — and THIS is the one that reaches the DB and journal.
                    (f"Entry #{entry.entry_number} - call UNFILLABLE "
                     f"(${_v['fillable_ps']:.2f}/sh < floor ${_v['floor_ps']:.2f}/sh, "
                     f"mid credit passed), one-sided disabled"
                     if _v and _v.get("side") == "call" else
                     f"Entry #{entry.entry_number} - call non-viable, one-sided disabled"),
                    "Skipped"
                )
                return ("skip", True, estimated_call, estimated_put, "call")
        else:
            # MKT-040: Put non-viable, call viable → convert to call-only
            # Data: low-credit call-only entries have 89% WR, +$46 EV per entry.
            # Stop = call_credit + theoretical $2.60 put + call buffer (unified with MKT-035/038).
            if self.one_sided_entries_enabled:
                logger.info(
                    f"MKT-040: Entry #{entry.entry_number} put credit non-viable "
                    f"(${estimated_put / 100:.2f} < ${put_min / 100:.2f}) - "
                    f"call ${estimated_call / 100:.2f} viable → converting to call-only"
                )
                self._log_safety_event(
                    "MKT-040_CALL_ONLY",
                    f"Entry #{entry.entry_number} - put ${estimated_put / 100:.2f} non-viable, "
                    f"call ${estimated_call / 100:.2f} → call-only",
                    "Call-Only"
                )
                return ("call_only", True, estimated_call, estimated_put, "")
            else:
                logger.warning(
                    f"MKT-011: Entry #{entry.entry_number} put credit non-viable "
                    f"(${estimated_put / 100:.2f} < ${put_min / 100:.2f}) - "
                    f"SKIPPING (one-sided entries disabled)"
                )
                _vp = getattr(entry, "_mkt048_veto", None)
                self._log_safety_event(
                    "MKT-011_SKIP",
                    (f"Entry #{entry.entry_number} - put UNFILLABLE "
                     f"(${_vp['fillable_ps']:.2f}/sh < floor ${_vp['floor_ps']:.2f}/sh, "
                     f"mid credit passed), one-sided disabled"
                     if _vp and _vp.get("side") == "put" else
                     f"Entry #{entry.entry_number} - put non-viable, one-sided disabled"),
                    "Skipped"
                )
                return ("skip", True, estimated_call, estimated_put, "put")

    def _alert_rate_penalty(self, where: str, exc: Exception) -> None:
        """Surface a rate-limit penalty box (429) that refused chain resolution.

        With the family-aware box, stop-loss reads/closes are EXEMPT (they keep
        running on the slow penalty gate), so held positions stay monitored —
        what's lost is the ability to OPEN new entries until the box clears.
        Without this, the refusal is swallowed as an empty chain (a silent
        skipped entry window); a 429 should be operator-visible.
        """
        logger.critical(
            f"_read_option_chain: IBKR rate penalty active during {where} — "
            f"new entries blocked until it clears: {exc}"
        )
        # Dedup: _read_option_chain is re-attempted every ~1s scheduler tick for
        # the whole entry-window grace, so without a cooldown one boxed window
        # would emit dozens-to-hundreds of identical HIGH alerts (send_alert has
        # no throttle). Fire at most once per ~2 min so the operator gets one
        # clean signal, not a storm.
        now = time.monotonic()
        # None, not 0.0 — see _entry_checkpoint: monotonic() is uptime, so a
        # 0.0 default swallows the FIRST alert when the process starts within
        # 120s of a machine boot, which is precisely when a restart storm makes
        # a 429 most likely.
        last = getattr(self, "_last_rate_penalty_alert_at", None)
        if last is not None and now - last < 120:
            return
        self._last_rate_penalty_alert_at = now
        try:
            self.alert_service.send_alert(
                alert_type=AlertType.API_ERROR,
                title=f"{self.BOT_NAME} — IBKR rate penalty active",
                message=(
                    f"A 429 penalty box refused {where}. NEW ENTRIES are blocked "
                    f"until it clears (~10 min); stop-loss monitoring of open "
                    f"positions continues (risk reads are exempt). Investigate "
                    f"the entry-window request burst if this recurs."
                ),
                priority=AlertPriority.HIGH,
            )
        except Exception as ae:
            logger.warning(f"_alert_rate_penalty: alert send failed: {ae}")

    def _read_option_chain(
        self,
        expiry: str,
        candidate_strikes: List[float],
    ) -> Tuple[Dict[float, Any], Dict[float, Any]]:
        """
        Option-chain reader for the credit-estimation flow.

        Returns ``(call_map, put_map)`` — each a ``{strike: conid}``
        dict. Returns ``({}, {})`` on any failure; every caller already
        handles empty maps gracefully.

        Flow (F3 of the IB-only rewrite):
          1. ``broker.get_option_chain("SPX", expiry)`` → full strike list
             (one cheap ``search_strikes_by_conid`` call).
          2. Each requested candidate is snapped to the nearest real chain
             strike. HYDRA builds candidates at 5pt steps, but IBKR's
             ``secdef/info`` rejects strikes that aren't actually listed
             (25pt spacing far OTM), so candidates must be resolved to
             real strikes before ``qualify_option_strikes`` will accept
             them.
          3. ``broker.qualify_option_strikes()`` batch-resolves conids for
             the snapped set in parallel (F3.1).
          4. The maps are keyed by the real (snapped) strikes.

        Args:
            expiry: 0DTE expiry as ``"YYYY-MM-DD"`` (from
                :meth:`_get_todays_expiry`).
            candidate_strikes: Strikes the caller intends to evaluate.
                Used to bound the conid-resolution batch.

        Returns:
            ``(call_map, put_map)`` — ``{strike: conid}`` per right.
        """
        try:
            expiry_date = datetime.strptime(expiry, "%Y-%m-%d").date()
        except (ValueError, TypeError) as e:
            logger.warning(f"_read_option_chain: bad expiry {expiry!r}: {e}")
            return {}, {}

        try:
            strike_list = self.broker.get_option_chain(
                self.underlying_symbol, expiry_date,
                trading_class=self.trading_class, exchange=self.exchange,
            )
        except RatePenaltyError as e:
            self._alert_rate_penalty("option-chain fetch", e)
            return {}, {}
        except Exception as e:
            logger.warning(
                f"_read_option_chain: IB strike-list fetch failed: {e}"
            )
            return {}, {}
        if not strike_list:
            logger.warning("_read_option_chain: IB returned an empty chain")
            return {}, {}

        # Snap each requested candidate to the nearest real chain
        # strike (within 25pt — half the widest far-OTM spacing).
        snapped: set = set()
        for cand in candidate_strikes:
            nearest = min(strike_list, key=lambda s: abs(s - cand))
            if abs(nearest - cand) <= 25:
                snapped.add(nearest)
        if not snapped:
            logger.warning(
                "_read_option_chain: no candidate strikes snapped to "
                "the chain"
            )
            return {}, {}

        try:
            conid_map = self.broker.qualify_option_strikes(
                symbol=self.underlying_symbol,
                expiry=expiry_date,
                strikes=sorted(snapped),
                trading_class=self.trading_class,
                exchange=self.exchange,
            )
        except RatePenaltyError as e:
            self._alert_rate_penalty("strike conid resolution", e)
            return {}, {}
        except Exception as e:
            logger.warning(
                f"_read_option_chain: qualify_option_strikes failed: {e}"
            )
            return {}, {}

        call_map = {
            strike: conid
            for (strike, right), conid in conid_map.items()
            if right == "C"
        }
        put_map = {
            strike: conid
            for (strike, right), conid in conid_map.items()
            if right == "P"
        }
        return call_map, put_map

    @staticmethod
    def _snap_to_chain_strike(target: float, uic_map: dict, max_snap: int = 15) -> tuple:
        """
        Find the nearest available strike in the option chain.

        Saxo's 0DTE chain uses 5pt intervals near ATM but switches to 25pt
        intervals far OTM (above ~130pt). MKT-020/MKT-022 build candidates at
        5pt steps, so many far-OTM strikes don't exist. This snaps to the
        nearest chain strike within max_snap points.

        Args:
            target: Desired strike price
            uic_map: {strike: uic} mapping from option chain
            max_snap: Maximum points to snap (default 15 — half of 25pt spacing)

        Returns:
            (actual_strike, uic) if found within tolerance, (None, None) otherwise

        Item 3: pure logic in shared.market_data_adapter; thin delegating wrapper.
        """
        return market_data_adapter.snap_to_chain_strike(target, uic_map, max_snap)

    @staticmethod
    def _snap_long_for_spread(short_strike: float, target_width: int,
                              uic_map: dict, is_call: bool) -> tuple:
        """
        Find the best long leg strike that gives a spread width closest to target.

        After snapping the short leg, the long leg must also exist in the chain
        AND produce a spread width close to the target (±15pt tolerance).
        For calls: long = short + width. For puts: long = short - width.

        Args:
            short_strike: The snapped short strike
            target_width: Desired spread width (e.g., 110)
            uic_map: {strike: uic} mapping from option chain
            is_call: True for calls (long > short), False for puts (long < short)

        Returns:
            (actual_strike, uic) if found, (None, None) otherwise

        Item 3: pure logic in shared.market_data_adapter; thin delegating wrapper.
        """
        return market_data_adapter.snap_long_for_spread(
            short_strike, target_width, uic_map, is_call)

    def _snap_entry_strikes_to_chain(self, entry: HydraIronCondorEntry) -> bool:
        """
        MKT-045: Final strike validation — snap all 4 strikes to the actual
        Saxo option chain after overlap adjustments (MKT-013/015, Fix #44/#66).

        Overlap adjustments use hardcoded 5pt offsets that may land on strikes
        that don't exist in Saxo's chain (far OTM uses 10-25pt intervals).
        This method snaps to the nearest actual strike, re-checks overlaps,
        and repeats once if needed.

        Returns True if any strike was adjusted.
        """
        call_map = getattr(entry, '_call_uic_map', None)
        put_map = getattr(entry, '_put_uic_map', None)

        if not call_map and not put_map:
            expiry = self._get_todays_expiry()
            if not expiry:
                return False
            # Candidate set: the entry's 4 strikes plus a ±15pt
            # neighborhood (5pt steps). The IB path of _read_option_chain
            # resolves conids only for the candidates it's given, so the
            # neighborhood gives iteration-2 re-snapping (after overlap
            # shifts below) real strikes to land on. The Saxo path
            # ignores candidate_strikes and returns the full chain — its
            # behavior here is unchanged.
            base_strikes = [
                entry.short_call_strike, entry.long_call_strike,
                entry.short_put_strike, entry.long_put_strike,
            ]
            candidates = []
            for base in base_strikes:
                if not base or base <= 0:
                    continue
                for delta in range(-15, 20, 5):
                    candidates.append(float(base + delta))
            call_map, put_map = self._read_option_chain(expiry, candidates)
            if not call_map and not put_map:
                logger.warning("MKT-045: Option chain returned no strikes")
                return False
            entry._call_uic_map = call_map
            entry._put_uic_map = put_map

        any_changed = False
        for iteration in range(2):
            changed_this_round = False

            if call_map and entry.short_call_strike:
                call_spread = int(entry.long_call_strike - entry.short_call_strike)
                sc_snap, _ = self._snap_to_chain_strike(
                    entry.short_call_strike, call_map, max_snap=25
                )
                if sc_snap and sc_snap != entry.short_call_strike:
                    logger.info(
                        f"MKT-045: Entry #{entry.entry_number} short call "
                        f"{entry.short_call_strike} → {sc_snap} (chain snap)"
                    )
                    entry.short_call_strike = sc_snap
                    changed_this_round = True
                if sc_snap:
                    lc_snap, _ = self._snap_long_for_spread(
                        sc_snap, call_spread, call_map, is_call=True
                    )
                    if lc_snap and lc_snap != entry.long_call_strike:
                        logger.info(
                            f"MKT-045: Entry #{entry.entry_number} long call "
                            f"{entry.long_call_strike} → {lc_snap} (chain snap)"
                        )
                        entry.long_call_strike = lc_snap
                        changed_this_round = True

            if put_map and entry.short_put_strike:
                put_spread = int(entry.short_put_strike - entry.long_put_strike)
                sp_snap, _ = self._snap_to_chain_strike(
                    entry.short_put_strike, put_map, max_snap=25
                )
                if sp_snap and sp_snap != entry.short_put_strike:
                    logger.info(
                        f"MKT-045: Entry #{entry.entry_number} short put "
                        f"{entry.short_put_strike} → {sp_snap} (chain snap)"
                    )
                    entry.short_put_strike = sp_snap
                    changed_this_round = True
                if sp_snap:
                    lp_snap, _ = self._snap_long_for_spread(
                        sp_snap, put_spread, put_map, is_call=False
                    )
                    if lp_snap and lp_snap != entry.long_put_strike:
                        logger.info(
                            f"MKT-045: Entry #{entry.entry_number} long put "
                            f"{entry.long_put_strike} → {lp_snap} (chain snap)"
                        )
                        entry.long_put_strike = lp_snap
                        changed_this_round = True

            if not changed_this_round:
                break

            any_changed = True
            if iteration == 0:
                self._adjust_for_strike_conflicts(entry)
                self._adjust_for_same_strike_overlap(entry)
                self._adjust_for_strike_conflicts(entry)
                self._adjust_for_long_strike_overlap(entry)

        if any_changed:
            self._log_safety_event(
                "MKT-045_CHAIN_SNAP",
                f"Entry #{entry.entry_number}: strikes snapped to chain"
            )

        # WING-SYMMETRY CHECK (2026-09-10). Runs here because this is the LAST
        # place all four strikes are mutated — chain snapping (25pt tolerance)
        # and, on B/C, the Brandon GEX adjuster both move strikes AFTER the
        # width was chosen, so the two wings can silently end up different
        # widths.
        #
        # Why it matters, per IBKR KB article 600: if the put-side and call-side
        # strike distances differ, the position is margined as TWO SEPARATE
        # SPREADS with two separate requirements — roughly DOUBLE the symmetric
        # iron-condor requirement (which is charged on ONE wing width only).
        #
        # Invisible today: the paper account holds ~$1M against a ~$35k peak
        # requirement, so nothing binds. It becomes real at the $150k-$250k
        # funding level contemplated for a live account, where a 2x margin
        # surprise mid-entry means a rejected leg with the others already
        # filled. Surfaced as a WARNING + safety event rather than a block —
        # asymmetric wings are a legitimate trade, just a more expensive one,
        # and skipping the entry would be a worse outcome than paying for it.
        self._check_wing_symmetry(entry)

        return any_changed

    def _check_wing_symmetry(self, entry) -> bool:
        """Warn when the two wings ended up different widths. Returns True if
        asymmetric. Never raises, never blocks an entry.

        Per IBKR KB article 600, unequal put-side and call-side strike
        distances are margined as TWO SEPARATE SPREADS with two separate
        requirements — roughly DOUBLE the symmetric iron-condor requirement,
        which is charged on ONE wing width only.

        Called at the end of ``_snap_entry_strikes_to_chain`` because that is
        the last point all four strikes are mutated: chain snapping (25pt
        tolerance) and, on B/C, the Brandon GEX strike adjuster both move
        strikes AFTER the width was chosen, so the wings can silently diverge.
        ``_calculate_strikes`` itself applies one width per side, so an entry
        that never reaches the snapper is symmetric by construction.

        Invisible on paper (~$1M of buying power against a ~$35k peak
        requirement, so nothing binds). It becomes real at the $150k-$250k
        funding level contemplated for live money, where a 2x margin surprise
        mid-entry means a rejected leg with the others already filled.

        Warn rather than block: asymmetric wings are a legitimate trade, just a
        more expensive one, and skipping the entry is the worse outcome.
        """
        try:
            cw = abs(float(entry.long_call_strike) - float(entry.short_call_strike))
            pw = abs(float(entry.short_put_strike) - float(entry.long_put_strike))
        except (TypeError, ValueError, AttributeError) as e:
            _swallow.note("strike.wing_symmetry", e)
            logger.debug("wing-symmetry check skipped: %s", e)
            return False
        if not (cw > 0 and pw > 0) or abs(cw - pw) <= 0.01:
            return False
        wide, narrow = max(cw, pw), min(cw, pw)
        msg = (
            f"Entry #{entry.entry_number}: ASYMMETRIC wings — call side "
            f"{cw:.0f}pt vs put side {pw:.0f}pt. IBKR margins unequal wings as "
            f"two separate spreads: ~${wide * 100:.0f} + ${narrow * 100:.0f} per "
            f"contract instead of ~${wide * 100:.0f} for a symmetric condor."
        )
        logger.warning("MARGIN-ASYM: %s", msg)
        try:
            self._log_safety_event("WING_ASYMMETRY", msg)
        except Exception:  # pragma: no cover - telemetry must not block
            pass
        return True

    def _apply_progressive_call_tightening(self, entry: HydraIronCondorEntry) -> bool:
        """
        MKT-020: Progressive call OTM tightening for full IC entries.

        When initial call credit is below minimum, moves the short call closer
        to ATM in 5pt steps until credit >= minimum or OTM floor is reached.

        Only applies to NEUTRAL trend entries (full IC candidates).
        One-sided entries are unaffected.

        Uses batch quote API for efficiency: 1 chain fetch + 1 batch quote
        regardless of how many candidate strikes are evaluated.

        Args:
            entry: HydraIronCondorEntry with strikes already calculated

        Returns:
            True if call strikes were tightened, False if no change needed
        """
        if entry.call_only or entry.put_only:
            return False

        # Brandon variants pick strikes per GEX zones, not by progressive
        # credit-chasing. When the flag is set we leave the initial GEX-aware
        # strike alone — if that strike doesn't yield enough credit to clear
        # MKT-011, the entry will skip rather than walk the strike onto a
        # gamma wall.
        if getattr(self, "brandon_disable_progressive_tightening", False):
            logger.info("MKT-020: skipped (Brandon disable_progressive_tightening=True)")
            return False

        spx = self._snap_to_grid(self.current_price)
        min_otm = self.min_call_otm_distance
        min_credit = self.min_viable_credit_per_side  # In cents; VIX-regime-overridden
        spread_width = self._get_vix_adjusted_spread_width(self.current_vix, "call")

        initial_short_call = entry.short_call_strike
        initial_otm = initial_short_call - spx

        if initial_otm <= min_otm:
            logger.debug(f"MKT-020: Call already at OTM floor ({initial_otm}pt <= {min_otm}pt)")
            return False

        # Build candidate strike pairs: current OTM down to floor, in 5pt steps
        expiry = self._get_todays_expiry()
        if not expiry:
            return False

        candidates = []  # [(otm, short_strike, long_strike), ...]
        otm = initial_otm
        while otm >= min_otm:
            short_s = spx + otm
            long_s = short_s + spread_width
            candidates.append((otm, short_s, long_s))
            otm -= self.strike_increment

        if not candidates:
            return False

        # Resolve the call chain through the broker-agnostic reader
        # (F3.2). Candidate set = every short + long strike across the
        # inward scan range, so the IB path resolves all conids in one
        # parallel batch and the Saxo path returns the full chain.
        scan_strikes = []
        for _, short_s, long_s in candidates:
            scan_strikes.append(float(short_s))
            scan_strikes.append(float(long_s))
        call_uic_map, _ = self._read_option_chain(expiry, scan_strikes)
        if not call_uic_map:
            logger.warning("MKT-020: Option chain returned no call strikes")
            return False

        entry._call_uic_map = call_uic_map

        # Collect instrument ids for all candidate strikes, snapping to the
        # nearest chain strike when exact 5pt increments don't exist (far
        # OTM uses 25pt spacing — e.g., 6900, 6925, 6950 not every 5pt).
        candidate_uics = []  # [(otm, short_s, long_s, short_uic, long_uic), ...]
        all_uics = []
        seen_pairs = set()  # Avoid duplicate pairs after snapping
        for otm_val, short_s, long_s in candidates:
            actual_short, short_uic = self._snap_to_chain_strike(short_s, call_uic_map)
            if actual_short is not None:
                short_s = actual_short
                otm_val = int(short_s - spx)  # Recalculate actual OTM distance
                # Find long leg that preserves spread width closest to target
                actual_long, long_uic = self._snap_long_for_spread(
                    short_s, spread_width, call_uic_map, is_call=True
                )
            else:
                actual_long, long_uic = None, None
            if actual_long is not None:
                long_s = actual_long
            pair_key = (short_s, long_s)
            if pair_key in seen_pairs:
                continue  # Skip duplicate after snapping
            seen_pairs.add(pair_key)
            candidate_uics.append((otm_val, short_s, long_s, short_uic, long_uic))
            if short_uic:
                all_uics.append(short_uic)
            if long_uic:
                all_uics.append(long_uic)

        if not all_uics:
            logger.warning("MKT-020: No instrument ids found for candidate call strikes")
            return False

        # Batch fetch quotes for all candidates (1 API call) via the
        # broker-agnostic helper (F3.4).
        quotes = self._read_option_quotes_batch(all_uics)
        if not quotes:
            logger.warning("MKT-020: Batch quote fetch returned nothing")
            return False

        # Phase 1: Compute credits for all candidates (quotes already batch-fetched)
        evaluated_candidates = []
        for otm_val, short_s, long_s, short_uic, long_uic in candidate_uics:
            if not short_uic or not long_uic:
                continue

            short_quote = quotes.get(short_uic) or {}
            long_quote = (quotes.get(long_uic) or {}) if long_uic else {}

            # IBKR-audit #11: never price a strike off a NON-real-time option
            # quote (explicit 6509 D/Z/Y/N). Missing/empty quotes fall through
            # to the illiquid handling below; only a PRESENT quote with an
            # explicit non-'R' flag fails closed here, so normal RTH (6509='R'
            # or unpopulated) is unaffected.
            if (short_quote and not self._option_quote_is_realtime(short_quote)) or \
                    (long_quote and not self._option_quote_is_realtime(long_quote)):
                logger.warning(
                    "MKT-020: %spt OTM → option quote NOT real-time "
                    "(short 6509=%r, long 6509=%r) — skipping candidate",
                    otm_val, short_quote.get("availability"),
                    long_quote.get("availability"),
                )
                continue

            short_bid = short_quote.get("bid") or 0
            short_ask = short_quote.get("ask") or 0
            long_bid = long_quote.get("bid") or 0
            long_ask = long_quote.get("ask") or 0

            if short_bid <= 0 or short_ask <= 0:
                continue  # Short illiquid, skip

            if long_bid <= 0 and long_ask <= 0:
                logger.debug(f"MKT-020: {otm_val}pt OTM → long call has no quote, skipping")
                continue  # Long illiquid, skip — don't treat as $0

            short_mid = (short_bid + short_ask) / 2
            long_mid = (long_bid + long_ask) / 2

            call_credit = (short_mid - long_mid) * 100

            # Enhanced logging: premium curve data for calibration
            logger.debug(
                f"MKT-020: {otm_val}pt OTM → credit ${call_credit:.2f} "
                f"(short ${short_mid:.2f}, long ${long_mid:.2f})"
            )
            evaluated_candidates.append((otm_val, short_s, long_s, call_credit))

        # Phase 2: MKT-029 graduated thresholds — try primary, then fallbacks
        # Lower thresholds let MKT-020 accept wider (further OTM) strikes with
        # slightly below-target credit instead of tightening to narrow strikes.
        # Wider = better cushion = safer. Fallbacks: min-$0.05, min-$0.10.
        call_thresholds = [min_credit, min_credit - 5, self.call_credit_floor]
        for threshold_idx, threshold in enumerate(call_thresholds):
            for otm_val, short_s, long_s, call_credit in evaluated_candidates:
                if call_credit >= threshold:
                    is_fallback = threshold_idx > 0
                    if otm_val < initial_otm:
                        # Tightened — update entry strikes
                        entry.short_call_strike = short_s
                        entry.long_call_strike = long_s
                        if is_fallback:
                            logger.info(
                                f"MKT-029: Call credit ${call_credit:.2f} accepted at "
                                f"fallback ${threshold:.2f} (primary: ${min_credit:.2f})"
                            )
                            self._log_safety_event(
                                "MKT-029_CALL_FALLBACK",
                                f"Entry #{entry.entry_number}: call credit ${call_credit:.2f} "
                                f"at fallback ${threshold:.2f} (primary ${min_credit:.2f})"
                            )
                        logger.info(
                            f"MKT-020: Call tightened {initial_otm}pt → {otm_val}pt OTM "
                            f"(credit: ${call_credit:.2f}, min: ${threshold:.2f})"
                        )
                        self._log_safety_event(
                            "MKT-020_CALL_TIGHTENED",
                            f"Entry #{entry.entry_number}: call OTM {initial_otm}→{otm_val}pt, "
                            f"credit ${call_credit:.2f}"
                        )

                        # Re-run all strike conflict checks on tightened strikes
                        self._adjust_for_strike_conflicts(entry)
                        self._adjust_for_same_strike_overlap(entry)
                        self._adjust_for_strike_conflicts(entry)  # Fix #66 re-run
                        self._adjust_for_long_strike_overlap(entry)

                        # MKT-044: Re-snap BOTH sides after overlap adjustments.
                        # The 5pt shifts can push strikes off the chain in far-OTM
                        # zones where Saxo uses 25pt intervals. Overlap re-runs
                        # above can shift put side too (cross-side contamination).
                        sc_snap, _ = self._snap_to_chain_strike(entry.short_call_strike, call_uic_map)
                        lc_snap, _ = self._snap_long_for_spread(
                            sc_snap or entry.short_call_strike, spread_width, call_uic_map, is_call=True
                        )
                        if sc_snap:
                            entry.short_call_strike = sc_snap
                        if lc_snap:
                            entry.long_call_strike = lc_snap
                        put_map = getattr(entry, '_put_uic_map', None)
                        if put_map:
                            put_sw = int(entry.short_put_strike - entry.long_put_strike)
                            sp_snap, _ = self._snap_to_chain_strike(entry.short_put_strike, put_map)
                            if sp_snap and sp_snap != entry.short_put_strike:
                                entry.short_put_strike = sp_snap
                            if sp_snap:
                                lp_snap, _ = self._snap_long_for_spread(
                                    sp_snap, put_sw, put_map, is_call=False
                                )
                                if lp_snap:
                                    entry.long_put_strike = lp_snap
                        return True
                    else:
                        # Current OTM already viable — no tightening needed
                        if is_fallback:
                            logger.info(
                                f"MKT-029: Call credit ${call_credit:.2f} already viable at "
                                f"fallback ${threshold:.2f} (primary: ${min_credit:.2f})"
                            )
                        else:
                            logger.debug(
                                f"MKT-020: Call credit ${call_credit:.2f} already viable "
                                f"at {otm_val}pt OTM"
                            )
                        return False

        # All thresholds exhausted — couldn't find viable credit
        logger.info(
            f"MKT-020: Call credit non-viable even at ${call_thresholds[-1]:.2f} floor. "
            f"MKT-011 will handle (convert to put-only or skip)."
        )
        return False

    def _apply_progressive_put_tightening(self, entry: HydraIronCondorEntry) -> bool:
        """
        MKT-022: Progressive put OTM tightening for full IC entries.

        Mirror of MKT-020 (call tightening) for the put side.
        When initial put credit is below minimum, moves the short put closer
        to ATM in 5pt steps until credit >= minimum or OTM floor is reached.

        Uses put-specific minimum credit (self.min_viable_credit_put_side) —
        VIX-regime-dependent in live config (overridden per zone by
        vix_regime.min_put_credit); base $2.75 is a fallback.

        Uses batch quote API for efficiency: 1 chain fetch + 1 batch quote
        regardless of how many candidate strikes are evaluated.

        Args:
            entry: HydraIronCondorEntry with strikes already calculated

        Returns:
            True if put strikes were tightened, False if no change needed
        """
        # Brandon variants — see MKT-020 docstring above for rationale.
        # Disabling MKT-022 in particular is the primary fix for the
        # 2026-05-07 incident where 4 breach exits cost ~$8.7K because the
        # tightener walked puts onto the 7330 GEX wall.
        if getattr(self, "brandon_disable_progressive_tightening", False):
            logger.info("MKT-022: skipped (Brandon disable_progressive_tightening=True)")
            return False

        if entry.call_only or entry.put_only:
            return False

        spx = self._snap_to_grid(self.current_price)
        min_otm = self.min_put_otm_distance
        min_credit = self.min_viable_credit_put_side  # Put-specific; VIX-regime-overridden
        spread_width = self._get_vix_adjusted_spread_width(self.current_vix, "put")

        initial_short_put = entry.short_put_strike
        initial_otm = spx - initial_short_put  # Put OTM = SPX - short_put

        if initial_otm <= min_otm:
            logger.debug(f"MKT-022: Put already at OTM floor ({initial_otm}pt <= {min_otm}pt)")
            return False

        # Build candidate strike pairs: current OTM down to floor, in 5pt steps
        expiry = self._get_todays_expiry()
        if not expiry:
            return False

        candidates = []  # [(otm, short_strike, long_strike), ...]
        otm = initial_otm
        while otm >= min_otm:
            short_s = spx - otm          # Put: BELOW SPX
            long_s = short_s - spread_width  # Put: FURTHER below
            candidates.append((otm, short_s, long_s))
            otm -= self.strike_increment

        if not candidates:
            return False

        # Resolve the put chain through the broker-agnostic reader
        # (F3.2). Candidate set = every short + long strike across the
        # inward scan range, so the IB path resolves all conids in one
        # parallel batch and the Saxo path returns the full chain.
        scan_strikes = []
        for _, short_s, long_s in candidates:
            scan_strikes.append(float(short_s))
            scan_strikes.append(float(long_s))
        _, put_uic_map = self._read_option_chain(expiry, scan_strikes)
        if not put_uic_map:
            logger.warning("MKT-022: Option chain returned no put strikes")
            return False

        entry._put_uic_map = put_uic_map

        # Collect instrument ids for all candidate strikes, snapping to the
        # nearest chain strike when exact 5pt increments don't exist (far
        # OTM uses 25pt spacing — same issue as MKT-020 calls).
        candidate_uics = []  # [(otm, short_s, long_s, short_uic, long_uic), ...]
        all_uics = []
        seen_pairs = set()  # Avoid duplicate pairs after snapping
        for otm_val, short_s, long_s in candidates:
            actual_short, short_uic = self._snap_to_chain_strike(short_s, put_uic_map)
            if actual_short is not None:
                short_s = actual_short
                otm_val = int(spx - short_s)  # Recalculate actual OTM distance
                # Find long leg that preserves spread width closest to target
                actual_long, long_uic = self._snap_long_for_spread(
                    short_s, spread_width, put_uic_map, is_call=False
                )
            else:
                actual_long, long_uic = None, None
            if actual_long is not None:
                long_s = actual_long
            pair_key = (short_s, long_s)
            if pair_key in seen_pairs:
                continue  # Skip duplicate after snapping
            seen_pairs.add(pair_key)
            candidate_uics.append((otm_val, short_s, long_s, short_uic, long_uic))
            if short_uic:
                all_uics.append(short_uic)
            if long_uic:
                all_uics.append(long_uic)

        if not all_uics:
            logger.warning("MKT-022: No instrument ids found for candidate put strikes")
            return False

        # Batch fetch quotes for all candidates (1 API call) via the
        # broker-agnostic helper (F3.4).
        quotes = self._read_option_quotes_batch(all_uics)
        if not quotes:
            logger.warning("MKT-022: Batch quote fetch returned nothing")
            return False

        # Phase 1: Compute credits for all candidates (quotes already batch-fetched)
        evaluated_candidates = []
        for otm_val, short_s, long_s, short_uic, long_uic in candidate_uics:
            if not short_uic or not long_uic:
                continue

            short_quote = quotes.get(short_uic) or {}
            long_quote = (quotes.get(long_uic) or {}) if long_uic else {}

            # IBKR-audit #11: never price a strike off a NON-real-time option
            # quote (explicit 6509 D/Z/Y/N). Missing/empty quotes fall through
            # to the illiquid handling below; only a PRESENT quote with an
            # explicit non-'R' flag fails closed here, so normal RTH (6509='R'
            # or unpopulated) is unaffected.
            if (short_quote and not self._option_quote_is_realtime(short_quote)) or \
                    (long_quote and not self._option_quote_is_realtime(long_quote)):
                logger.warning(
                    "MKT-022: %spt OTM → option quote NOT real-time "
                    "(short 6509=%r, long 6509=%r) — skipping candidate",
                    otm_val, short_quote.get("availability"),
                    long_quote.get("availability"),
                )
                continue

            short_bid = short_quote.get("bid") or 0
            short_ask = short_quote.get("ask") or 0
            long_bid = long_quote.get("bid") or 0
            long_ask = long_quote.get("ask") or 0

            if short_bid <= 0 or short_ask <= 0:
                continue  # Short illiquid, skip

            if long_bid <= 0 and long_ask <= 0:
                logger.debug(f"MKT-022: {otm_val}pt OTM → long put has no quote, skipping")
                continue  # Long illiquid, skip — don't treat as $0

            short_mid = (short_bid + short_ask) / 2
            long_mid = (long_bid + long_ask) / 2

            put_credit = (short_mid - long_mid) * 100

            # Enhanced logging: premium curve data for calibration
            logger.debug(
                f"MKT-022: {otm_val}pt OTM → credit ${put_credit:.2f} "
                f"(short ${short_mid:.2f}, long ${long_mid:.2f})"
            )
            evaluated_candidates.append((otm_val, short_s, long_s, put_credit))

        # Phase 2: MKT-029 graduated thresholds — try primary, then fallbacks
        # Lower thresholds let MKT-022 accept wider (further OTM) strikes with
        # slightly below-target credit instead of tightening to narrow strikes.
        # Wider = better cushion = safer. Fallbacks: min-$0.05, min-$0.10.
        put_thresholds = [min_credit, min_credit - 5, self.put_credit_floor]
        for threshold_idx, threshold in enumerate(put_thresholds):
            for otm_val, short_s, long_s, put_credit in evaluated_candidates:
                if put_credit >= threshold:
                    is_fallback = threshold_idx > 0
                    if otm_val < initial_otm:
                        # Tightened — update entry strikes
                        entry.short_put_strike = short_s
                        entry.long_put_strike = long_s
                        if is_fallback:
                            logger.info(
                                f"MKT-029: Put credit ${put_credit:.2f} accepted at "
                                f"fallback ${threshold:.2f} (primary: ${min_credit:.2f})"
                            )
                            self._log_safety_event(
                                "MKT-029_PUT_FALLBACK",
                                f"Entry #{entry.entry_number}: put credit ${put_credit:.2f} "
                                f"at fallback ${threshold:.2f} (primary ${min_credit:.2f})"
                            )
                        logger.info(
                            f"MKT-022: Put tightened {initial_otm}pt → {otm_val}pt OTM "
                            f"(credit: ${put_credit:.2f}, min: ${threshold:.2f})"
                        )
                        self._log_safety_event(
                            "MKT-022_PUT_TIGHTENED",
                            f"Entry #{entry.entry_number}: put OTM {initial_otm}→{otm_val}pt, "
                            f"credit ${put_credit:.2f}"
                        )

                        # Re-run all strike conflict checks on tightened strikes
                        self._adjust_for_strike_conflicts(entry)
                        self._adjust_for_same_strike_overlap(entry)
                        self._adjust_for_strike_conflicts(entry)  # Fix #66 re-run
                        self._adjust_for_long_strike_overlap(entry)

                        # MKT-044: Re-snap BOTH sides after overlap adjustments.
                        # Cross-side contamination: overlap re-runs can shift call
                        # side too, undoing MKT-020's prior snap.
                        sp_snap, _ = self._snap_to_chain_strike(entry.short_put_strike, put_uic_map)
                        lp_snap, _ = self._snap_long_for_spread(
                            sp_snap or entry.short_put_strike, spread_width, put_uic_map, is_call=False
                        )
                        if sp_snap:
                            entry.short_put_strike = sp_snap
                        if lp_snap:
                            entry.long_put_strike = lp_snap
                        call_map = getattr(entry, '_call_uic_map', None)
                        if call_map:
                            call_sw = int(entry.long_call_strike - entry.short_call_strike)
                            sc_snap, _ = self._snap_to_chain_strike(entry.short_call_strike, call_map)
                            if sc_snap and sc_snap != entry.short_call_strike:
                                entry.short_call_strike = sc_snap
                            if sc_snap:
                                lc_snap, _ = self._snap_long_for_spread(
                                    sc_snap, call_sw, call_map, is_call=True
                                )
                                if lc_snap:
                                    entry.long_call_strike = lc_snap
                        return True
                    else:
                        # Current OTM already viable — no tightening needed
                        if is_fallback:
                            logger.info(
                                f"MKT-029: Put credit ${put_credit:.2f} already viable at "
                                f"fallback ${threshold:.2f} (primary: ${min_credit:.2f})"
                            )
                        else:
                            logger.debug(
                                f"MKT-022: Put credit ${put_credit:.2f} already viable "
                                f"at {otm_val}pt OTM"
                            )
                        return False

        # All thresholds exhausted — couldn't find viable credit
        logger.info(
            f"MKT-022: Put credit non-viable even at ${put_thresholds[-1]:.2f} floor. "
            f"MKT-011 will handle (convert to call-only or skip)."
        )
        return False

    # =========================================================================
    # =========================================================================
    # Skip tracking + alerting helper
    # =========================================================================

    def _record_skipped_entry(self, entry_num: int, skip_reason: str,
                              alert_details: str = "", send_alert: bool = True,
                              est_call: float = 0.0, est_put: float = 0.0,
                              hydration_pct: Optional[float] = None,
                              achieved_delta: Optional[float] = None,
                              target_delta: Optional[float] = None,
                              delta_floor: Optional[float] = None,
                              proposed_entry=None):
        """
        Record a skipped entry in daily_state.entries and optionally send Telegram alert.

        Creates a minimal HydraIronCondorEntry with both sides marked as skipped,
        appends it to daily_state.entries so the dashboard can display it, and
        sends a LOW-priority Telegram alert with the skip reason.

        Args:
            entry_num: The entry number (1-7)
            skip_reason: Human-readable skip reason (e.g. "MKT-011: both sides below minimum credit")
            alert_details: Additional context for the Telegram message (estimated credits, VIX, etc.)
            send_alert: Whether to send a Telegram alert (False when caller sends its own alert)
            est_call: Estimated call credit in cents (0 if not available)
            est_put: Estimated put credit in cents (0 if not available)
            hydration_pct/achieved_delta/target_delta/delta_floor: schema v15
                telemetry for the Brandon delta-target degraded-data guard
                (bots/hydra/brandon/strategy.py) — None for every other skip
                reason, which is the correct "not applicable" value.
        """
        now = get_us_market_time()
        skipped = HydraIronCondorEntry(entry_number=entry_num)
        skipped.is_complete = True
        skipped.call_side_skipped = True
        skipped.put_side_skipped = True
        skipped.skip_reason = skip_reason
        skipped.entry_time = now
        skipped.call_spread_credit = est_call
        skipped.put_spread_credit = est_put
        self.daily_state.entries.append(skipped)

        # Record skip to SQLite (before alert guard — must run even when send_alert=False)
        if self._data_recorder:
            try:
                # THE STRIKES WE WOULD HAVE USED (2026-09-11). `skipped_entries`
                # has carried theoretical_short_call/long_call/short_put/long_put
                # since v8, and NOTHING has ever populated them: variant B holds
                # 95 live-era GEX vetoes with 0 strikes recorded. Without them the
                # counterfactual this table exists for — "would the entries the
                # GEX adjuster vetoed have won?" — is not computable at all, which
                # is why that question has stayed open through three audits.
                #
                # A VETOED SIDE MAY BE ABSENT: the adjuster zeroes the side it
                # drops, so on a GEX skip typically only the SURVIVING side has a
                # strike. That is still the useful half — it is the side that
                # WOULD have been placed — and the analysis must filter on
                # presence rather than assume both.
                _pe = proposed_entry
                _strike = (lambda name: (getattr(_pe, name, None) or None) if _pe else None)
                self._data_recorder.record_skipped_entry({
                    "theoretical_short_call": _strike("short_call_strike"),
                    "theoretical_long_call": _strike("long_call_strike"),
                    "theoretical_short_put": _strike("short_put_strike"),
                    "theoretical_long_put": _strike("long_put_strike"),
                    "date": now.strftime('%Y-%m-%d'),
                    "entry_number": entry_num,
                    "skip_time": now.strftime('%Y-%m-%d %H:%M:%S'),
                    "skip_reason": skip_reason,
                    "spx_at_skip": self.current_price,
                    "vix_at_skip": self.current_vix,
                    "estimated_call_credit": est_call / 100 if est_call else None,
                    "estimated_put_credit": est_put / 100 if est_put else None,
                    # v8: contracts=0 means "no entry placed" (skip); signals to analytics
                    # that this row should not be counted in per-contract aggregations.
                    "contracts": 0,
                    # v15: Brandon delta-target degraded-data guard telemetry — None
                    # (correct "not applicable") for every other skip reason.
                    "hydration_pct": hydration_pct,
                    "achieved_delta": achieved_delta,
                    "target_delta": target_delta,
                    "delta_floor": delta_floor,
                })
            except Exception:
                pass

            # Shadow logging (v7): record what OTM-based selection would have chosen
            self._record_shadow_entry(
                entry_num=entry_num,
                actual_entry=None,
                is_skipped=True,
                skip_reason=skip_reason,
            )

        if not send_alert:
            return

        # Telegram alert
        time_str = now.strftime('%H:%M ET')
        alert_msg = f"Entry #{entry_num} skipped at {time_str}\nReason: {skip_reason}"
        if alert_details:
            alert_msg += f"\n{alert_details}"

        try:
            self.alert_service.send_alert(
                alert_type=AlertType.ENTRY_SKIPPED,
                title=f"Entry #{entry_num} Skipped",
                message=alert_msg,
                details={"entry_number": entry_num, "reason": skip_reason},
                contracts=self.contracts_per_entry,
            )
        except Exception as e:
            logger.warning(f"Failed to send skip alert for Entry #{entry_num}: {e}")

    def _record_failed_entry(self, entry_num: int, error_detail: str,
                             send_alert: bool = True, used_retry_loop: bool = True):
        """
        Record a genuine order-EXECUTION FAILURE (2026-07-31) — distinct from a
        deliberate strategic skip. Fires when order placement exhausts all
        retries (e.g. the broker accepted an order but it never filled — an
        IBKR paper-engine matching anomaly confirmed live on 2026-07-31, not a
        HYDRA logic bug). Before this method existed, a failure like this
        produced ZERO operator-visible signal: no DB row, no dashboard detail
        (the entry-slot card rendered as a blank "window passed", indistinguishable
        from a slot that never happened), and no alert — only a raw log line and
        an incremented in-memory counter (daily_state.entries_failed) that
        nothing surfaced proactively.

        Reuses `_record_skipped_entry`'s plumbing (daily_state.entries append +
        skipped_entries DB row + shadow-entry log) so the failure flows through
        the SAME dashboard/DB pipeline a skip already uses — but marks
        `execution_failed=True` (schema v14 discriminator) so every layer
        (dashboard card, skipped_entries DB rows, Hermes/Clio analytics) can
        tell "we chose not to trade" apart from "the broker failed us", and
        sends a HIGH-priority alert (never LOW — LOW/MEDIUM alerts are silently
        dropped when a variant's alerts.enabled=false; HIGH/CRITICAL are the
        only priorities guaranteed to publish regardless, per the severity
        bypass in shared/alert_service.py — this makes the alert correct
        whichever variant hits this path, live or dry-run).

        Args:
            entry_num: The entry number (1-7)
            error_detail: The underlying error (e.g. "Entry execution failed",
                or an exception message) — folded into a clear, greppable
                skip_reason so the DB row/dashboard/alert all read the same way.
            send_alert: Whether to send a Telegram alert (default True; a
                caller that already sends its own bespoke alert for this
                failure can pass False, mirroring _record_skipped_entry).
            used_retry_loop: True (default) for the main strategy.py entry
                path, which retries ENTRY_MAX_RETRIES times before giving up
                — the message says "after N attempts". False for callers
                (D/E/Strangle) whose single-shot placement has no retry
                ladder, so the message says "on the first attempt" instead —
                claiming a retry count that never happened would be its own
                small instance of the "looks fine but is misleading" problem
                this method exists to fix.
        """
        now = get_us_market_time()
        failed = HydraIronCondorEntry(entry_number=entry_num)
        failed.is_complete = True
        failed.call_side_skipped = True
        failed.put_side_skipped = True
        failed.execution_failed = True
        attempt_phrase = (
            f"after {ENTRY_MAX_RETRIES} attempts" if used_retry_loop
            else "on the first attempt (no retry loop for this entry type)"
        )
        skip_reason = f"Execution failed {attempt_phrase}: {error_detail}"
        failed.skip_reason = skip_reason
        failed.entry_time = now
        self.daily_state.entries.append(failed)

        # Record to SQLite (before alert guard — must run even when send_alert=False)
        if self._data_recorder:
            try:
                self._data_recorder.record_skipped_entry({
                    "date": now.strftime('%Y-%m-%d'),
                    "entry_number": entry_num,
                    "skip_time": now.strftime('%Y-%m-%d %H:%M:%S'),
                    "skip_reason": skip_reason,
                    "spx_at_skip": self.current_price,
                    "vix_at_skip": self.current_vix,
                    "estimated_call_credit": None,
                    "estimated_put_credit": None,
                    "contracts": 0,
                    "execution_failed": 1,
                })
            except Exception:
                pass

            self._record_shadow_entry(
                entry_num=entry_num,
                actual_entry=None,
                is_skipped=True,
                skip_reason=skip_reason,
            )

        if not send_alert:
            return

        time_str = now.strftime('%H:%M ET')
        alert_msg = (
            f"Entry #{entry_num} FAILED to execute at {time_str}\n"
            f"{error_detail}\n\n"
            f"The order was submitted to the broker but never filled, {attempt_phrase}. "
            f"This is a broker/execution-layer issue, not a strategic decision — "
            f"verify no partial position was left open."
        )

        try:
            self.alert_service.send_alert(
                alert_type=AlertType.ENTRY_EXECUTION_FAILED,
                title=f"Entry #{entry_num} Execution FAILED",
                message=alert_msg,
                priority=AlertPriority.HIGH,
                details={"entry_number": entry_num, "reason": error_detail},
                contracts=self.contracts_per_entry,
            )
        except Exception as e:
            logger.warning(f"Failed to send execution-failure alert for Entry #{entry_num}: {e}")

    # ========================================================================
    # DataRecorder: Real-time SQLite writes (non-critical, fire-and-forget)
    # ========================================================================

    def _record_heartbeat_to_db(self):
        """Write current heartbeat data to SQLite (called every ~10s)."""
        if not self._data_recorder:
            return
        try:
            now = get_us_market_time()
            timestamp = now.strftime('%Y-%m-%d %H:%M:%S')

            # 1. Market tick
            self._data_recorder.record_tick(
                timestamp=timestamp,
                spx_price=self.current_price,
                vix_level=self.current_vix,
                trend_signal=self._current_trend.value if self._current_trend else "unknown",
                bot_state=self.state.value if hasattr(self.state, 'value') else str(self.state),
                entry_count=self.daily_state.entries_completed,
                active_count=len(self.daily_state.active_entries),
            )

            # 2. Spread snapshots with individual leg prices
            snapshots = []
            for entry in self.daily_state.active_entries:
                call_done = (entry.call_side_stopped
                             or getattr(entry, 'call_side_expired', False)
                             or getattr(entry, 'call_side_skipped', False))
                put_done = (entry.put_side_stopped
                            or getattr(entry, 'put_side_expired', False)
                            or getattr(entry, 'put_side_skipped', False))
                if call_done and put_done:
                    continue

                csv = entry.call_spread_value if not call_done else 0
                psv = entry.put_spread_value if not put_done else 0
                if csv > 0 or psv > 0:
                    snap = {
                        "entry_number": entry.entry_number,
                        "call_spread_value": csv if csv > 0 else None,
                        "put_spread_value": psv if psv > 0 else None,
                        "short_call_price": entry.short_call_price if not call_done else None,
                        "long_call_price": entry.long_call_price if not call_done else None,
                        "short_put_price": entry.short_put_price if not put_done else None,
                        "long_put_price": entry.long_put_price if not put_done else None,
                    }
                    # v6: capture raw bid/ask for backtest calibration (ThetaData vs Saxo)
                    if not call_done:
                        snap["short_call_bid"] = getattr(entry, "short_call_bid", None)
                        snap["short_call_ask"] = getattr(entry, "short_call_ask", None)
                        snap["long_call_bid"] = getattr(entry, "long_call_bid", None)
                        snap["long_call_ask"] = getattr(entry, "long_call_ask", None)
                    if not put_done:
                        snap["short_put_bid"] = getattr(entry, "short_put_bid", None)
                        snap["short_put_ask"] = getattr(entry, "short_put_ask", None)
                        snap["long_put_bid"] = getattr(entry, "long_put_bid", None)
                        snap["long_put_ask"] = getattr(entry, "long_put_ask", None)
                    # v8: contract count of the entry being snapshotted
                    snap["contracts"] = entry.contracts
                    snapshots.append(snap)

            if snapshots:
                self._data_recorder.record_spread_snapshots(
                    timestamp=timestamp, snapshots=snapshots
                )
        except Exception as e:
            _swallow.note("recorder.heartbeat", e, logger, "DataRecorder heartbeat failed")

    # ========================================================================
    # Shadow Logging (v7) — records what OTM-based selection WOULD have chosen
    # Pure observation — does NOT affect trading behavior.
    # ========================================================================

    # Default OTM targets per VIX regime (same ordering as vix_regime_breakpoints)
    # Based on live data: 80-100pt OTM had 7% stop rate at VIX 25-28
    _DEFAULT_SHADOW_CALL_OTM = [50.0, 65.0, 85.0, 120.0]
    _DEFAULT_SHADOW_PUT_OTM = [50.0, 65.0, 85.0, 120.0]

    def _compute_shadow_otm_targets(self):
        """Determine current VIX regime and return (call_otm, put_otm) targets.

        Returns (None, None) if regime cannot be determined.
        """
        if not self.vix_regime_enabled or self.current_vix <= 0:
            return None, None, None

        vix = self.current_vix
        regime = len(self.vix_regime_breakpoints)
        for i, bp in enumerate(self.vix_regime_breakpoints):
            if vix < bp:
                regime = i
                break

        # Read from config if provided, else fall back to defaults
        call_targets = getattr(self, 'shadow_call_otm_targets', self._DEFAULT_SHADOW_CALL_OTM)
        put_targets = getattr(self, 'shadow_put_otm_targets', self._DEFAULT_SHADOW_PUT_OTM)

        if regime >= len(call_targets) or regime >= len(put_targets):
            return None, None, regime

        return call_targets[regime], put_targets[regime], regime

    def _record_shadow_entry(self, entry_num: int, actual_entry=None,
                              is_skipped: bool = False, skip_reason: str = None):
        """Write a shadow_entries row — what OTM-based selection would place.

        Called alongside actual entry recording. Wrapped in try/except so
        failures do NOT affect trading. Uses current SPX/VIX to compute
        shadow strikes based on vix_regime bucket.
        """
        if not self._data_recorder:
            return
        try:
            call_otm, put_otm, regime = self._compute_shadow_otm_targets()
            if call_otm is None or put_otm is None:
                return  # regime undetermined — skip logging

            spx = self.current_price
            if spx <= 0:
                return

            # Calculate shadow strikes — round to nearest 5pt (SPX option increment)
            shadow_sc = self._snap_to_grid(spx + call_otm)
            shadow_sp = self._snap_to_grid(spx - put_otm)

            # Spread width: use current bot's VIX-adjusted width (MKT-027)
            try:
                call_spread_width = self._get_vix_adjusted_spread_width(self.current_vix, "call")
                put_spread_width = self._get_vix_adjusted_spread_width(self.current_vix, "put")
                spread_width = max(call_spread_width, put_spread_width)  # for logging
            except Exception:
                call_spread_width = 50.0
                put_spread_width = 50.0
                spread_width = 50.0

            shadow_lc = shadow_sc + call_spread_width
            shadow_lp = shadow_sp - put_spread_width

            from shared.market_hours import get_us_market_time
            now = get_us_market_time()

            # Extract actual entry data if available
            actual_data = {}
            if actual_entry is not None:
                actual_data = {
                    "actual_short_call_strike": getattr(actual_entry, 'short_call_strike', None),
                    "actual_short_put_strike": getattr(actual_entry, 'short_put_strike', None),
                    "actual_otm_distance_call": (
                        actual_entry.short_call_strike - spx
                        if getattr(actual_entry, 'short_call_strike', 0) else None
                    ),
                    "actual_otm_distance_put": (
                        spx - actual_entry.short_put_strike
                        if getattr(actual_entry, 'short_put_strike', 0) else None
                    ),
                    "actual_call_credit": getattr(actual_entry, 'call_spread_credit', None),
                    "actual_put_credit": getattr(actual_entry, 'put_spread_credit', None),
                    "actual_entry_type": (
                        "call_only" if getattr(actual_entry, 'call_only', False)
                        else "put_only" if getattr(actual_entry, 'put_only', False)
                        else "full_ic"
                    ),
                }

            self._data_recorder.record_shadow_entry({
                "date": now.strftime('%Y-%m-%d'),
                "entry_number": entry_num,
                "entry_time": now.strftime('%Y-%m-%d %H:%M:%S'),
                "spx_at_entry": spx,
                "vix_at_entry": self.current_vix,
                "vix_regime": regime,
                "shadow_call_otm_target": call_otm,
                "shadow_put_otm_target": put_otm,
                "shadow_short_call_strike": shadow_sc,
                "shadow_long_call_strike": shadow_lc,
                "shadow_short_put_strike": shadow_sp,
                "shadow_long_put_strike": shadow_lp,
                "shadow_spread_width": spread_width,
                "is_skipped": 1 if is_skipped else 0,
                "skip_reason": skip_reason,
                # v8: contract count of the actual entry (0 if skipped)
                "contracts": getattr(actual_entry, 'contracts', 0) if not is_skipped else 0,
                **actual_data,
            })
        except Exception as e:
            _swallow.note("recorder.shadow_entry", e, logger, "Shadow entry logging failed")

    def _record_entry_to_db(self, entry):
        """Record entry data to SQLite with execution quality metrics.

        Greeks are fetched in a daemon thread to avoid blocking the main loop.
        """
        if not self._data_recorder:
            return
        try:
            now = get_us_market_time()
            date_str = now.strftime('%Y-%m-%d')

            # Fetch current quotes for bid-ask width (single batch API call, fast)
            call_ba_width = None
            put_ba_width = None
            call_slippage = None
            put_slippage = None
            try:
                quote_uics = [u for u in [entry.short_call_uic, entry.short_put_uic] if u]
                if quote_uics:
                    quotes = self._read_option_quotes_batch(quote_uics)
                    for side_uic, side_name in [(entry.short_call_uic, "call"), (entry.short_put_uic, "put")]:
                        if side_uic and side_uic in quotes:
                            q = quotes[side_uic]
                            bid = q.get("bid") or 0
                            ask = q.get("ask") or 0
                            if bid > 0 and ask > 0:
                                width = round(ask - bid, 4)
                                if side_name == "call":
                                    call_ba_width = width
                                else:
                                    put_ba_width = width
            except Exception:
                pass

            # Real per-leg entry slippage = fill - mid_at_fill (the (bid+ask)/2 of
            # the FILLING attempt, captured in _execute_entry BEFORE the monitoring
            # *_price was overwritten with the fill). The prior code diffed fill
            # against short_*_price, which _execute_entry sets equal to the fill —
            # so it was structurally 0. Signed: the short legs collect credit, so a
            # fill BELOW the mid (negative) gave up edge (adverse); above = price
            # improvement. mid_at_fill==0 ⇒ not captured (dry-run / no quote) ⇒ None.
            if entry.short_call_fill_price and entry.short_call_mid_at_fill:
                call_slippage = round(entry.short_call_fill_price - entry.short_call_mid_at_fill, 4)
            if entry.short_put_fill_price and entry.short_put_mid_at_fill:
                put_slippage = round(entry.short_put_fill_price - entry.short_put_mid_at_fill, 4)

            entry_data = {
                "date": date_str,
                "entry_number": entry.entry_number,
                "entry_time": entry.entry_time.strftime('%Y-%m-%d %H:%M:%S') if entry.entry_time else None,
                "spx_at_entry": self.current_price,
                "vix_at_entry": self.current_vix,
                "expected_move": self._expected_daily_move(),
                "trend_signal": entry.trend_signal.value if entry.trend_signal else None,
                # Item 6: a structure discriminator distinguishes a naked
                # strangle from the IC population so analytics (HERMES/HOMER)
                # don't fold a deep-ITM naked loss into the "clean Expired" IC
                # bucket. Falls through to the IC labels when unset.
                "entry_type": (
                    getattr(entry, "structure", None)
                    or ("call_only" if entry.call_only else ("put_only" if entry.put_only else "full_ic"))
                ),
                "override_reason": getattr(entry, 'override_reason', None),
                "short_call_strike": entry.short_call_strike,
                "long_call_strike": entry.long_call_strike,
                "short_put_strike": entry.short_put_strike,
                "long_put_strike": entry.long_put_strike,
                "call_credit": entry.call_spread_credit,
                "put_credit": entry.put_spread_credit,
                "total_credit": entry.total_credit,
                "call_spread_width": abs(entry.long_call_strike - entry.short_call_strike) if entry.long_call_strike else 0,
                "put_spread_width": abs(entry.short_put_strike - entry.long_put_strike) if entry.long_put_strike else 0,
                "otm_distance_call": entry.short_call_strike - self.current_price if entry.short_call_strike else None,
                "otm_distance_put": self.current_price - entry.short_put_strike if entry.short_put_strike else None,
                # Execution quality
                "bid_ask_width_call": call_ba_width,
                "bid_ask_width_put": put_ba_width,
                "time_to_fill_ms": getattr(entry, '_fill_time_ms', None),
                "slippage_call": call_slippage,
                "slippage_put": put_slippage,
                "attempts": getattr(entry, '_fill_attempts', 1),
                # Ground-truth execution prices (v9): the real per-leg fills + the
                # mid each filled against, so credits/slippage are reconstructable
                # and reconcilable against the broker. None/0 in dry-run.
                "short_call_fill_price": entry.short_call_fill_price or None,
                "long_call_fill_price": entry.long_call_fill_price or None,
                "short_put_fill_price": entry.short_put_fill_price or None,
                "long_put_fill_price": entry.long_put_fill_price or None,
                "short_call_mid_at_fill": entry.short_call_mid_at_fill or None,
                "long_call_mid_at_fill": entry.long_call_mid_at_fill or None,
                "short_put_mid_at_fill": entry.short_put_mid_at_fill or None,
                "long_put_mid_at_fill": entry.long_put_mid_at_fill or None,
                # v17: the mid when the strategy DECIDED to trade, as distinct
                # from the mid at the moment of fill. fill - mid_at_fill is
                # spread capture; fill - mid_at_decision is the TOTAL execution
                # cost, including drift while a passive order rested. Without
                # this, a passive order that misses and fills later at a worse
                # price scores "flat" — which is exactly the cost the
                # passive-rung change introduces.
                "short_call_mid_at_decision": getattr(entry, "short_call_mid_at_decision", None) or None,
                "long_call_mid_at_decision": getattr(entry, "long_call_mid_at_decision", None) or None,
                "short_put_mid_at_decision": getattr(entry, "short_put_mid_at_decision", None) or None,
                "long_put_mid_at_decision": getattr(entry, "long_put_mid_at_decision", None) or None,
                # Margin snapshot
                "margin_available": self._last_margin_snapshot.get("available"),
                "margin_utilization_pct": self._last_margin_snapshot.get("utilization_pct"),
                "config_version": HYDRA_VERSION,
                # v8 contract count — stamped on entry at creation
                "contracts": entry.contracts,
            }

            # Write entry data immediately (without Greeks)
            self._data_recorder.record_entry(entry_data)

            # Fetch Greeks in daemon thread (avoid blocking main loop)
            # Greeks are purely for analytics — entry is already placed
            import threading
            def _fetch_and_update_greeks():
                try:
                    # RETRY (2026-10-06). This runs the instant the entry
                    # completes, straight into the snapshot warmup window — a
                    # fresh conid answers with a row carrying no greeks for the
                    # first poll or two (CLAUDE.md "Snapshot warmup", H10). One
                    # shot therefore lost ~1 entry in 4 on G and F, silently.
                    # Analytics-only and off the trading path, so waiting is
                    # free; only the sides that came back empty are retried, so
                    # the cost to the (96%-saturated) rate gate is bounded at a
                    # few calls per entry and zero when the first attempt works.
                    greeks_data = self._fetch_entry_greeks(entry)
                    if greeks_data:
                        # Update the DB row with Greeks
                        with self._data_recorder._connect() as conn:
                            for side in ("call", "put"):
                                g = greeks_data.get(side, {})
                                if g:
                                    conn.execute(
                                        f"""UPDATE trade_entries SET
                                        delta_{side} = ?, theta_{side} = ?, vega_{side} = ?
                                        WHERE date = ? AND entry_number = ?""",
                                        (g.get("delta"), g.get("theta"), g.get("vega"),
                                         date_str, entry.entry_number)
                                    )
                            conn.commit()
                except Exception as e:
                    _swallow.note("greeks.fetch_thread", e, logger, "Greeks fetch thread failed")

            thread = threading.Thread(target=_fetch_and_update_greeks, daemon=True)
            thread.start()

        except Exception as e:
            _swallow.note("recorder.entry_write", e, logger, "DataRecorder entry write failed")

        # Shadow logging (v7): record what OTM-based selection would have chosen.
        # MUST be OUTSIDE the outer try/except above — if record_entry() or the Greeks
        # thread spawn fails, we still want the shadow entry recorded. _record_shadow_entry
        # has its own try/except for safety.
        self._record_shadow_entry(
            entry_num=entry.entry_number,
            actual_entry=entry,
            is_skipped=False,
            skip_reason=None,
        )

    def _record_stop_to_db(self, entry, side: str, stop_level: float,
                           actual_close_cost: float | None, exit_reason: str = "stop_loss",
                           effective_trigger_level: float | None = None):
        """Record stop loss data to SQLite with execution quality metrics.

        exit_reason (v11) discriminates a real stop-loss from a Brandon
        take-profit / GEX-breach early-close — all of which route through here.
        Defaults to 'stop_loss' so the two HYDRA-stop call sites need no change.

        2026-08-20 (round-1 adversarial review of the trigger_level-decay fix):
        ``stop_level`` and the DB's ``trigger_level`` column used to be the same
        number by definition, but ``stop_level`` ALSO feeds the ``net_pnl``
        fallback below (used only when ``actual_close_cost`` is unknown) — and
        that fallback must stay consistent with ``daily_state.total_realized_pnl``,
        which ``super()._execute_stop_loss()`` computes from the STATIC entry-time
        stop level, never the MKT-042-decayed one. Decoupled: ``stop_level``
        keeps its original static meaning for the ``net_pnl`` fallback;
        ``effective_trigger_level`` (optional, defaults to ``stop_level`` when a
        caller has no better number — e.g. one-sided/A2 paths unaffected by this
        finding) is what actually gets recorded as ``trigger_level``.
        """
        if effective_trigger_level is None:
            effective_trigger_level = stop_level
        if not self._data_recorder:
            return
        try:
            now = get_us_market_time()
            date_str = now.strftime('%Y-%m-%d')

            # Minutes held since entry
            minutes_held = None
            if entry.entry_time:
                minutes_held = (now - entry.entry_time).total_seconds() / 60

            # SPX move since entry
            spx_move = None
            spx_at_entry = getattr(entry, '_spx_at_entry', None)
            if spx_at_entry:
                spx_move = self.current_price - spx_at_entry

            # Cascade gap (seconds since previous stop)
            cascade_gap = None
            if self._last_stop_time:
                cascade_gap = (now - self._last_stop_time).total_seconds()
            self._last_stop_time = now

            # Quoted mid at stop (from current prices on entry)
            #
            # 2026-10-04: `X if X else None` conflated a spread value of 0.0
            # with a MISSING one — and 0.0 is the single most common value at an
            # MKT-047 EOD flatten, because a deep-OTM side really is worthless
            # there. Result: `quoted_mid` and therefore `slippage_on_close` came
            # back NULL on 8 of 27 live-era `early_close` rows (30%) while
            # `stop_loss` was 0 of 17 complete — a stop never fires at a spread
            # value of 0. Verified on 2026-10-02, where both NULL rows were the
            # deep-OTM call sides (SPX 7721 against C7780).
            #
            # This is the SAME falsy-zero bug the `net_pnl` block below records
            # fixing on 2026-07-14; it was simply never applied to these two
            # lines. MKT-047 is the DOMINANT exit path (27 rows vs 17 stops) and
            # exit slippage is an open money question, so a 30% hole in it was
            # the measurement, not a cosmetic gap.
            raw_mid = entry.call_spread_value if side == "call" else entry.put_spread_value
            credit = entry.call_spread_credit if side == "call" else entry.put_spread_credit
            quoted_mid = None
            if raw_mid is not None:
                try:
                    quoted_mid = float(raw_mid)
                except (TypeError, ValueError):
                    quoted_mid = None

            # Same distinction on both operands: a 0.0 close cost against a 0.0
            # mid is zero slippage, which is a RESULT, not an absence of one.
            slippage = None
            if actual_close_cost is not None and quoted_mid is not None:
                slippage = actual_close_cost - quoted_mid

            # v22 (2026-12-17): how STALE that mid was. `quoted_mid` is
            # `entry.{call,put}_spread_value`, a property derived from the
            # per-leg prices the monitor loop last refreshed — NOT a
            # close-time quote — so `slippage_on_close` blends execution
            # quality with market movement since that sample. Measured on
            # `bl` 2026-12-11: the column read 297.50, captured 15:46:40,
            # four minutes before a 15:49:48 flatten that really cost ~$420.
            #
            # NOT re-quoted here on purpose: a fresh read at this point is
            # taken AFTER our own fill, which is a different wrong number.
            # Provenance makes the column interpretable (filter to fresh
            # marks) and changes no decision — nothing reads this.
            #
            # None = never marked (no refresh ran for this entry), which is
            # distinct from 0.0 = marked on this very tick.
            mark_age = None
            _marked_at = getattr(entry, "_marks_refreshed_at", None)
            if _marked_at is not None:
                try:
                    mark_age = (now - _marked_at).total_seconds()
                except (TypeError, AttributeError):
                    mark_age = None

            # I-M2 (fixed 2026-07-14): net_pnl = credit - actual_close_cost whenever
            # the close cost is KNOWN. A resolved debit of 0.0 is a VALID worthless
            # close (the short expired / was bought back for ~nothing → full credit
            # kept), NOT "missing" — so it must book +credit, not the placeholder.
            # Callers pass None (never 0.0) when a leg fill was genuinely not
            # captured; only that None case falls back to the trigger-level estimate
            # -(stop_level - credit) so per-stop analytics aren't permanently NULL
            # (the async-correction hooks are IBKR no-ops). The daily/cumulative
            # total is always driven by realized P&L, so this column is reporting-only.
            # (Prior falsy-0 guard mis-booked a worthless early_close as -(stop-credit),
            #  e.g. variant B's 07-13 E3: -(2000-500)=-1500 instead of +500.)
            if actual_close_cost is not None and credit:
                net_pnl = -(actual_close_cost - credit)
            elif stop_level and credit:
                net_pnl = -(stop_level - credit)
            else:
                net_pnl = None

            self._data_recorder.record_stop({
                "date": date_str,
                "entry_number": entry.entry_number,
                "side": side,
                "stop_time": now.strftime('%H:%M:%S'),
                "spx_at_stop": self.current_price,
                "trigger_level": effective_trigger_level,
                "actual_debit": actual_close_cost,
                "net_pnl": net_pnl,
                "exit_reason": exit_reason,
                "quoted_mid_at_stop": quoted_mid,
                "slippage_on_close": slippage,
                # v22: age of the mark above, in seconds. Read this BEFORE
                # quoting any slippage_on_close figure.
                "quoted_mid_age_seconds": mark_age,
                "spx_move_since_entry": spx_move,
                "minutes_held": minutes_held,
                "cascade_gap_seconds": cascade_gap,
                # MKT-036/046 confirmation persistence (was missing — DB columns silent)
                "confirmation_seconds": getattr(entry, f'{side}_confirm_secs_at_stop', None),
                "breach_recoveries": getattr(entry, f'{side}_breach_count', 0),
                # v8 contract count of the stopped entry
                "contracts": entry.contracts,
            })
        except Exception as e:
            _swallow.note("recorder.stop_write", e, logger, "DataRecorder stop write failed")

    def _resolve_spx_close(self) -> float:
        """The SPX close to use for the daily summary.

        Normally ``self.current_price``, but that decays to 0 after-hours — and
        0DTE settlement can complete HOURS after the 4 PM close (IBKR marked
        variant C's 2026-06-11 legs settled at 9:52 PM ET), by which point
        ``current_price`` is 0. The phantom-summary guard then treats a
        LEGITIMATE traded day as stale and skips it — the cause of C's
        2026-06-05→11 daily-summary/metrics recording gap. Recover the day's
        last recorded SPX tick (on disk in market_ticks, so it survives the late
        timing AND a mid-evening restart). Returns 0.0 only when there is
        genuinely no intraday data — a true phantom — in which case the guard
        correctly still skips.
        """
        px = float(self.current_price or 0)
        # Recover the day's last recorded intraday tick from disk (market_ticks) —
        # it survives a late after-hours settlement AND a mid-evening restart.
        disk = 0.0
        rec = getattr(self, "_data_recorder", None)
        if rec is not None:
            try:
                today = get_us_market_time().strftime("%Y-%m-%d")
                last = rec.get_last_spx_for_date(today)
                if last and last > 0:
                    disk = float(last)
            except Exception:
                pass
        # px<=0: after-hours decay → use the on-disk close (2026-06-11 gap fix).
        if px <= 0:
            return disk or px
        # NO TICKS TODAY (2026-10-19). The guard below is written
        # `if disk > 0 and …`, so when TODAY has recorded no ticks at all it
        # structurally cannot fire and an in-memory `current_price` passes
        # through unchecked — however stale it is. A guard that needs a
        # reference cannot protect the case where the reference does not exist
        # yet, and this is that case.
        #
        # It is reachable whenever a summary/settlement runs before the first
        # tick of a session: pre-market, or the 00:00 new-day reset. The
        # calendar variants hit it routinely, because CalendarStrategyBase's
        # activity gate is trivially true while a multi-day position is carried,
        # so a summary is written at the reset. Variant D, 2026-10-16: a
        # leftover calendar settled at 00:00:48 against `current_price` 7743.37,
        # and the row was stamped onto 10-16 — a day that actually closed at
        # 7660.94. Measured scope: 22 of D's 70 epoch rows, 42 of E's 89.
        #
        # Corroborate against the most recent PRIOR recorded tick instead. That
        # is the authoritative value for a price struck before today opened, and
        # unlike `current_price` it cannot be a days-old in-memory remnant.
        #
        # ⚠️ This fixes the price PROVENANCE only. The row is still DATED to the
        # new day, and that is deliberate: `_book_daily_cumulative` is
        # idempotent-by-date, so re-dating a settlement onto an already-booked
        # prior day would make it early-return and DROP the P&L from
        # cumulative_pnl (which the settlement self-heal re-derives from
        # daily_summaries). Suppressing the row loses it the same way. Both
        # "obvious" fixes are worse than the misdating. Find the affected rows
        # with `spx_open IS NULL AND spx_close IS NOT NULL`.
        if disk <= 0:
            prior = 0.0
            if rec is not None:
                try:
                    _p = rec.get_last_spx_before_date(
                        get_us_market_time().strftime("%Y-%m-%d"))
                    if _p and float(_p) > 0:
                        prior = float(_p)
                except Exception:
                    pass
            # SANITY BAND on the REFERENCE, not just on px. Acting whenever
            # `prior > 0` meant any positive number could override a good price:
            # tests/test_aud5_fixes.py mocks the recorder with a bare MagicMock,
            # `float(MagicMock())` is 1.0, and this branch duly "corrected" a
            # 7350.5 close to 1.0. Those two pre-existing tests caught it — the
            # failure was a mock artefact, but the weakness it exposed was real.
            #
            # The target of this guard is a price stale by DAYS, which sits a few
            # percent from a real prior close; SPX has never gapped 20% between
            # sessions. So a divergence outside [1%, 20%] does not describe a
            # stale price — it describes an untrustworthy REFERENCE — and the
            # safe action there is the pre-existing one: keep px. That is also
            # exactly the intent the original test encoded ("can't be verified →
            # keep it"); it simply now has a reference it did not have before.
            _div = abs(px - prior) / prior if prior > 0 else 0.0
            if prior > 0 and 0.01 < _div <= 0.20:
                logger.warning(
                    "SPX-CLOSE GUARD (no ticks today): current_price %.2f diverges "
                    ">1%% from the most recent recorded tick %.2f — using the "
                    "recorded value. An in-memory price can be stale by days when "
                    "a summary/settlement runs before the session's first tick "
                    "(2026-10-16 variant D settled a calendar at 00:00 on a "
                    "day-old price).",
                    px, prior,
                )
                return prior
            return px
        # STALE-PRICE GUARD (2026-07-07): a post-close restart can re-fetch a stale,
        # NON-zero current_price — variant C on 07-06 got 7420.22 (a PRIOR-day value,
        # ~1.6% below the real 7537.86 recorded close). Settling the daily summary /
        # Brandon overlays against it booked a phantom -$6,037 loss (the RECONCILE
        # guard flagged it). A legitimate settlement current_price is the ~4 PM tick,
        # within ~0.05% of the last recorded intraday tick — so a >1% divergence means
        # current_price is stale; trust the on-disk close instead.
        if disk > 0 and abs(px - disk) / disk > 0.01:
            logger.warning(
                "SPX-CLOSE GUARD: current_price %.2f diverges >1%% from the recorded "
                "intraday close %.2f — using the recorded close (stale post-restart "
                "price?). Prevents a phantom settlement (2026-07-06 variant C).",
                px, disk,
            )
            return disk
        return px

    @staticmethod
    def _daily_summary_is_stale(state_date: str, today: str, spx_close) -> bool:
        """True if a daily summary built from the current in-memory state would
        be a phantom row, i.e. it must NOT be written.

        Two signatures of the 06-03 phantom (bot down at the 9:30 open, started
        mid-session, so the new-day reset never fired and it reached the close
        still holding the PRIOR day's daily_state + session-open, with no live
        price ever captured for today):
          • spx_close <= 0  — no live SPX was seen today, so there is nothing
            legitimate to summarize (the phantom had spx_close=0 / vix=0).
          • state_date set and != today — the in-memory aggregates belong to a
            different calendar day than the row's date, so writing them records
            yesterday's entries/P&L under today's date.
        An empty state_date (fresh recovery, date not yet set) is allowed —
        that path is handled by _handle_idle's initial-date logic.
        """
        return bool(
            HydraStrategy._daily_summary_stale_reasons(state_date, today, spx_close)
        )

    # Reason codes. The log line must DERIVE which one fired rather than assert
    # one of them — main.py's message said "stale prior-day state" (i.e. only
    # NO_RESET) unconditionally, and on variant GF's first start it fired on
    # NO_SPX_TODAY with state_date == today, so the line named a cause that was
    # demonstrably absent (found 2026-12-07).
    STALE_NO_SPX_TODAY = "no live SPX captured for today (spx_close <= 0)"
    STALE_NO_RESET = "in-memory state belongs to a DIFFERENT day (new-day reset never fired)"

    @staticmethod
    def _daily_summary_stale_reasons(state_date: str, today: str, spx_close) -> list:
        """The specific reason(s) a summary built from this state would be a
        phantom row — empty list means it is safe to write.

        The two reasons are INDEPENDENT and have different consequences, which
        is why callers need to know which fired rather than just that one did:

        * ``STALE_NO_SPX_TODAY`` — there is no close to record. If nothing
          traded, nothing is lost by skipping. If something DID trade, real data
          is being dropped (the 2026-06-05..11 C recording gap).
        * ``STALE_NO_RESET`` — the aggregates belong to another calendar day, so
          writing them would record yesterday's entries/P&L under today's date.
          This is the 06-03 phantom signature proper, and skipping is always
          correct.

        An empty ``state_date`` (fresh recovery, date not yet set) is allowed —
        that path is handled by ``_handle_idle``'s initial-date logic.
        """
        reasons = []
        if (spx_close or 0) <= 0:
            reasons.append(HydraStrategy.STALE_NO_SPX_TODAY)
        if state_date and state_date != today:
            reasons.append(HydraStrategy.STALE_NO_RESET)
        return reasons

    def _classification_moment(self):
        """The moment `_classify_day_type` is describing.

        An overridable method rather than a parameter. The parameter version
        of exactly this is what produced the settlement NameError, and the
        classifier's signature is now pinned by test. Backfill overrides this
        so it can re-run the LIVE classifier over a historical row instead of
        reimplementing the rules — a reimplementation is how a backfilled
        column and a live column come to quietly disagree.
        """
        return get_us_market_time()

    def _classify_day_type(self, events) -> str:
        """Label the session from the event calendar and its own range.

        Replaces HOMER's Sheets-derived version, which has produced NULL since
        Sheets was retired (2026-07-17). Deliberately ordered most- to
        least-specific, and every branch is derived from data already resolved
        for this row — no new lookups, no broker calls.

        "trend" vs "chop" is the pair the analyses actually needed: a 0DTE
        condor's losing days are trend days, and without this column every
        per-slot and per-entry result this week had to pool them together.
        The 0.60 close-location threshold is the standard definition (|close −
        open| as a fraction of the day's range), not a fitted number.

        Opex is deliberately NOT a value here. It already has its own
        `opex_week` column, populated on all 103 rows, and it is orthogonal to
        how the session traded — an opex Friday is still either a trend day or
        a chop day. Collapsing it into this column would destroy the one
        distinction the column exists to make. The first draft had an `opex`
        branch sitting unreachable below trend/chop, taking a parameter that
        caused a NameError; both are gone.
        """
        try:
            if getattr(self, "fomc_announcement_today", False) or (
                    events and any("fomc" in str(e).lower() for e in events)):
                return "fomc"
            if is_early_close_day(self._classification_moment()):
                return "early_close"
            md = getattr(self, "market_data", None)
            o = float(getattr(md, "spx_open", 0) or 0)
            h = float(getattr(md, "spx_high", 0) or 0)
            lo = float(getattr(md, "spx_low", 0) or 0)
            c = float(self._resolve_spx_close() or 0)
            rng = h - lo
            if o and c and rng > 0:
                if abs(c - o) / rng >= 0.60:
                    return "trend"
                return "chop"
            return "normal"
        except Exception as exc:  # noqa: BLE001 — enrichment must never block settlement
            _swallow.note("enrich.day_type", exc, logger, "day_type classification failed")
            return "normal"

    def _realized_volatility(self) -> Optional[float]:
        """The session's realised vol, annualised, from its own 1-minute path.

        Computed from `market_ticks` rather than from OHLC, because a
        high-low range cannot distinguish a day that trended there from one
        that whipsawed there — which is the whole distinction this column is
        for. Returns None rather than 0.0 when the path is too short: a NULL
        reads as "not measured", a 0.0 reads as "measured, and flat".
        """
        try:
            rec = getattr(self, "_data_recorder", None)
            if rec is None:
                return None
            date_str = self._classification_moment().strftime("%Y-%m-%d")
            prices = rec.get_spx_price_series_for_date(date_str) \
                if hasattr(rec, "get_spx_price_series_for_date") else None
            if not prices or len(prices) < 30:
                return None
            import math
            rets = [math.log(b / a) for a, b in zip(prices, prices[1:]) if a and b]
            if len(rets) < 20:
                return None
            m = sum(rets) / len(rets)
            var = sum((r - m) ** 2 for r in rets) / (len(rets) - 1)
            # per-tick stdev -> annualised, using the observed tick count as
            # the session's sample rate rather than assuming a cadence.
            return round(math.sqrt(var) * math.sqrt(len(rets) * 252) * 100, 2)
        except Exception as exc:  # noqa: BLE001
            _swallow.note("enrich.realized_volatility", exc, logger, "realized_volatility failed")
            return None

    def _record_daily_summary_to_db(self):
        """Record daily summary to SQLite with economic events and overnight gap."""
        if not self._data_recorder:
            return
        try:
            import json as _json
            from shared.event_calendar import get_economic_events_for_date, is_opex_week

            now = get_us_market_time()
            date_str = now.strftime('%Y-%m-%d')

            # PHANTOM-SUMMARY GUARD (06-03 incident): refuse to write a summary
            # assembled from a prior day's stale in-memory state. See
            # _daily_summary_is_stale. Prevents the duplicate/0-close phantom row.
            # Use the RESOLVED close (recovers the day's last tick when the live
            # current_price is 0 at a late after-hours write) so a legitimate
            # traded day is not mis-flagged as a phantom (2026-06-11 C gap fix).
            spx_close = self._resolve_spx_close()
            _reasons = self._daily_summary_stale_reasons(
                self.daily_state.date or "", date_str, spx_close
            )
            if _reasons:
                logger.warning(
                    "Skipping daily_summary DB write — %s "
                    "(state_date=%s, today=%s, spx_close=%s). Prevents a phantom "
                    "summary row; a clean row records after the next new-day reset.",
                    "; ".join(_reasons),
                    self.daily_state.date or "unset",
                    date_str,
                    spx_close,
                )
                return

            summary = self.get_daily_summary()

            events = get_economic_events_for_date(now.date())
            overnight_gap = self._data_recorder.get_yesterday_spx_close(date_str)
            if overnight_gap is not None and self.market_data.spx_open:
                overnight_gap = self.market_data.spx_open - overnight_gap
            else:
                overnight_gap = None

            spx_low = self.market_data.spx_low
            if spx_low == float('inf'):
                spx_low = None
            day_range = None
            if spx_low is not None:
                day_range = self.market_data.spx_high - spx_low

            # 2026-10-04: spx_open / spx_high / vix_open were written RAW, so a
            # session that never captured one recorded its 0.0 SENTINEL as if it
            # were a price. That is exactly D's 2026-09-11 row (spx_open = 0.00),
            # which makes day_range and every "% from open" derived from it
            # nonsense — and the dashboard and history charts read these columns.
            #
            # `spx_low` already had this discipline (inf -> None) and `day_range`
            # already guarded on it; the other three were simply missed.
            #
            # It matters more as of today: the stale-open corroboration guard
            # added in this same pass deliberately leaves `spx_open` at 0.0 when
            # the session's first tick is never corroborated (a one-tick
            # session), so the number of days that CAN hit this went up. Absence
            # must record as NULL, never as a price of zero.
            spx_open = self.market_data.spx_open or None
            spx_high = self.market_data.spx_high or None
            vix_open = self.market_data.vix_open or None

            # AUDIT #76: daily_summaries.entries_stopped / entries_expired are
            # displayed per-DAY (i.e. per-ENTRY) by the dashboard. Compute them
            # per-entry directly from daily_state.entries instead of summing the
            # PER-SIDE counters (call_stops + put_stops): summing per-side stops
            # double-counts a double-stopped entry (2 instead of 1), and deriving
            # entries_expired = completed - (call_stops + put_stops) then drove
            # expired to 0 whenever an entry was stopped on both sides, hiding
            # genuinely-expired entries. Buckets are disjoint: an entry is
            # "stopped" if either side stopped; otherwise "expired" if either
            # side expired.
            entries_stopped_per_entry = 0
            entries_expired_per_entry = 0
            for _e in self.daily_state.entries:
                _stopped = (getattr(_e, "call_side_stopped", False)
                            or getattr(_e, "put_side_stopped", False))
                _expired = (getattr(_e, "call_side_expired", False)
                            or getattr(_e, "put_side_expired", False))
                if _stopped:
                    entries_stopped_per_entry += 1
                elif _expired:
                    entries_expired_per_entry += 1

            self._data_recorder.record_daily_summary({
                "date": date_str,
                "spx_open": spx_open,
                "spx_close": spx_close,
                "spx_high": spx_high,
                "spx_low": spx_low,
                "day_range": day_range,
                "vix_open": vix_open,
                "vix_close": self.current_vix,
                "entries_placed": summary.get("entries_completed", 0),
                "entries_stopped": entries_stopped_per_entry,
                "entries_expired": entries_expired_per_entry,
                # v21. Reported even when it is 0, so a clean day asserts
                # "no attempt failed" instead of leaving the column NULL and
                # indistinguishable from a row written before this existed.
                "entries_failed": int(
                    getattr(self.daily_state, "failed_entry_attempts", 0) or 0),
                # Routed through _cumulative_tracking_pnl (2026-09-02 metrics-drift
                # fix) so a carried calendar's DB row doesn't re-book the same open
                # position's running unrealized mark every day it's held — see
                # CalendarStrategyBase._cumulative_tracking_pnl. No-op for A/B/C/F/G
                # (default hook returns net_pnl unchanged, so gross/net below equal
                # exactly what this line computed before).
                "gross_pnl": (
                    self._cumulative_tracking_pnl(
                        summary,
                        summary.get("total_pnl", 0) - summary.get("total_commission", 0),
                    )
                    + summary.get("total_commission", 0)
                ),
                "net_pnl": self._cumulative_tracking_pnl(
                    summary,
                    summary.get("total_pnl", 0) - summary.get("total_commission", 0),
                ),
                "commission": summary.get("total_commission", 0),
                # DAY_TYPE / REALIZED_VOLATILITY were NULL on all 48 live-era
                # days (2026-09-30 audit). Not the INSERT-OR-IGNORE gap the
                # recorder's docstring describes — HOMER's writer was already
                # upgraded to ON CONFLICT DO UPDATE. The real cause is that
                # HOMER derives day_type from a Google Sheets "Notes" column,
                # and Sheets was retired 2026-07-17, so it has been reading a
                # source that no longer exists.
                #
                # Computed here instead, from data this method already has in
                # scope (`events`, the opex flag, and the day's own OHLC). Purely
                # additive: it fills columns that were NULL and touches no
                # trading decision, so it does not reset the measurement clock.
                #
                # day_type matters analytically — "does slot e#4 lose on TREND
                # days or CHOP days?" was unanswerable in every analysis this
                # week because there was nothing to condition on.
                "day_type": self._classify_day_type(events),
                "realized_volatility": self._realized_volatility(),
                "long_salvage_revenue": summary.get("long_salvage_revenue", 0.0),
                "day_of_week": now.strftime('%A'),
                "overnight_gap": overnight_gap,
                "economic_events": _json.dumps(events) if events else None,
                "config_version": HYDRA_VERSION,
                "opex_week": 1 if is_opex_week(now.date()) else 0,
                # v8 contract count for the day
                "contracts_per_entry": self.contracts_per_entry,
                # v13: aggregate-only overlay P&L (forwarded from get_daily_summary so
                # the persisted column is populated — the DB/slot_edge half of the
                # reconciliation fix; NULL/0 for non-overlay days).
                "unattributed_overlay_pnl": summary.get("unattributed_overlay_pnl", 0.0),
            })

            # v20: persist the day's swallowed-exception tallies. Once per day,
            # here — not per swallow — so a handler firing every ~11s costs one
            # row rather than thousands of writes. Deliberately NOT reset here:
            # settlement can run more than once (a post-close restart re-runs
            # the sweep) and INSERT OR REPLACE then rewrites the same larger
            # counts correctly, whereas resetting would silently shrink them.
            try:
                snap = _swallow.snapshot()
                if snap:
                    self._data_recorder.record_swallowed(date_str, snap)
                    logger.info(
                        "SWALLOWED: %d exception(s) across %d site(s) today — %s",
                        sum(v["n"] for v in snap.values()), len(snap),
                        ", ".join(f"{k}x{v['n']}" for k, v in
                                  sorted(snap.items(), key=lambda kv: -kv[1]["n"])[:4]))
            except Exception as exc:  # noqa: BLE001
                logger.warning("could not persist swallowed-exception counts: %s", exc)

            # Per-entry realized P&L: reconcile the per-entry attribution against
            # the authoritative day total, then persist each entry's realized_pnl
            # to trade_entries (the number slot_edge.py reads).
            # EACH STAGE IS ISOLATED (2026-10-01). Ordering is preserved and
            # unchanged; what changed is that one failing stage no longer
            # silences the rest. See _settlement_stage.
            self._settlement_stage(
                "per_entry_realized_pnl", self._record_entry_realized_pnl, date_str)

            # Compute MAE/MFE from spread_snapshots
            self._settlement_stage(
                "mae_mfe", self._data_recorder.compute_mae_mfe, date_str)

            # WAL checkpoint (prevent unbounded WAL growth)
            self._settlement_stage(
                "wal_checkpoint", self._data_recorder.wal_checkpoint)

            # SELF-HEAL the cumulative metrics from the just-written DB (root-cause
            # fix for metrics-vs-DB drift, 2026-07-20) — runs AFTER the daily_summary
            # row is durable so the DB is complete for today.
            self._settlement_stage(
                "archive_pre_epoch", self._archive_pre_epoch_metrics)
            self._settlement_stage(
                "metrics_self_heal", self._reconcile_cumulative_metrics_from_db, date_str)

            # The only check in this codebase that is NOT circular.
            self._settlement_stage(
                "broker_reconcile", self._reconcile_pnl_against_broker, date_str)

        except Exception as e:
            # WAS logger.debug until 2026-10-01 — the bot runs at INFO, so a
            # settlement that failed outright was completely silent, the same
            # defect found in the metrics self-heal the day before. With the
            # stages now isolated, reaching HERE means something upstream of
            # them broke: the payload, the staleness guard, or the DB write
            # itself. That is the loudest thing in this method, not the
            # quietest.
            logger.warning(
                "SETTLEMENT FAILED before the per-stage work — no daily_summary "
                "row was written for %s: %s: %s",
                date_str, type(e).__name__, e, exc_info=True)

    def _settlement_stage(self, name: str, fn, *args):
        """Run one post-write settlement stage in isolation.

        Until 2026-10-01 every stage after the daily-summary write lived in the
        SAME try/except, so the first one to raise silenced all the rest. The
        chain is: per-entry realized P&L, MAE/MFE, **the WAL checkpoint**, the
        metrics self-heal, and the broker reconcile — which is the only
        non-circular P&L check in the codebase.

        Three of those are load-bearing beyond telemetry. The WAL checkpoint
        prevents unbounded WAL growth, so skipping it has an operational cost
        that compounds. The self-heal is the drift guard. The broker reconcile
        is the independent arm. None of them should be hostage to an unrelated
        failure upstream.

        This is the same shape as the health-check unit on 2026-09-30, where a
        gating first step stopped the second from ever running and the report
        went quiet precisely on the days something was wrong.

        Never raises, and logs at WARNING with a traceback — a settlement stage
        that fails quietly is how a whole day's telemetry goes missing without
        anyone noticing.
        """
        try:
            return fn(*args)
        except Exception as exc:  # noqa: BLE001 — isolation is the point
            logger.warning(
                "SETTLEMENT-STAGE %s FAILED (continuing with the remaining "
                "stages): %s: %s", name, type(exc).__name__, exc, exc_info=True)
            return None

    def _record_entry_realized_pnl(self, date_str: str) -> None:
        """Reconcile per-entry realized P&L to the day total, then persist it to
        trade_entries.realized_pnl (schema v12) — the per-entry P&L slot_edge.py
        reads. RECONCILIATION IS THE CORRECTNESS GUARD: sum(entry.realized_pnl)
        must equal daily_state.total_realized_pnl because every booking mirrors via
        _book_realized_pnl; a drift means a booking site did not pass ``entry`` and
        is logged loudly (per-entry P&L would then be under-attributed). Values are
        still written best-effort so the miss is visible in the data too. Applies
        uniformly to A/B/C — real-order and dry-run settle P&L via the same paths."""
        if not self._data_recorder:
            return
        try:
            entries = list(self.daily_state.entries)
            per_entry_sum = sum(getattr(e, "realized_pnl", 0.0) for e in entries)
            # Overlay P&L booked aggregate-only (hedged entry absent from
            # daily_state) lands in total_realized_pnl but on no entry — add it back
            # so the identity is sum(entries) + unattributed == total. 0.0 for
            # non-Brandon / days with no such overlay (2026-07-18 reconciliation
            # blind-spot fix). Derived from this process's settlement sweep so a
            # genuine double-book still drifts (not masked).
            unattributed = self._unattributed_overlay_pnl()
            agg = self.daily_state.total_realized_pnl
            drift = (per_entry_sum + unattributed) - agg
            if abs(drift) > 0.01:
                logger.warning(
                    "RECONCILE realized_pnl DRIFT on %s: per-entry sum $%.2f + "
                    "unattributed-overlay $%.2f = $%.2f != total_realized_pnl $%.2f "
                    "(drift $%.2f) — a booking site likely did not route through "
                    "_book_realized_pnl(entry=...); per-entry P&L is under-attributed. "
                    "Investigate before trusting slot_edge.",
                    date_str, per_entry_sum, unattributed, per_entry_sum + unattributed,
                    agg, drift,
                )
            elif abs(unattributed) > 0.01:
                logger.info(
                    "RECONCILE realized_pnl OK on %s: per-entry sum $%.2f "
                    "(+ $%.2f aggregate-only overlay) == total_realized_pnl $%.2f "
                    "(%d entries)",
                    date_str, per_entry_sum, unattributed, agg, len(entries),
                )
            else:
                logger.info(
                    "RECONCILE realized_pnl OK on %s: per-entry sum $%.2f == "
                    "total_realized_pnl $%.2f (%d entries)",
                    date_str, per_entry_sum, agg, len(entries),
                )
            for e in entries:
                # Fully-skipped entries opened no position — leave realized_pnl NULL.
                if (getattr(e, "call_side_skipped", False)
                        and getattr(e, "put_side_skipped", False)):
                    continue
                self._data_recorder.update_entry_realized_pnl(
                    date_str, e.entry_number, round(getattr(e, "realized_pnl", 0.0), 2),
                )
        except Exception as ex:
            _swallow.note("recorder.per_entry_pnl", ex, logger, "per-entry realized_pnl record/reconcile failed")

    def _classify_legs_vs_expiry(self, date_str: str) -> Optional[dict]:
        """Per-(right, strike): offset by an opposing TRADE, or ran to EXPIRY.

        WHY. IBKR's per-position ``realizedPnl`` — the independent anchor that
        ``_reconcile_pnl_against_broker`` compares our gross against — contains
        ONLY positions closed or offset by an opposing TRADE. A leg that runs
        to cash settlement NEVER appears in it. Verified CATEGORICALLY on
        2026-11-15 against 2026-11-13: of our 16 (right, strike) positions the
        9 predicted present were present and the 7 predicted absent were
        absent — 16/16, no false positive either way.

        That one fact explains the "unexplained" drift this reconcile has
        reported at every settlement since 2026-09-24, and explains why it
        FLIPS SIGN. Our gross books every leg; IBKR's realized books only the
        traded ones, so

            ours_gross - IBKR = (our gross on legs that EXPIRED)
                              + (IBKR commission on the legs that TRADED)

        The first term carries either sign; the second is always positive. On
        2026-11-12 — no orphan, no over-fill — that identity closes TO THE
        CENT: expired legs -$245.00 plus commission +$121.68 = -$123.32,
        against a logged drift of -$123.31.

        The lesson is the cost of the two months: the drift was never evidence
        of a defect, and the orphan hypothesis it had been pinned on was ONE
        contributor of three (orphans, expiries, commission). A number that is
        merely unexplained invites whichever story is told first.

        WHAT IT IS FOR. The dollars are secondary. The valuable output is
        CATEGORICAL, and it is a genuine alarm:

          * IBKR realized a position we believe EXPIRED -> we booked a traded
            close as a worthless expiry. Same family as the 2026-10-14
            settlement defect (OTM expiries booked ITM off a day-stale SPX,
            -$12,710 of phantom record) and the first check of that family
            that does not come from our own price feed.
          * we believe a position TRADED and IBKR realized nothing -> a close
            we recorded never actually executed.

        Keyed on (right, strike) because ``trade_entries`` stores strikes;
        ``close_leg_executions`` stores conids, so closes map back through
        (entry_number, leg_name). Strikes we never traded at all are NOT
        classified here — those are the existing orphan bucket.

        Returns None when the tables cannot be read. Never raises: this is a
        diagnostic inside a diagnostic, and must not disturb settlement.
        """
        legs_spec = (
            ("short_call", "C", -1), ("long_call", "C", +1),
            ("short_put", "P", -1), ("long_put", "P", +1),
        )
        try:
            with self._data_recorder._connect() as conn:
                rows = conn.execute(
                    "SELECT entry_number, contracts, "
                    "short_call_strike, long_call_strike, "
                    "short_put_strike, long_put_strike, "
                    "short_call_fill_price, long_call_fill_price, "
                    "short_put_fill_price, long_put_fill_price "
                    "FROM trade_entries WHERE date = ?", (date_str,)
                ).fetchall()
                closes = conn.execute(
                    "SELECT entry_number, leg_name, order_side, "
                    "filled_qty, fill_price "
                    "FROM close_leg_executions WHERE date = ?", (date_str,)
                ).fetchall()
        except Exception:  # noqa: BLE001 — diagnostic inside a diagnostic
            return None
        if not rows:
            return None

        flow: dict = {}
        strike_of: dict = {}

        def _bucket(right, strike):
            key = (right, round(float(strike), 2))
            return key, flow.setdefault(
                key, {"bought": 0, "sold": 0, "cost": 0.0, "proceeds": 0.0})

        for row in rows:
            number, contracts = row[0], int(row[1] or 0)
            strikes = {"short_call": row[2], "long_call": row[3],
                       "short_put": row[4], "long_put": row[5]}
            fills = {"short_call": row[6], "long_call": row[7],
                     "short_put": row[8], "long_put": row[9]}
            for leg, right, sign in legs_spec:
                strike, price = strikes[leg], fills[leg]
                # A skipped side has no strike, and an unfilled one no price.
                # Either way there is no position to classify.
                if not strike or price is None or contracts <= 0:
                    continue
                key, bucket = _bucket(right, strike)
                strike_of[(number, leg)] = key
                notional = float(price) * contracts * 100.0
                if sign < 0:
                    bucket["sold"] += contracts
                    bucket["proceeds"] += notional
                else:
                    bucket["bought"] += contracts
                    bucket["cost"] += notional

        for number, leg, side, qty, price in closes or []:
            key = strike_of.get((number, leg))
            if key is None or price is None or not qty:
                continue
            bucket = flow[key]
            notional = float(price) * int(qty) * 100.0
            if str(side).upper() == "SELL":
                bucket["sold"] += int(qty)
                bucket["proceeds"] += notional
            else:
                bucket["bought"] += int(qty)
                bucket["cost"] += notional

        traded, expired = set(), set()
        offset_gross = expired_gross = 0.0
        offset_sides = 0
        for key, bucket in flow.items():
            net = bucket["proceeds"] - bucket["cost"]
            # Offset in BOTH directions is exactly what makes IBKR realize a
            # position. One-directional flow can only have gone to settlement.
            if min(bucket["bought"], bucket["sold"]) > 0:
                traded.add(key)
                offset_gross += net
                offset_sides += bucket["bought"] + bucket["sold"]
            else:
                expired.add(key)
                expired_gross += net
        return {
            "traded_keys": traded,
            "expired_keys": expired,
            "offset_gross": round(offset_gross, 2),
            "expired_gross": round(expired_gross, 2),
            "offset_contract_sides": offset_sides,
        }

    def _reconcile_pnl_against_broker(self, date_str: str) -> Optional[dict]:
        """INDEPENDENT P&L check — the only one here that is not circular.

        WHY THIS EXISTS. Every other reconciliation compares two numbers that
        descend from the SAME accumulator: ``_book_realized_pnl`` increments
        ``daily_state.total_realized_pnl`` and ``entry.realized_pnl`` in one
        statement pair, and ``daily_summaries.gross_pnl`` derives from that same
        total. They cannot disagree by construction, so they can only catch a
        booking site that forgot to pass ``entry=``. The failure classes that
        have actually bitten this codebase — a WRONG booked amount, a MISSING
        booking, a DOUBLE booking — are all invisible to them.

        IBKR computes its own realized P&L in the account ledger
        (``raw_ledger.USD.realizedpnl``). That number shares no code path with
        anything of ours, so comparing against it can catch all three.

        LIVE SEAT ONLY. A dry-run variant places no orders, so the broker's
        realized P&L reflects OTHER variants' activity (today, only B trades
        for real). Comparing a simulated P&L against it would be meaningless
        and would alarm on every close, so this returns None unless
        ``dry_run`` is False.

        Executions were the first choice and DO NOT WORK here: probed
        2026-09-10, ``/iserver/account/trades`` returns ZERO records over a
        7-day window that contained dozens of real paper fills, with no error.
        The ledger is what this paper account actually exposes.

        UNVERIFIED SEMANTICS, deliberately reported both ways. It is not
        established whether IBKR's ``realizedpnl`` is net of commission, nor
        exactly when it resets. It read 0.0 on a flat pre-market account, which
        is consistent with a daily/session reset but does not prove one. So the
        drift is computed against BOTH our gross and our net, and the first real
        trading day will show which one tracks. Until then this LOGS and does
        not alert, so an unverified comparison cannot cry wolf on the live seat.
        Returns the measurement dict, or ``{"skipped": <reason>}`` — the reason
        is distinguishable on purpose, so "IBKR gave us no field" is never
        confused with "IBKR says $0". Never raises.
        """
        if getattr(self, "dry_run", True):
            return {"skipped": "dry_run"}
        try:
            bal = self.broker.get_balance() or {}
            ledger = (bal.get("raw_ledger") or {}).get("USD") or {}
            broker_realized = ledger.get("realizedpnl")
            if broker_realized is None:
                # Distinct from an error, and distinct from a real 0.0. Reported
                # as its own reason so a caller (and a test) can tell "IBKR did
                # not give us the field" from "IBKR says you made nothing" —
                # conflating those would report a drift equal to the entire
                # day's P&L, or hide a genuine flat day.
                logger.info(
                    "BROKER-RECONCILE %s: ledger has no realizedpnl — skipped.",
                    date_str,
                )
                return {"skipped": "no_realizedpnl_field"}
            broker_realized = float(broker_realized)
            gross = float(self.daily_state.total_realized_pnl or 0.0)
            commission = float(self.daily_state.total_commission or 0.0)
            net = gross - commission
            out = {
                "date": date_str,
                "broker_realized_pnl": round(broker_realized, 2),
                "our_gross": round(gross, 2),
                "our_net": round(net, 2),
                "drift_vs_gross": round(gross - broker_realized, 2),
                "drift_vs_net": round(net - broker_realized, 2),
                "net_liquidation": ledger.get("netliquidationvalue"),
            }
            best = min(abs(out["drift_vs_gross"]), abs(out["drift_vs_net"]))
            logger.warning(
                "BROKER-RECONCILE %s: IBKR realized $%.2f | ours gross $%.2f "
                "(drift $%+.2f) / net $%.2f (drift $%+.2f) | closest $%.2f. "
                "INDEPENDENT of total_realized_pnl. VERIFIED 2026-09-25: the "
                "figure does NOT accumulate across sessions — it read 0.0 at "
                "03:26 ET the morning after a session that realized $4,108.43, "
                "which a cumulative counter could not — so this IS a same-day "
                "comparison and the drift is a real disagreement, not an "
                "accumulation artefact. (That does not pin the reset MECHANISM, "
                "only that day-to-day comparison is valid.) Net-of-commission "
                "is still open: it "
                "fitted exactly once (09-18, $1.13) and the drift has since "
                "flipped SIGN (09-23 $+622 vs 09-24 $-543), which no "
                "commission convention explains. See the per-conid breakdown "
                "below — that is the piece needed to close it, and the daily "
                "reset destroys it overnight, which is why it is captured here.",
                date_str, broker_realized, gross, out["drift_vs_gross"],
                net, out["drift_vs_net"], best,
            )
            # PER-CONID BREAKDOWN (2026-09-25). The aggregate above cannot be
            # decomposed after the fact: `realizedpnl` resets daily and the
            # per-position rows vanish with it, so a drift can only ever be
            # investigated with data captured DURING the session that produced
            # it. Read raw — `_read_open_positions` drops qty-0 rows, and at
            # settlement the rows carrying realizedPnl are exactly the closed
            # (qty-0) ones. Never fatal: this is a diagnostic inside a
            # diagnostic.
            try:
                import re as _re
                # OCC symbol: YYMMDD + C/P + strike x 1000, 8 digits.
                _re_occ = _re.compile(r"(\d{6})([CP])(\d{8})")
                con_strikes = []
                try:
                    with self._data_recorder._connect() as _c:
                        con_strikes = _c.execute(
                            "SELECT short_call_strike, long_call_strike, "
                            "short_put_strike, long_put_strike "
                            "FROM trade_entries WHERE date = ?", (date_str,)
                        ).fetchall()
                except Exception:  # noqa: BLE001 — diagnostic inside a diagnostic
                    con_strikes = []
                raw = self.broker.get_positions() or []
                legs = []
                for r in raw:
                    rp = r.get("realizedPnl")
                    if rp in (None, 0, 0.0):
                        continue
                    legs.append((
                        r.get("contractDesc") or r.get("conid"),
                        float(rp), r.get("position"),
                    ))
                if legs:
                    legs.sort(key=lambda x: -abs(x[1]))

                    # DECOMPOSE THE DRIFT (2026-10-01). The aggregate above has
                    # been "unexplained" since 2026-09-24 and it flips sign —
                    # +$622 on 09-23, -$543 on 09-24, +$4,598 on 09-25 — which
                    # no commission convention explains. A sign flip is the
                    # signature of a POPULATION difference, not a convention:
                    # rows one side has and the other does not.
                    #
                    # On 2026-09-25 IBKR's per-leg list carried five strikes B
                    # never recorded as entries (7780C, 7760C, 7765C, 7660P,
                    # 7685P, summing -$840.19) — legs from partially-filled
                    # entries that were then UNWOUND. They realize money at the
                    # broker and appear in neither trade_entries nor
                    # trade_stops, so our books cannot see them. Days with an
                    # unwind showed large drift; days without showed small.
                    #
                    # So split the legs by whether their strike is one we
                    # recorded. The drift should then decompose into
                    # (our entries) + (orphans), which is checkable, instead of
                    # a single number that is merely unexplained.
                    #
                    # Matched on STRIKE because trade_entries stores strikes,
                    # not conids — parsed from the OCC symbol inside
                    # contractDesc (`...260925C07750000...` -> 7750), which is
                    # unambiguous, rather than from the free-text prefix.
                    ours_strikes = set()
                    try:
                        for _row in con_strikes or []:
                            for _v in _row:
                                if _v:
                                    ours_strikes.add(round(float(_v), 2))
                    except Exception:  # noqa: BLE001
                        ours_strikes = set()

                    def _leg_strike(desc: str):
                        """Strike from the OCC symbol, or None."""
                        m = _re_occ.search(str(desc))
                        if not m:
                            return None
                        try:
                            return round(int(m.group(3)) / 1000.0, 2)
                        except (TypeError, ValueError):
                            return None

                    def _leg_right(desc: str):
                        """C or P from the OCC symbol, or None."""
                        m = _re_occ.search(str(desc))
                        return m.group(2) if m else None

                    ours_total = orphan_total = 0.0
                    n_orphan = 0
                    tagged = []
                    # (right, strike) -> realized, for the expiry-split below.
                    ibkr_by_key: dict = {}
                    for d, v, q in legs:
                        k = _leg_strike(d)
                        _r = _leg_right(d)
                        if k is not None and _r is not None:
                            ibkr_by_key[(_r, k)] = ibkr_by_key.get((_r, k), 0.0) + v
                        is_ours = (k is not None and k in ours_strikes) if ours_strikes else None
                        if is_ours:
                            ours_total += v
                        elif is_ours is False:
                            orphan_total += v
                            n_orphan += 1
                        tagged.append((d, v, q, k, is_ours))

                    out["broker_realized_by_leg"] = [
                        {"leg": str(d), "realized": round(v, 2), "qty": q,
                         "strike": k, "in_trade_entries": is_ours}
                        for d, v, q, k, is_ours in tagged
                    ]
                    out["broker_realized_ours"] = round(ours_total, 2)
                    out["broker_realized_orphan"] = round(orphan_total, 2)
                    out["broker_realized_orphan_legs"] = n_orphan

                    logger.warning(
                        "BROKER-RECONCILE %s per-leg (sums to $%.2f): %s",
                        date_str, sum(v for _, v, _ in legs),
                        " | ".join(
                            f"{d}[q={q}{'' if o is None else (' OURS' if o else ' ORPHAN')}]"
                            f"={v:+.2f}"
                            for d, v, q, _k, o in tagged[:12]),
                    )
                    # QTY-LEDGER (2026-11-14): over-fills at a strike we DO
                    # trade, which the orphan split structurally cannot see.
                    qty_ledger = list(
                        (getattr(self, "_qty_mismatch_ledger", None) or {}).values())
                    # SPLIT BY DIRECTION. `est_unbooked` is a MAGNITUDE
                    # (abs(excess) x avgPrice x 100), so summing it and printing
                    # a minus sign would assert a cost the data cannot support:
                    # an OVER-fill means premium paid and never booked, an
                    # UNDER-fill means we booked contracts we do not hold. They
                    # pull opposite ways and must not be netted into one signed
                    # number.
                    qty_over = sum(
                        e["est_unbooked"] for e in qty_ledger
                        if e.get("est_unbooked") is not None and e["excess"] > 0)
                    qty_under = sum(
                        e["est_unbooked"] for e in qty_ledger
                        if e.get("est_unbooked") is not None and e["excess"] < 0)
                    out["qty_mismatch_ledger"] = qty_ledger
                    out["qty_mismatch_over_premium"] = round(qty_over, 2)
                    out["qty_mismatch_under_premium"] = round(qty_under, 2)

                    if ours_strikes:
                        logger.warning(
                            "BROKER-RECONCILE %s DECOMPOSED: our recorded "
                            "entries $%+.2f | ORPHAN legs $%+.2f across %d leg(s) "
                            "— orphans are partial fills that were unwound; they "
                            "realize at the broker and appear in neither "
                            "trade_entries nor trade_stops, so our gross cannot "
                            "see them.",
                            date_str, ours_total, orphan_total, n_orphan,
                        )
                        # ⚠️ This line used to end "This is the drift." It is
                        # NOT, and 2026-11-12 is the control that proves it:
                        # ZERO orphan legs that day, the per-leg sum matched
                        # IBKR to ONE CENT (-$1066.68 vs -$1066.69), and our
                        # recorded gross was still $123.31 adrift. Orphans are
                        # ONE contributor, so claiming they are the whole story
                        # sent the investigation down a blind alley. Two named
                        # contributors now print; whatever remains is still open.
                        if qty_ledger:
                            logger.warning(
                                "BROKER-RECONCILE %s QTY-MISMATCH: %d conid(s) "
                                "held a quantity we never booked — $%.2f of "
                                "premium on OVER-fills (held, unbooked) and "
                                "$%.2f on UNDER-fills (booked, not held). "
                                "INVISIBLE to the orphan split above, which "
                                "classifies a leg by STRIKE membership only, so "
                                "a surplus at one of our OWN strikes reads as "
                                "'ours'. Signs are per-conid in the detail — the "
                                "two directions are NOT netted. Detail: %s",
                                date_str, len(qty_ledger), qty_over, qty_under,
                                [{k: e[k] for k in
                                  ("conid", "expected", "actual", "est_unbooked")}
                                 for e in qty_ledger],
                            )
                        residual = ours_total + orphan_total - float(
                            self.daily_state.total_realized_pnl or 0.0)
                        logger.warning(
                            "BROKER-RECONCILE %s RESIDUAL: broker per-leg total "
                            "$%+.2f vs our realized $%+.2f = $%+.2f unexplained "
                            "after orphans ($%+.2f) and qty-mismatch premium ($%.2f over, "
                            "net of under). "
                            "This residual is the OPEN part — do not attribute "
                            "it to orphans.",
                            date_str, ours_total + orphan_total,
                            float(self.daily_state.total_realized_pnl or 0.0),
                            residual, orphan_total, qty_over - qty_under,
                        )
                    # EXPIRY-AWARE COMPARISON (2026-11-15). Everything above
                    # compares our full-day gross against IBKR's realized as
                    # though the two measured the same thing. They do not —
                    # IBKR realizes only a position offset by a TRADE, never
                    # one that ran to cash settlement. See
                    # _classify_legs_vs_expiry: splitting on that is what makes
                    # the drift DECOMPOSE rather than merely be large.
                    fate = self._classify_legs_vs_expiry(date_str)
                    if fate:
                        ibkr_on_traded = sum(
                            v for key, v in ibkr_by_key.items()
                            if key in fate["traded_keys"])
                        sides = fate["offset_contract_sides"]
                        implied = fate["offset_gross"] - ibkr_on_traded
                        per_side = (implied / sides) if sides else None
                        out["expired_leg_gross"] = fate["expired_gross"]
                        out["offset_leg_gross"] = fate["offset_gross"]
                        out["implied_commission_total"] = round(implied, 2)
                        out["implied_commission_per_side"] = (
                            round(per_side, 4) if per_side is not None else None)
                        logger.warning(
                            "BROKER-RECONCILE %s EXPIRY-SPLIT: legs OFFSET by "
                            "trade $%+.2f (IBKR $%+.2f on those same legs) | "
                            "legs that ran to EXPIRY $%+.2f — IBKR realizes "
                            "NOTHING on those, so they are the structural half "
                            "of the drift and carry EITHER sign. The difference "
                            "on the traded legs is $%.2f over %d contract-side(s) "
                            "= $%s/side of implied commission; a clean day "
                            "measures ~$1.24 (2026-11-12 closed TO THE CENT). "
                            "Far from that means the day does NOT reconcile — "
                            "look for an over-fill or a partially-offset conid, "
                            "never for a commission convention.",
                            date_str, fate["offset_gross"], ibkr_on_traded,
                            fate["expired_gross"], implied, sides,
                            "n/a" if per_side is None else f"{per_side:.3f}",
                        )
                        # THE ALARM. The dollars above are informational; these
                        # two sets are not. A disagreement means we booked a
                        # leg's FATE wrongly — the 2026-10-14 family (-$12,710
                        # of phantom record from OTM expiries booked ITM off a
                        # day-stale SPX) — and it is the only check of that
                        # family sourced from the broker rather than from our
                        # own price feed.
                        mis_expired = sorted(
                            k for k in ibkr_by_key if k in fate["expired_keys"])
                        mis_traded = sorted(
                            k for k in fate["traded_keys"] if k not in ibkr_by_key)
                        # THE CONFOUND (2026-12-05), and why this alarm is now
                        # split in two with different severities.
                        #
                        # A FAILED entry attempt buys legs and then unwinds
                        # them, so IBKR realizes P&L at those conids — but the
                        # attempt never becomes a `trade_entries` row, so
                        # `_classify_legs_vs_expiry` cannot see it at all and
                        # classifies the strike purely from the SURVIVING entry
                        # that happens to share it. A surviving short that ran
                        # to cash settlement is one-directional, hence
                        # `expired`, and the key then turns up in IBKR's set
                        # anyway. That is not a mis-booked fate: it is two
                        # positions at one strike with two different fates.
                        #
                        # Measured on the only two days this has ever fired:
                        #   2026-11-30  1 failed attempt (failed at leg 2, Long
                        #               Put 7305)      -> flagged exactly
                        #                                 [('P', 7305.0)]
                        #   2026-12-04  2 failed attempts, call legs at 7335 /
                        #               7340 / 7345    -> flagged exactly
                        #                                 those three
                        # One failure one key, two failures three keys, both
                        # days a perfect strike-for-strike match. Neither was a
                        # booking error, and on both the TOTALS were correct —
                        # the money is in `unattributed_overlay_pnl` and the
                        # DECOMPOSED line above already names the orphan legs.
                        #
                        # The legs of a failed attempt are recorded in NO table
                        # (there is only the `entries_failed` COUNT, schema
                        # v21), so their strikes cannot be SUBTRACTED from the
                        # set. The claim is therefore DOWNGRADED on such a day,
                        # never suppressed: a mismatch here is unreliable, not
                        # absolved. Suppressing it would blind the one check of
                        # the 2026-10-14 family (-$12,710 of phantom record
                        # from OTM expiries booked ITM off a day-stale SPX)
                        # that is sourced from the broker rather than from our
                        # own price feed.
                        n_failed = int(getattr(
                            self.daily_state, "entries_failed", 0) or 0)
                        if mis_traded:
                            # NOT subject to the confound, in either direction:
                            # an unwound failed attempt can only ADD a
                            # realization to IBKR's set, never remove one. So
                            # "we booked it TRADED and IBKR realized nothing"
                            # keeps the full claim and ERROR unconditionally.
                            logger.error(
                                "BROKER-RECONCILE %s LEG-FATE MISMATCH "
                                "(TRADED-NOT-REALIZED): IBKR realized nothing "
                                "on %d position(s) we booked as TRADED %s. "
                                "Expected: zero. A close we recorded never "
                                "actually executed. This direction cannot be "
                                "caused by a failed/unwound attempt — those "
                                "only ADD realizations — so it is a real "
                                "booking error regardless of today's %d failed "
                                "attempt(s).",
                                date_str, len(mis_traded), mis_traded, n_failed,
                            )
                        if mis_expired and n_failed:
                            logger.warning(
                                "BROKER-RECONCILE %s LEG-FATE UNRELIABLE "
                                "(EXPIRED-BUT-REALIZED): IBKR realized %d "
                                "position(s) we booked as EXPIRED %s — but %d "
                                "entry attempt(s) FAILED and were unwound "
                                "today, and an unwound leg realizes at the "
                                "broker while appearing in no table of ours. "
                                "If those strikes are the unwound ones this is "
                                "EXPECTED and not a booking error (2026-11-30: "
                                "1 failure, 1 key; 2026-12-04: 2 failures, 3 "
                                "keys — both exact matches). Their strikes "
                                "cannot be subtracted, so this set cannot "
                                "distinguish the two causes. NOT a clearance: "
                                "cross-check against the unwind lines in the "
                                "log before dismissing it.",
                                date_str, len(mis_expired), mis_expired,
                                n_failed,
                            )
                        elif mis_expired:
                            logger.error(
                                "BROKER-RECONCILE %s LEG-FATE MISMATCH "
                                "(EXPIRED-BUT-REALIZED): IBKR realized %d "
                                "position(s) we booked as EXPIRED %s. "
                                "Expected: zero. A traded close was booked as "
                                "a worthless expiry — the 2026-10-14 family. "
                                "ZERO entry attempts failed today, so the "
                                "unwound-leg confound is ABSENT and this is a "
                                "real booking error, not noise. This "
                                "prediction was 16/16 on 2026-11-13.",
                                date_str, len(mis_expired), mis_expired,
                            )
                        if not (mis_expired or mis_traded):
                            logger.info(
                                "BROKER-RECONCILE %s LEG-FATE OK: all %d traded "
                                "and %d expired position(s) agree with IBKR.",
                                date_str, len(fate["traded_keys"]),
                                len(fate["expired_keys"]),
                            )
            except Exception as _be:  # noqa: BLE001 — diagnostic only
                logger.info(
                    "BROKER-RECONCILE %s: per-leg breakdown unavailable (%s)",
                    date_str, _be,
                )
            return out
        except Exception as e:
            # Never let a diagnostic disturb settlement.
            logger.info("BROKER-RECONCILE %s skipped (%s)", date_str, e)
            return {"skipped": "error", "error": str(e)}

    def _metrics_epoch_date(self) -> Optional[str]:
        """The date this variant's lifetime record starts, or None for "all of it".

        Set via ``strategy.metrics_epoch_date`` when a variant's RULES change
        enough that its earlier days were produced by a different strategy.
        Variant E is the first user: its low-IV gate moved from an absolute
        ``VIX <= 22`` to the percentile its source actually describes on
        2026-09-24, so days either side of that answer different questions and
        averaging them answers neither.

        Returns a ``YYYY-MM-DD`` string or None. A malformed value is ignored
        rather than raised on — this sits in the settlement path, and a typo in
        a config should not cost a night's reconciliation.
        """
        # `getattr`, not attribute access: this is called from inside
        # `_reconcile_cumulative_metrics_from_db`, whose broad `except Exception`
        # would turn a missing attribute into a SILENT no-op of the entire
        # self-heal — the drift guard would stop running and nothing would say
        # so. A missing config means "no epoch", which is the prior behaviour.
        cfg = getattr(self, "strategy_config", None) or {}
        raw = str(cfg.get("metrics_epoch_date", "") or "").strip()
        if not raw:
            return None
        try:
            datetime.strptime(raw, "%Y-%m-%d")
        except ValueError:
            logger.warning(
                "metrics_epoch_date %r is not YYYY-MM-DD — ignoring it and "
                "counting the full history.", raw)
            return None
        return raw

    def _archive_pre_epoch_metrics(self) -> None:
        """Move the pre-epoch lifetime totals aside, ONCE, before the cutover.

        The earlier era is preserved rather than deleted — it was real, it cost
        real dry-run observation time, and a record that simply vanishes invites
        the question of what else quietly vanished. It moves to a ``pre_epoch``
        block in the metrics file, stamped with the epoch that retired it, and
        the live counters start from zero.

        Idempotent: once ``pre_epoch`` exists it is never rewritten, so a restart
        cannot archive an already-zeroed set of counters over the real one.

        ``pre_epoch.cumulative_pnl`` is the retired era's OWN total (schema 2);
        the pre-rebase lifetime, which also contains post-epoch days, is kept
        separately as ``lifetime_pnl_at_archive``. Blocks without ``schema``
        were written by schema 1, where ``cumulative_pnl`` held the lifetime.
        """
        epoch = self._metrics_epoch_date()
        cm = self.cumulative_metrics
        if not epoch or cm.get("pre_epoch"):
            return
        prior = [r for r in cm.get("daily_returns", [])
                 if str(r.get("date", "")) < epoch]
        lifetime_at_archive = round(float(cm.get("cumulative_pnl", 0.0) or 0.0), 2)
        if not prior and not lifetime_at_archive:
            return                      # nothing to archive; a fresh variant
        # `cumulative_pnl` here is the RETIRED ERA's own P&L — the sum of the
        # days being archived. It is NOT the pre-rebase lifetime: that figure
        # includes post-epoch days too, and storing it under this key (which is
        # what schema 1 did) overstated or understated the retired era by
        # exactly the post-epoch total, while `days` counted only prior days.
        # On variant B that read "+$17,609.37 over 46 days" for an era that
        # actually made +$19,429.47 — a wrong number AND a wrong per-day
        # average. The old value is kept under `lifetime_pnl_at_archive` so
        # nothing is lost, and `schema` lets a reader tell the two apart.
        prior_sum = round(sum(float(r.get("net_pnl", 0.0) or 0.0) for r in prior), 2)
        cm["pre_epoch"] = {
            "schema": 2,
            "retired_on": epoch,
            "reason": "strategy rules changed; earlier days are a different strategy",
            "cumulative_pnl": prior_sum,
            "lifetime_pnl_at_archive": lifetime_at_archive,
            # ⚠️ These four, plus total_credit_collected, are the LIFETIME values
            # at archive time — NOT the retired era's own, the way `cumulative_pnl`
            # is since schema 2. They cannot be derived from `daily_returns` (its
            # rows carry no entry or stop counts), so splitting them needs the DB
            # and is deliberately not attempted here. Read them as "the counters
            # as they stood when the epoch landed"; for the retired era's own
            # counts, query trade_entries/trade_stops with `date < retired_on`.
            "total_entries": int(cm.get("total_entries", 0) or 0),
            # ADDED 2026-10-13. The zero-list below has always included
            # total_credit_collected while this block did not, so the one counter
            # that was never archived was silently DESTROYED at every cutover —
            # against this function's own promise that the earlier era is
            # "preserved rather than deleted". Found on B, whose pre_epoch block
            # has no credit figure at all for 326 archived entries.
            "total_credit_collected": round(float(cm.get("total_credit_collected", 0.0) or 0.0), 2),
            "total_stops": int(cm.get("total_stops", 0) or 0),
            "winning_days": int(cm.get("winning_days", 0) or 0),
            "losing_days": int(cm.get("losing_days", 0) or 0),
            # rows ARCHIVED, which can undercount actual trading days: a
            # no-trade day may be absent from daily_returns entirely.
            "days": len(prior),
            "daily_returns": prior,
        }
        # ⚠️ EVERY counter zeroed here MUST have a re-derivation in
        # `_reconcile_cumulative_metrics_from_db`, or the zeroing is permanent:
        # this runs once, that runs every settlement. total_entries and
        # total_credit_collected sat in this list with no re-derivation from
        # 2026-09-24 to 2026-10-13 and were wrong by 13.7x on B. Add to both.
        for k, zero in (("cumulative_pnl", 0.0), ("total_entries", 0),
                        ("total_credit_collected", 0.0), ("total_stops", 0),
                        ("double_stops", 0), ("winning_days", 0), ("losing_days", 0)):
            cm[k] = zero
        cm["daily_returns"] = [r for r in cm.get("daily_returns", [])
                               if str(r.get("date", "")) >= epoch]
        logger.warning(
            "METRICS-EPOCH: lifetime record restarted at %s. Prior era archived "
            "under 'pre_epoch' ($%.2f over %d recorded days; lifetime at archive "
            "was $%.2f) — preserved, not deleted.",
            epoch, cm["pre_epoch"]["cumulative_pnl"], cm["pre_epoch"]["days"],
            cm["pre_epoch"]["lifetime_pnl_at_archive"])
        self._save_cumulative_metrics(trading_date=epoch)

    def _reconcile_cumulative_metrics_from_db(self, date_str: str) -> None:
        """SELF-HEAL the cumulative metrics (hydra_metrics.json) from the authoritative
        daily_summaries — the ROOT-CAUSE fix for metrics-vs-DB drift (2026-07-20 audit:
        B metrics $11,053 vs DB $4,828).

        WHY IT DRIFTED: _book_daily_cumulative accumulates cumulative_pnl and each
        daily_returns row's net_pnl INCREMENTALLY and IDEMPOTENTLY-BY-DATE, so a day
        booked with a corrupted total (stale-SPX settlement days like 07-06) or BEFORE
        a later DB correction (a manual scrub/fix) is NEVER re-reconciled — the metrics
        file and the reconciled DB drift apart forever, silently. daily_summaries is the
        per-day-reconciled source of truth, so here — every settlement, after the DB
        write — we re-derive cumulative_pnl + per-day net_pnl + win/loss from it. That
        makes the metrics file a SELF-HEALING derived view: any drift (past correction,
        corruption, restart-timing) is corrected on the next close and cannot accumulate.
        net_pnl/total_stops/double_stops/total_entries/total_credit_collected are all
        DB-authoritative; capital_deployed/contracts stay metrics-only (return_pct is
        re-derived). No-op when already consistent (the normal case).

        EXTENDED 2026-09-02: total_stops/double_stops re-derived from trade_stops too.
        A follow-up fleet-wide audit found C's total_stops stuck at 7 in the metrics
        file while trade_stops actually held 29 rows — the 2026-07-20 pass above only
        ever reconciled cumulative_pnl/daily_returns/win-loss, never the stop counters,
        which _book_daily_cumulative increments via the EXACT same "increment once,
        idempotent-by-date, never revisited" pattern that caused the original
        cumulative_pnl drift. Root cause of C's specific gap: _book_daily_cumulative
        only ever increments these from daily_state.call/put_stops_triggered, which
        _execute_stop_loss sets — but Brandon's take-profit/GEX-breach exits and the
        shared MKT-018/047 early-close/flatten path all close a position through
        _close_entry_early instead, which writes a real trade_stops row (via
        _record_stop_to_db) but never touches those counters. "Genuine stop" here uses
        the same definition shared/sheets_db_shim.py already established for HOMER/
        HERMES/CLIO: exit_reason IN ('stop_loss','gex_breach') — excludes take_profit
        (a win, not a stop) and early_close/EOD flattens (not stops). Legacy rows
        written before the v11 exit_reason migration (NULL) fall back to net_pnl < 0,
        matching what those rows always meant at the time (Brandon's TP/breach paths
        didn't exist yet, so every pre-v11 trade_stops row IS a real stop-loss).

        EXTENDED 2026-10-13: total_entries/total_credit_collected re-derived from
        trade_entries too. The text above used to justify excluding them with "no
        confirmed drift found there" — that premise was false, and the mechanism is
        in this same file. `_archive_pre_epoch_metrics` ZEROES SEVEN counters at the
        epoch cutover; this function restores FIVE of them (cumulative_pnl,
        total_stops, double_stops, winning_days, losing_days). The two it did not
        restore were exactly these, so for any variant with a `metrics_epoch_date`
        the zeroing was PERMANENT and the counters silently came to mean "since the
        archive ran" — a date that appears nowhere, and is not the epoch. Measured
        fleet-wide 2026-10-13, epoch-honoured: B 9 entries / $3,522.50 against 123 /
        $39,887.50 in the DB (13.7x), C 3 / $927.50 against 77 / $19,962.50 (25.7x),
        bl 0 / $0 against 1 / $125. The confirming control is G: it has NO epoch, was
        therefore never archived, and its counters are exact (60 = 60,
        $15,867.70 = $15,867.70). B's archive fired once, on 2026-10-06, and its
        `pre_epoch.total_entries` holds 326 — so the live 9 counts only the four
        settlements since.

        This is the THIRD defect in the "increment once, idempotent-by-date, never
        revisited" family (cumulative_pnl 2026-07-20, the stop counters 2026-09-02,
        these two now). All seven zeroed counters are DB-derived from here as of
        today, which closes the class rather than this instance: a future counter
        added to the archive's zero-list and not to a re-derivation here would be the
        same bug a fourth time, so add it in both places."""
        if not self._data_recorder:
            return
        try:
            import sqlite3 as _sqlite
            con = _sqlite.connect(f"file:{self._data_recorder.db_path}?mode=ro", uri=True)
            # FIDELITY EPOCH (2026-09-24). A variant whose RULES changed is,
            # for measurement purposes, a different strategy — its earlier days
            # were produced by something else and averaging the two eras answers
            # no question anyone has. `metrics_epoch_date` starts the lifetime
            # count at that cutover.
            #
            # It has to be applied HERE, not by zeroing hydra_metrics.json: this
            # function re-derives cumulative_pnl from the FULL daily_summaries
            # table on every settlement, so a hand-reset file is silently undone
            # on the next close. Filtering the source is the only reset that
            # survives its own self-heal.
            #
            # Pre-epoch rows are never deleted — they stay in the DB, and the
            # archived totals stay in the metrics file under `pre_epoch` — so the
            # earlier era remains auditable rather than disappearing.
            epoch = str(self._metrics_epoch_date() or "")
            _where = " WHERE date >= ?" if epoch else ""
            _args = (epoch,) if epoch else ()
            db = {r[0]: round((r[1] or 0.0), 2)
                  for r in con.execute(
                      "SELECT date, net_pnl FROM daily_summaries" + _where, _args)}
            _STOP_FILTER = (
                "(exit_reason IN ('stop_loss','gex_breach') "
                "OR (exit_reason IS NULL AND net_pnl < 0))"
            )
            _stop_epoch = (" AND date >= ?" if epoch else "")
            db_total_stops = con.execute(
                f"SELECT COUNT(*) FROM trade_stops WHERE {_STOP_FILTER}{_stop_epoch}",
                _args,
            ).fetchone()[0]
            db_double_stops = con.execute(
                "SELECT COUNT(*) FROM (SELECT date, entry_number FROM trade_stops "
                f"WHERE {_STOP_FILTER}{_stop_epoch} GROUP BY date, entry_number "
                "HAVING COUNT(DISTINCT side) = 2)",
                _args,
            ).fetchone()[0]
            # The LAST TWO counters the epoch archive zeroes (2026-10-13). See
            # the EXTENDED-2026-10-13 note in the docstring for why these were
            # excluded before and what falsified that.
            # Wrapped on ITS OWN, and that is the point: the broad
            # `except Exception` around this whole method turns any raise into
            # "the drift guard did NOT run" for EVERY field at once. Without
            # this try, a database simply lacking the trade_entries table took
            # down the cumulative_pnl and stop-counter heals too — i.e. a new,
            # lower-priority read becoming an outage of the ones that already
            # worked. Caught by tests/test_metrics_epoch_2026_09_24.py on the
            # day this query was added. A newer read must never be able to
            # break an older heal.
            try:
                db_entries, db_credit = con.execute(
                    "SELECT COUNT(*), COALESCE(SUM(total_credit), 0.0) "
                    "FROM trade_entries" + _where, _args).fetchone()
                db_entries = int(db_entries or 0)
                db_credit = round(float(db_credit or 0.0), 2)
                entries_readable = True
                # SAME-DAY RECORDING GAP (2026-10-13). TODAY only — deliberately
                # not the whole era, so this is silent unless a row actually went
                # missing today. An era-wide version would WARN every settlement
                # forever over historical gaps, and a per-settlement warning
                # nobody can clear is how logs get ignored.
                _gap = con.execute(
                    "SELECT COALESCE((SELECT entries_placed FROM daily_summaries "
                    "WHERE date = ?), 0), (SELECT COUNT(*) FROM trade_entries "
                    "WHERE date = ?)", (date_str, date_str)).fetchone()
                today_placed, today_rows = int(_gap[0] or 0), int(_gap[1] or 0)
            except Exception as _entry_exc:
                logger.warning(
                    "METRICS-RECONCILE %s: trade_entries unreadable (%s: %s) — "
                    "total_entries/total_credit_collected left untouched; the "
                    "cumulative_pnl and stop-counter heals still ran.",
                    date_str, type(_entry_exc).__name__, _entry_exc)
                db_entries, db_credit, entries_readable = 0, 0.0, False
                today_placed, today_rows = 0, 0
            con.close()
            if not db:
                return
            cm = self.cumulative_metrics
            dr = cm.get("daily_returns", [])
            corrected = 0
            for row in dr:
                d = row.get("date")
                if d in db and abs(float(row.get("net_pnl", 0.0)) - db[d]) > 0.01:
                    row["net_pnl"] = db[d]
                    cap = row.get("capital_deployed", 0) or 0
                    if cap > 0:
                        row["return_pct"] = db[d] / cap
                    corrected += 1
            db_cum = round(sum(db.values()), 2)   # authoritative lifetime total
            old_cum = round(float(cm.get("cumulative_pnl", 0.0)), 2)
            drift = round(db_cum - old_cum, 2)
            old_stops = int(cm.get("total_stops", 0) or 0)
            old_double_stops = int(cm.get("double_stops", 0) or 0)
            stops_drift = (db_total_stops != old_stops) or (db_double_stops != old_double_stops)
            old_entries = int(cm.get("total_entries", 0) or 0)
            old_credit = round(float(cm.get("total_credit_collected", 0.0) or 0.0), 2)
            # GUARD — an empty table is not a zero. D, E and H record their
            # entries in their OWN database (dc_calendar.db / long_strangle.db),
            # so `trade_entries` in THIS db is structurally empty for them: 0
            # rows means "not my table", not "no entries". Measured 2026-10-13:
            # D's metrics hold 1 entry and H's 2, against 0 rows here, while
            # their daily_summaries hold 84 and 14 days. Re-deriving blind would
            # destroy both counts to "fix" a variant that was never broken.
            # Same trap as the alert DLQ (2026-10-07): an absent signal is
            # indistinguishable from a zero one, so never infer from absence.
            # Heal only when the table has rows, or when both sides already
            # agree at zero (a fresh variant, where writing 0 over 0 is a no-op).
            entries_healable = entries_readable and (
                db_entries > 0 or (old_entries == 0 and old_credit == 0.0))
            entries_drift = entries_healable and (
                db_entries != old_entries or abs(db_credit - old_credit) > 0.01)
            if not (corrected or abs(drift) > 0.01 or stops_drift or entries_drift):
                # SAY SO WHEN IT IS CLEAN. Until 2026-09-30 this branch was
                # silent, so an absence of METRICS-RECONCILE lines meant either
                # "ran, nothing to do" or "never ran at all" — and those are
                # opposite facts. A/B/C drifted for weeks while producing no
                # line, and the ambiguity is why nobody could tell. One INFO
                # line per variant per settlement is a cheap price for making
                # silence mean something.
                logger.info(
                    "METRICS-RECONCILE %s: clean — metrics agree with the DB "
                    "(cumulative_pnl $%.2f, %d daily_returns rows, %d summary days, "
                    "%d entries, $%.2f credit).",
                    date_str, db_cum, len(dr), len(db), old_entries, old_credit)
            if corrected or abs(drift) > 0.01 or stops_drift or entries_drift:
                logger.warning(
                    "METRICS-RECONCILE %s: self-healed from daily_summaries/trade_stops/"
                    "trade_entries — corrected %d daily_returns net_pnl; cumulative_pnl "
                    "$%.2f -> $%.2f (drift $%.2f); total_stops %d -> %d; double_stops "
                    "%d -> %d; total_entries %d -> %s; total_credit_collected $%.2f -> %s. "
                    "Root-cause guard active.",
                    date_str, corrected, old_cum, db_cum, drift,
                    old_stops, db_total_stops, old_double_stops, db_double_stops,
                    old_entries,
                    db_entries if entries_healable else "(held: trade_entries empty)",
                    old_credit,
                    f"${db_credit:.2f}" if entries_healable else "(held: trade_entries empty)",
                )
                cm["cumulative_pnl"] = db_cum
                cm["total_stops"] = db_total_stops
                cm["double_stops"] = db_double_stops
                if entries_healable:
                    cm["total_entries"] = db_entries
                    cm["total_credit_collected"] = db_credit

            # RECORDING GAP: today's summary counted more entries than
            # trade_entries actually holds, i.e. an entry happened and its row
            # did not get written. Worth its own line because the counters can
            # no longer reveal it: before 2026-10-13 a metrics-vs-DB divergence
            # was a weak hint a row had been lost, and making total_entries
            # DB-authoritative removed that hint by construction.
            #
            # Found three historical instances by ad-hoc query, none live: A on
            # 2026-03-20 (5 vs 3) and 2026-04-09 (3 vs 2), both Saxo-era; F on
            # 2026-09-14 (1 vs 0), before its accounting fix; and B on
            # 2026-06-05 (4 vs 0), where EVERY other table is also empty for
            # that day including market_ticks — a HOMER-backfilled day, not a
            # lost entry. Every variant's measured (post-epoch) era is clean, so
            # this is defence in depth, not a fix for an active bug.
            #
            # Gated on `db_entries > 0`: D/E/H record entries in their own
            # databases and hold no trade_entries rows at all, so without this
            # they would warn every single settlement. Cost of the gate: a gap
            # on a variant's very FIRST entry day is invisible, because that
            # case is indistinguishable from "different recorder".
                # win/loss over the reconciled per-day rows (trading days only)
                if epoch:
                    # Keep win/loss on the SAME era as cumulative_pnl. Counting
                    # pre-epoch days here while excluding their P&L above would
                    # produce a win rate for one strategy over another's days.
                    dr = [r for r in dr if str(r.get("date", "")) >= epoch]
                    cm["daily_returns"] = dr
                cm["winning_days"] = sum(1 for r in dr if float(r.get("net_pnl", 0)) >= 0)
                cm["losing_days"] = sum(1 for r in dr if float(r.get("net_pnl", 0)) < 0)
                self._save_cumulative_metrics(trading_date=date_str)

            # Outside the heal branch ON PURPOSE: a recording gap can exist on a
            # day whose metrics agree with the DB perfectly, so gating this on
            # "a heal happened" would miss exactly the quiet cases it is for.
            if entries_readable and db_entries > 0 and today_placed > today_rows:
                logger.warning(
                    "RECORDING-GAP %s: daily_summaries says %d entr(ies) placed "
                    "today but trade_entries holds %d row(s) for the date — an "
                    "entry is missing from the per-trade record. P&L totals are "
                    "unaffected (they come from daily_summaries), but per-entry "
                    "analysis, slot attribution and total_credit_collected all "
                    "undercount by the missing row(s).",
                    date_str, today_placed, today_rows)
        except Exception as e:
            # WAS logger.debug until 2026-09-30. The bot runs at INFO, so a
            # self-heal that threw would be completely silent.
            #
            # ⚠️ CORRECTION, same day: I first claimed the guard "has been
            # failing silently for three weeks". THAT WAS WRONG. It works. At
            # 16:00:35 that very afternoon it self-healed A, B and C — B's
            # cumulative_pnl 22,012.32 -> 24,103.72 — exactly as designed.
            #
            # What actually happened: I created the drift MYSELF that morning
            # (identity repairs on A and C, the 05-29 phantom backfill on B),
            # measured it at 14:00, saw no METRICS-RECONCILE lines, and inferred
            # a broken guard. It had simply not reached the close yet, and it
            # only logged when it corrected something — so a quiet run and a run
            # that never happened looked identical.
            #
            # That ambiguity is the real defect, and it is what the two changes
            # here fix: a failure is now loud, and a CLEAN run says so. The
            # premise was wrong; the fix is still right.
            logger.warning(
                "METRICS-RECONCILE %s FAILED (non-fatal, but the drift guard "
                "did NOT run): %s: %s", date_str, type(e).__name__, e,
                exc_info=True)

    def _get_spx_price_minutes_ago(self, minutes: int) -> float:
        """Get SPX price from approximately N minutes ago using heartbeat price history."""
        target_time = get_us_market_time() - timedelta(minutes=minutes)
        best_price = 0.0
        best_diff = float('inf')
        for ts, price in self.market_data.price_history:
            diff = abs((ts - target_time).total_seconds())
            if diff < best_diff:
                best_diff = diff
                best_price = price
        return best_price if best_diff < minutes * 60 * 2 else 0.0  # reject if too far off

    def _skip_require_both_sides(self, entry, entry_num: int, source: str,
                                 est_call: float = 0.0, est_put: float = 0.0) -> str:
        """require-both-sides (one_sided_entries_enabled=false): skip an entry that
        would be placed one-sided, from ANY source (credit-gate / E6 conditional /
        the Brandon GEX strike-adjuster). Mirrors the MKT-010 clean-skip pattern so
        the entry is recorded as a SKIP (not a failed retry). Returns the skip msg.

        `est_call`/`est_put` are the MKT-011 credit estimates **in cents**, and they
        matter more than they look: this site records the GEX vetoes, and the
        counterfactual in `scripts/analyze_skipped_entry_outcomes.py` values an
        UNBREACHED veto at the credit it would have kept. Without them every
        unbreached row models as exactly $0.00 — which reads as "vetoing cost us
        nothing" rather than "we don't know", and silently flatters the gate.
        Measured 2026-09-12: the first 3 GEX vetoes with strikes all modelled $0."""
        logger.warning(
            f"REQUIRE-BOTH-SIDES: Entry #{entry_num} would be one-sided ({source}) — "
            f"SKIPPING (one_sided_entries_enabled=false)"
        )
        self._log_safety_event(
            "REQUIRE_BOTH_SIDES_SKIP",
            f"Entry #{entry_num} - one-sided ({source}) → skip (require both sides)",
            "Skipped - Require Both Sides",
        )
        self.daily_state.entries_skipped += 1
        self.daily_state.credit_gate_skips += 1
        self._entry_in_progress = False
        self._current_entry = None
        self.state = MEICState.MONITORING
        self._next_entry_index += 1
        _src_expl = {
            "call-only": "the put spread didn't have enough premium, so only a call "
                         "spread would have been placed",
            "put-only": "the call spread didn't have enough premium, so only a put "
                        "spread would have been placed",
            "GEX-skip": "one short strike sat inside a gamma-acceleration zone "
                        "(where dealer hedging tends to amplify moves), so the GEX "
                        "strike-adjuster dropped that side (GEX accel-zone skip)",
        }.get(source, source)
        self._record_skipped_entry(
            entry_num,
            f"Skipped — this entry would have placed only ONE spread, but we require "
            f"a full iron condor (both a call spread AND a put spread). Single-sided "
            f"entries have negative expectancy and a naked-short tail risk, so we "
            f"don't take them (require-both-sides). Cause: {_src_expl}.",
            proposed_entry=entry,
            est_call=est_call,
            est_put=est_put,
        )
        return f"Entry #{entry_num} skipped - require both sides ({source})"

    def _skip_degraded_entry(self, entry, entry_num: int, reason: str) -> str:
        """Clean-skip an entry aborted upstream for degraded/unreliable data — the
        Brandon delta-target floor (under-hydrated Polygon chain → near-worthless
        far-OTM strikes, 2026-07-17) or the dry-run net-credit-floor honesty check.
        Mirrors _skip_require_both_sides / the MKT-010 clean-skip so the entry is
        recorded as a SKIP (not a failed retry)."""
        logger.warning(f"DEGRADED-DATA SKIP: Entry #{entry_num} — {reason}")
        self._log_safety_event(
            "DEGRADED_DATA_SKIP",
            f"Entry #{entry_num} - {reason}",
            "Skipped - Degraded Data",
        )
        self.daily_state.entries_skipped += 1
        self.daily_state.credit_gate_skips += 1
        self._entry_in_progress = False
        self._current_entry = None
        self.state = MEICState.MONITORING
        self._next_entry_index += 1
        # v15 telemetry: the Brandon delta-target floor stashes hydration/delta
        # values on `entry` when it sets abort_entry_reason (see
        # bots/hydra/brandon/strategy.py) — thread them through if present.
        # None for any other degraded-data-skip caller (e.g. the dry-run
        # net-credit-floor honesty check), which is the correct "not
        # applicable" value for those columns.
        self._record_skipped_entry(
            entry_num, reason, proposed_entry=entry,
            hydration_pct=getattr(entry, "abort_entry_hydration_pct", None),
            achieved_delta=getattr(entry, "abort_entry_achieved_delta", None),
            target_delta=getattr(entry, "abort_entry_target_delta", None),
            delta_floor=getattr(entry, "abort_entry_delta_floor", None),
        )
        return f"Entry #{entry_num} skipped - degraded data"

    # OVERRIDE: Entry initiation with trend detection
    # =========================================================================

    def _initiate_entry(self) -> str:
        """
        Initiate an entry with trend-based decision making.

        Overrides MEICStrategy._initiate_entry() to:
        1. Check trend signal before entry
        2. Place one-sided spread if trending
        3. Place full IC if neutral
        4. Record skipped entries with reason + send Telegram alert (v1.16.0)

        Returns:
            str: Description of action taken
        """
        entry_num = self._next_entry_index + 1
        logger.info(f"HYDRA: Initiating Entry #{entry_num} of {self._effective_total_entry_count()}")

        # L-M8: VIX freshness gate. VIX drives spread width, the VIX-regime
        # credit floors, AND the stop buffer for THIS entry; a frozen VIX
        # silently mis-sizes all of them. is_vix_stale() existed but had zero
        # callers. Warn + attempt a refresh so a stale VIX is visible rather
        # than silent. We warn (not skip) — a missed entry is worse than a
        # slightly-stale VIX, and the refresh usually recovers it.
        try:
            if self.market_data.is_vix_stale():
                logger.warning(
                    f"L-M8: VIX appears STALE at Entry #{entry_num} sizing "
                    f"(VIX={self.current_vix:.1f}); refreshing market data first"
                )
                self._update_market_data()
                if self.market_data.is_vix_stale():
                    logger.warning(
                        f"L-M8: VIX STILL stale after refresh "
                        f"(VIX={self.current_vix:.1f}) — entry sizing may be off; "
                        f"proceeding"
                    )
        except Exception as exc:
            _swallow.note("market.vix_staleness", exc, logger, "L-M8 VIX staleness check failed")

        # Directional pivot pre-entry gate (directional_pivot, introduced 2026-05-01).
        # Before any other filters run (including the calm-entry delay), check
        # whether SPX has already moved >= threshold from session open. If so,
        # mark the entry DEFERRED and watch the band for re-entry up to
        # `pre_entry_defer_minutes`. The bot returns from `_initiate_entry`
        # immediately on "deferred" or "skipped:..." paths, so we don't burn
        # 5 minutes in the calm-entry waiter on entries we're about to defer
        # or cascade-skip. When the gate returns None, normal placement
        # proceeds (which is also what happens when the band is re-entered
        # within the defer window — del self.daily_state.deferred_entries[idx]
        # has already cleared the marker by then).
        pivot_gate = self._apply_directional_pivot_pre_entry_gate(entry_num)
        if pivot_gate == "deferred":
            return f"Entry #{entry_num} deferred — directional bias active"
        if pivot_gate and pivot_gate.startswith("skipped:"):
            reason = pivot_gate.split("skipped:", 1)[1]
            self.daily_state.entries_skipped += 1
            self._next_entry_index += 1
            self._record_skipped_entry(entry_num, reason, send_alert=True)
            return f"Entry #{entry_num} skipped — {reason}"

        # MKT-043: Calm entry filter — delay if SPX moving fast.
        # CRITICAL: refresh prices and check stops during delay to avoid
        # blocking stop monitoring (audit Bug #3).
        if (self.calm_entry_lookback_min is not None
                and self.calm_entry_threshold_pts is not None
                and self.calm_entry_max_delay_min is not None):
            import time as _time
            # MKT-043 forensic fix: cap the calm wait so it can't consume the
            # whole entry window — leave CALM_PLACEMENT_HEADROOM_SEC for the
            # actual order placement (+ a retry). The wait previously equalled
            # the 5-min window, so an entry that needed a retry hit "window
            # expired" and never placed.
            max_delay_sec = self.calm_entry_max_delay_min * 60
            _win_left = self._entry_window_remaining_sec()
            if _win_left is not None:
                max_delay_sec = min(
                    max_delay_sec,
                    max(0.0, _win_left - CALM_PLACEMENT_HEADROOM_SEC),
                )
            if max_delay_sec < 10:
                _left_disp = (
                    f"{_win_left:.0f}s left" if _win_left is not None else "n/a"
                )
                logger.info(
                    f"MKT-043 E#{entry_num}: window headroom too low "
                    f"({_left_disp}) for a calm wait — placing now"
                )
            waited = 0
            _first_log = True
            while waited < max_delay_sec:
                # Refresh prices so current_price and price_history stay fresh
                self._update_market_data()
                spx_now = self.current_price
                past_price = self._get_spx_price_minutes_ago(self.calm_entry_lookback_min)
                if spx_now > 0 and past_price > 0:
                    move = abs(spx_now - past_price)
                    if move <= self.calm_entry_threshold_pts:
                        if waited > 0:
                            logger.info(
                                f"MKT-043 E#{entry_num}: Market calmed after {waited}s delay "
                                f"(move {move:.1f}pt <= {self.calm_entry_threshold_pts}pt threshold)"
                            )
                        break  # calm enough, proceed
                    else:
                        if _first_log:
                            logger.info(
                                f"MKT-043 E#{entry_num}: SPX moving fast ({move:.1f}pt in {self.calm_entry_lookback_min}min "
                                f"> {self.calm_entry_threshold_pts}pt), waiting for calm..."
                            )
                            _first_log = False
                else:
                    break  # no price data, proceed anyway
                # Check stops for ALL active entries during the wait (Bug #3 fix)
                stop_result = self._check_stop_losses()
                if stop_result:
                    logger.warning(f"MKT-043 E#{entry_num}: Stop triggered during calm wait: {stop_result}")
                # Check if entry window is still open
                if not self._is_entry_time():
                    logger.info(f"MKT-043 E#{entry_num}: Entry window expired during calm wait")
                    break
                _time.sleep(10)
                waited += 10
            else:
                logger.info(
                    f"MKT-043 E#{entry_num}: Max delay {self.calm_entry_max_delay_min}min reached, entering anyway"
                )

        # Check trend signal (or reuse if recent)
        if self.recheck_each_entry or self._current_trend is None:
            trend = self._get_trend_signal()
        else:
            trend = self._current_trend
            logger.info(f"Using cached trend signal: {trend.value}")

        # Pre-entry checks from parent
        if self._has_orphaned_orders():
            logger.error(f"Entry #{entry_num} blocked by orphaned orders")
            self._next_entry_index += 1
            return f"Entry #{entry_num} skipped - orphaned orders blocking"

        is_halted, halt_reason = self._check_market_halt()
        if is_halted:
            logger.warning(f"MKT-005: Market halt detected - {halt_reason}")
            return f"Entry #{entry_num} delayed - {halt_reason}"

        has_bp, bp_message = self._check_buying_power()
        if not has_bp:
            logger.warning(f"ORDER-004: {bp_message}")
            self.daily_state.entries_skipped += 1
            self._next_entry_index += 1
            self._record_skipped_entry(entry_num, f"Insufficient margin: {bp_message}", send_alert=False)
            # Keep existing HIGH alert for margin (more urgent than generic skip)
            self.alert_service.send_alert(
                alert_type=AlertType.MAX_LOSS,
                title=f"Entry #{entry_num} Skipped - Insufficient Margin",
                message=bp_message,
                priority=AlertPriority.HIGH,
                details={"entry_number": entry_num, "reason": "margin"},
                contracts=self.contracts_per_entry,
            )
            return f"Entry #{entry_num} skipped - {bp_message}"

        # DATA-002: a feed we trade on is not real-time → do not OPEN anything.
        #
        # FIRST in the chain on purpose: every gate below reasons about prices,
        # so if the prices are 15-20 minutes old there is nothing downstream
        # worth evaluating. Exits are untouched — see `_market_data_degraded`.
        md_reason, _ = self._market_data_degraded()
        if md_reason:
            if not getattr(self, "_md_degraded_since", None):
                self._md_degraded_since = get_us_market_time().strftime(
                    "%Y-%m-%d %H:%M:%S")
            self._md_degraded_reason = md_reason
            self.daily_state.entries_skipped += 1
            self._next_entry_index += 1
            self._record_skipped_entry(entry_num, md_reason, send_alert=False)
            self._log_safety_event("DATA-002_DEGRADED_FEED",
                                   f"Entry #{entry_num}: {md_reason}")
            # ONE alert per degradation episode, not one per skip. The same
            # condition produced ~20,000 log lines a day in the 2026-11-02
            # incident; an alert channel cannot survive that, and an operator
            # who is paged 20,000 times is not paged at all.
            # ONLY THE LIVE SEAT NOTIFIES (2026-11-09). The feed is a SHARED
            # resource — one calypso-broker, one IBKR session, one set of
            # subscriptions — but every variant evaluates it independently, so
            # the first version sent one CRITICAL per variant per episode.
            # Measured live the morning it shipped: A and C both alerted at
            # their 10:45 slot and the remaining seven would have followed at
            # theirs, for up to NINE emails about one fact. Worse, they email
            # despite alerts.enabled=False, because CRITICAL bypasses that gate
            # by design — the safety property became a multiplier. And one of
            # them bounced: variant C still carries the `your@email.com`
            # placeholder.
            #
            # Every variant still BLOCKS — a dry-run shadow trading on 15-minute
            # old prices records garbage, which is its own kind of damage. Only
            # the seat holding real orders tells the operator about it.
            if self.dry_run:
                pass
            elif getattr(self, "_md_alert_episode", None) != self._md_degraded_since:
                self._md_alert_episode = self._md_degraded_since
                try:
                    self.alert_service.send_alert(
                        alert_type=AlertType.CRITICAL_INTERVENTION,
                        title="Trading HALTED — market data is not real-time",
                        message=(
                            f"{md_reason}\n\n"
                            f"New positions are blocked; exits still work.\n"
                            f"Degraded since: {self._md_degraded_since} ET\n\n"
                            f"Most likely cause: the IBKR market-data "
                            f"subscription has lapsed. IBKR turns market data "
                            f"OFF when the account cannot cover the monthly "
                            f"fee, and a paper account mirrors its parent's "
                            f"subscriptions. Check Account Management → "
                            f"Market Data Subscriptions."
                        ),
                        # CRITICAL so it EMAILS: _should_send_email is a pure
                        # priority check and emails CRITICAL only. A halt the
                        # operator does not see is a halt that lasts a week.
                        priority=AlertPriority.CRITICAL,
                        details={"entry_number": entry_num,
                                 "reason": "market_data_degraded",
                                 "since": self._md_degraded_since},
                        contracts=self.contracts_per_entry,
                    )
                except Exception as e:  # noqa: BLE001 — never break the skip path
                    logger.error("DATA-002: alert failed: %s", e)
            return f"Entry #{entry_num} skipped - {md_reason}"
        # Recovered: clear the episode so a future degradation alerts again.
        if getattr(self, "_md_degraded_reason", None):
            logger.info("DATA-002: market data is real-time again — entries "
                        "re-enabled (was degraded since %s)",
                        getattr(self, "_md_degraded_since", "?"))
            self._md_degraded_reason = None
            self._md_degraded_since = None

        # Anti-whipsaw filter: skip if SPX range > mult × expected daily move
        whipsaw_reason = self._check_whipsaw_filter()
        if whipsaw_reason:
            self.daily_state.entries_skipped += 1
            self._next_entry_index += 1
            self._record_skipped_entry(entry_num, whipsaw_reason, send_alert=True)
            self._log_safety_event("WHIPSAW_SKIP", f"Entry #{entry_num}: {whipsaw_reason}")
            return f"Entry #{entry_num} skipped - {whipsaw_reason}"

        # FOMC T+1 blackout (2026-04-19): skip ALL entries on the day after an
        # FOMC announcement. Backtest over 2025-01 → 2026-04 (9 T+1 days):
        #   trade normal (full IC):  -$900
        #   MKT-038 ON (call-only):  -$1,325
        #   skip entirely:            $0        → +$900 vs normal, +$1,325 vs MKT-038
        # Skip takes precedence over MKT-038 (call-only force).
        # Path-B (2026-04-27 fix): dry_run gate removed — dry mode must mirror
        # live strategy decisions. Order placement is gated separately at the
        # _execute_entry vs _simulate_entry fork (line ~4228).
        if (self.fomc_t1_skip_enabled
                and is_fomc_t_plus_one()
                and not self._force_normal_day()):
            self.daily_state.entries_skipped += 1
            self._next_entry_index += 1
            skip_reason = "FOMC T+1 blackout — skipping entry (A/B backtest: +$900 vs trade-normal, +$1,325 vs MKT-038)"
            self._record_skipped_entry(entry_num, skip_reason, send_alert=True)
            self._log_safety_event("FOMC_T1_SKIP", f"Entry #{entry_num}: T+1 blackout active")
            logger.info(f"FOMC T+1 skip: Entry #{entry_num} skipped — day after FOMC announcement")
            return f"Entry #{entry_num} skipped - FOMC T+1 blackout"

        self._entry_in_progress = True
        self.state = MEICState.ENTRY_IN_PROGRESS

        # ORDER-DBL-RETRY: scope the ambiguity to THIS entry's retries.
        #
        # Deliberately cleared here rather than left sticky. A later slot uses
        # different strikes, so re-placing there is not a duplicate of this
        # orphan — and a flag that persisted would let one transport blip
        # silently end the trading day, which is a new failure mode rather than
        # a fix. The cross-slot risk is already covered: the order is cancelled
        # if it resolves, handed to ORDER-008 (which blocks entries) if the
        # cancel fails, and POS-003 catches it if it fills anyway.
        self._ambiguous_placement = None

        # Entry retry loop
        last_error = None
        for attempt in range(ENTRY_MAX_RETRIES):
            try:
                if attempt > 0:
                    # ORDER-DBL-RETRY (2026-10-13). Checked BEFORE the retry is
                    # announced, because a retry after an unconfirmed placement
                    # is the duplicate. On 2026-10-12 the live seat's entry #7
                    # long call transport-failed; ORDER-DBL correctly refused
                    # the LEG retry, this loop re-placed the whole entry under
                    # fresh cOIDs, and POS-003 found the broker at 14 against
                    # our tracked 7 — an untracked position with no stop on it.
                    # Benign that time (a long wing on a 0DTE that cash-settled)
                    # but the same path on a SHORT leg is an untracked naked
                    # short, which is the one shape this bot must never hold.
                    #
                    # The pre-entry ORDER-008 gate (~60 lines above) cannot
                    # cover this: it runs ONCE per slot, before this loop.
                    #
                    # Losing the slot is the deliberate price. A missed entry
                    # costs its expected credit; a duplicate costs an unbounded,
                    # unmonitored position.
                    amb = getattr(self, "_ambiguous_placement", None)
                    if amb:
                        logger.critical(
                            f"Entry #{entry_num}: NOT retrying — a prior leg "
                            f"placement could not be confirmed "
                            f"(coid={amb.get('coid')}, leg={amb.get('leg')}, "
                            f"resolution={amb.get('resolved')}). Retrying would "
                            f"re-place a possibly-live order under a new cOID."
                        )
                        self._log_safety_event(
                            "ORDER_DBL_RETRY_BLOCKED",
                            f"Entry #{entry_num}: retry blocked after an "
                            f"unconfirmed placement (coid={amb.get('coid')}, "
                            f"resolution={amb.get('resolved')})",
                        )
                        last_error = "unconfirmed placement — entry abandoned"
                        break

                    logger.info(f"Entry #{entry_num} retry {attempt + 1}/{ENTRY_MAX_RETRIES}")
                    time.sleep(ENTRY_RETRY_DELAY_SECONDS)

                    if not self._is_entry_time():
                        logger.warning(f"Entry #{entry_num} window expired after {attempt} retries")
                        break

                    # Re-check trend on retry
                    if self.recheck_each_entry:
                        trend = self._get_trend_signal()

                # MKT-035 / Upday-035: Check conditional entries BEFORE any strike/API work
                # Conditional entries (6+) fire as call-only on down days or put-only on up days
                is_conditional = self._is_conditional_entry(entry_num)
                _downday_triggered = False
                _upday_triggered = False
                if is_conditional:  # Path-B (2026-04-27): dry_run gate removed
                    if self._is_downday_conditional_entry(entry_num):
                        # Downday-035: use dedicated conditional threshold (0.25%), not legacy 0.3%
                        _downday_triggered = self._check_conditional_downday_filter()
                    if self._is_upday_conditional_entry(entry_num) and not _downday_triggered:
                        _upday_triggered = self._check_upday_filter()
                    if not _downday_triggered and not _upday_triggered:
                        direction = "down" if self._is_downday_conditional_entry(entry_num) else "up"
                        logger.info(
                            f"Conditional Entry #{entry_num} — "
                            f"SPX did not meet {direction}-day threshold, skipping"
                        )
                        self.daily_state.entries_skipped += 1
                        self.daily_state.credit_gate_skips += 1
                        self._entry_in_progress = False
                        self._current_entry = None
                        self.state = MEICState.MONITORING
                        self._next_entry_index += 1
                        self._record_skipped_entry(
                            entry_num,
                            f"Skipped — this is a conditional afternoon entry that only "
                            f"fires on a {direction} day, and SPX didn't move enough "
                            f"{direction} from today's open to trigger it (conditional entry)."
                        )
                        return f"Entry #{entry_num} skipped - conditional (no trigger)"

                # Create extended entry object
                entry = HydraIronCondorEntry(entry_number=entry_num)
                entry.strategy_id = f"hydra_{get_us_market_time().strftime('%Y%m%d')}_entry{entry_num}"
                entry.trend_signal = trend
                # Fix #52: Set contract count for multi-contract support
                entry.contracts = self.contracts_per_entry
                self._current_entry = entry

                # Calculate strikes
                if not self._calculate_strikes(entry):
                    last_error = "Failed to calculate strikes"
                    continue

                # DEGRADED-DATA clean skip (2026-07-17): the Brandon delta-target
                # floor sets abort_entry_reason in _calculate_strikes when the
                # Polygon chain is under-hydrated and it picked near-worthless
                # far-OTM strikes. Skip cleanly here — before the credit gate
                # wastes an estimate on garbage — rather than retry (the chain
                # won't re-hydrate this tick).
                if getattr(entry, "abort_entry_reason", None):
                    return self._skip_degraded_entry(entry, entry_num, entry.abort_entry_reason)

                # Determine if this is a conditional entry (MKT-035 E6/E7) before tightening
                # so we can skip put tightening (saves API calls + main loop time)
                credit_gate_handled = False
                place_put_only = False  # v1.7.1: MKT-011 put-only conversion
                place_call_only = False  # MKT-035: call-only on down days
                original_trend = trend  # Save original trend for hybrid logic

                # Check MKT-038 (FOMC T+1) once here so we can skip put tightening.
                # Path-B (2026-04-27): dry_run gate removed — dry mode mirrors live decisions.
                # Dry-run force-normal-day bypasses this (data collection mode).
                is_fomc_t1 = (
                    self.fomc_t1_callonly_enabled
                    and is_fomc_t_plus_one()
                    and not self._force_normal_day()
                )

                # Base-entry down-day call-only: evaluate early so we can skip put tightening.
                # Only applies to base entries (not conditional slots), and not when FOMC T+1 already
                # forces call-only (avoids double-logging).
                # Path-B (2026-04-27): dry_run gate removed — dry mode mirrors live decisions.
                _base_downday_triggered = False
                if (not is_conditional and not is_fomc_t1
                        and self.base_entry_downday_callonly_pct is not None):
                    spx_ref = self.market_data.spx_open
                    if spx_ref and spx_ref > 0 and self.current_price > 0:
                        if (self.current_price - spx_ref) / spx_ref <= -self.base_entry_downday_callonly_pct:
                            _base_downday_triggered = True

                # MKT-020/MKT-022: Progressive OTM tightening
                # Path-B (2026-04-27): the `if not self.dry_run:` wrapper that
                # used to gate this block has been removed. Pre-Path-B, dry mode
                # used hardcoded fake credits so MKT-020/022's Saxo API calls
                # were considered wasteful. Path-B uses real Saxo prices, so
                # tightening MUST run in dry mode for strikes to land at viable
                # OTM positions instead of stuck at MKT-024's wide starting
                # multiplier (which gave us $0.05/share credit on E#1 at
                # 50pt spread on 2026-04-27).
                if not _upday_triggered:
                    # Skip call tightening for upday put-only entries (call side not placed)
                    self._apply_progressive_call_tightening(entry)
                if not is_conditional and not is_fomc_t1 and not _base_downday_triggered:
                    # Skip put tightening for downday call-only / FOMC T+1 / base-downday entries
                    self._apply_progressive_put_tightening(entry)
                elif _upday_triggered:
                    # Upday put-only: DO apply put tightening (we're placing the put side)
                    self._apply_progressive_put_tightening(entry)

                # MKT-045: Final snap — ensure all strikes exist in Saxo's chain.
                # Overlap adjustments inside MKT-020/MKT-022 use hardcoded 5pt
                # offsets that can land on non-existent far-OTM strikes.
                self._snap_entry_strikes_to_chain(entry)

                # Path-B (2026-04-27): the `if not self.dry_run:` wrapper that
                # used to gate this whole conditional-override block has been
                # removed. Dry mode must mirror live decisions, including
                # forcing one-sided entries on Downday-035 / Upday-035 /
                # Base-Downday days. Order placement is gated separately.
                if is_conditional and _downday_triggered:
                    # Conditional entry: down day confirmed → force call-only (Downday-035)
                    entry.call_only = True
                    entry.put_only = False
                    entry.put_side_skipped = True
                    entry.override_reason = "downday-035"
                    place_call_only = True
                    credit_gate_handled = True
                    logger.info(
                        f"Downday-035: Conditional Entry #{entry_num} — down day confirmed, "
                        f"placing CALL spread only"
                    )

                    # Still check call credit viability (with MKT-029 configurable floor)
                    # NOTE: do NOT zero put strikes yet — _estimate_entry_credit needs real
                    # strike values to look up UICs (zeroing causes estimation to fail → skip)
                    _, _, est_call, _, _ = self._check_credit_gate(entry)
                    call_floor = self.call_credit_floor  # MKT-029 floor (regime-overwritten to min - $0.10)
                    if est_call < call_floor:
                        logger.info(
                            f"Downday-035: Entry #{entry_num} call credit "
                            f"${est_call / 100:.2f} below floor — skipping"
                        )
                        self.daily_state.entries_skipped += 1
                        self.daily_state.credit_gate_skips += 1
                        self._entry_in_progress = False
                        self._current_entry = None
                        self.state = MEICState.MONITORING
                        self._next_entry_index += 1
                        self._record_skipped_entry(
                            entry_num,
                            f"Not enough premium on the call spread (${est_call / 100:.2f}, "
                            f"need ≥ ${call_floor / 100:.2f}) for this down-day, call-only "
                            f"afternoon entry. Skipped (credit gate).",
                            f"• Call est: ${est_call / 100:.2f} (floor ${call_floor / 100:.2f}, target ${self.min_viable_credit_per_side / 100:.2f})",
                            est_call=est_call
                        )
                        return f"Entry #{entry_num} skipped - call credit non-viable (Downday-035)"

                elif is_conditional and _upday_triggered:
                    # Up day confirmed → force put-only (Upday-035)
                    entry.put_only = True
                    entry.call_only = False
                    entry.call_side_skipped = True
                    entry.override_reason = "upday-035"
                    place_put_only = True
                    credit_gate_handled = True
                    logger.info(
                        f"Upday-035: Conditional Entry #{entry_num} — up day confirmed, "
                        f"placing PUT spread only"
                    )

                    # Check put credit viability (MKT-029 configurable floor)
                    _, _, _, est_put, _ = self._check_credit_gate(entry)
                    put_floor = self.put_credit_floor  # MKT-029 floor (regime-overwritten to min - $0.10)
                    if est_put < put_floor:
                        logger.info(
                            f"Upday-035: Entry #{entry_num} put credit "
                            f"${est_put / 100:.2f} below floor — skipping"
                        )
                        self.daily_state.entries_skipped += 1
                        self.daily_state.credit_gate_skips += 1
                        self._entry_in_progress = False
                        self._current_entry = None
                        self.state = MEICState.MONITORING
                        self._next_entry_index += 1
                        self._record_skipped_entry(
                            entry_num,
                            f"Not enough premium on the put spread (${est_put / 100:.2f}, "
                            f"need ≥ ${put_floor / 100:.2f}) for this up-day, put-only "
                            f"afternoon entry. Skipped (credit gate).",
                            f"• Put est: ${est_put / 100:.2f} (floor ${put_floor / 100:.2f}, target ${self.min_viable_credit_put_side / 100:.2f})",
                            est_put=est_put
                        )
                        return f"Entry #{entry_num} skipped - put credit non-viable (Upday-035)"

                else:
                    # Base entries: apply down-day call-only filter if triggered
                    if _base_downday_triggered:
                        spx_ref = self.market_data.spx_open  # already set above; re-read for log
                        move_pct = (self.current_price - spx_ref) / spx_ref * 100
                        entry.call_only = True
                        entry.put_only = False
                        entry.put_side_skipped = True
                        entry.override_reason = "base-downday"
                        place_call_only = True
                        credit_gate_handled = True
                        logger.info(
                            f"Base-Downday: Entry #{entry_num} — SPX {move_pct:+.2f}% vs open "
                            f"(threshold: -{self.base_entry_downday_callonly_pct * 100:.1f}%), "
                            f"placing CALL spread only"
                        )

                        # Check call credit viability (MKT-029 configurable floor)
                        _, _, est_call, _, _ = self._check_credit_gate(entry)
                        call_floor = self.call_credit_floor  # MKT-029 floor (regime-overwritten to min - $0.10)
                        if est_call < call_floor:
                            logger.info(
                                f"Base-Downday: Entry #{entry_num} call credit "
                                f"${est_call / 100:.2f} below floor — skipping"
                            )
                            self.daily_state.entries_skipped += 1
                            self.daily_state.credit_gate_skips += 1
                            self._entry_in_progress = False
                            self._current_entry = None
                            self.state = MEICState.MONITORING
                            self._next_entry_index += 1
                            self._record_skipped_entry(
                                entry_num,
                                f"Not enough premium on the call spread (${est_call / 100:.2f}, "
                                f"need ≥ ${call_floor / 100:.2f}) for this down-day call-only "
                                f"entry. Skipped (credit gate).",
                                f"• Call est: ${est_call / 100:.2f} (floor ${call_floor / 100:.2f}, target ${self.min_viable_credit_per_side / 100:.2f})",
                                est_call=est_call
                            )
                            return f"Entry #{entry_num} skipped - call credit non-viable (Base-Downday)"

                # MKT-038: Force call-only on T+1 after FOMC announcement
                if not credit_gate_handled and is_fomc_t1:
                    entry.call_only = True
                    entry.put_only = False
                    entry.put_side_skipped = True
                    entry.override_reason = "mkt-038"
                    place_call_only = True
                    credit_gate_handled = True
                    logger.info(
                        f"MKT-038: Entry #{entry_num} — FOMC T+1 (announcement yesterday), "
                        f"placing CALL spread only"
                    )

                    # Check call credit viability (MKT-029 configurable floor)
                    _, _, est_call, _, _ = self._check_credit_gate(entry)
                    call_floor = self.call_credit_floor  # MKT-029 floor (regime-overwritten to min - $0.10)
                    if est_call < call_floor:
                        logger.info(
                            f"MKT-038: Entry #{entry_num} call credit "
                            f"${est_call / 100:.2f} below floor — skipping"
                        )
                        self.daily_state.entries_skipped += 1
                        self.daily_state.credit_gate_skips += 1
                        self._entry_in_progress = False
                        self._current_entry = None
                        self.state = MEICState.MONITORING
                        self._next_entry_index += 1
                        self._record_skipped_entry(
                            entry_num,
                            f"Not enough premium on the call spread (${est_call / 100:.2f}, "
                            f"need ≥ ${call_floor / 100:.2f}) for the day-after-FOMC call-only "
                            f"entry. Skipped (credit gate).",
                            f"• Call est: ${est_call / 100:.2f} (floor ${call_floor / 100:.2f}, target ${self.min_viable_credit_per_side / 100:.2f})",
                            est_call=est_call
                        )
                        return f"Entry #{entry_num} skipped - call credit non-viable (MKT-038)"

                # MKT-011: Check minimum credit gate (only if MKT-035 didn't already handle)
                # Path-B (2026-04-27): dry_run gate removed — credit gate must
                # filter dry entries too, otherwise low-credit entries place
                # without the realistic skip behavior.
                if not credit_gate_handled:
                    gate_result, estimation_worked, est_call, est_put, nonviable_side = self._check_credit_gate(entry)

                    # Stash the MKT-011 per-contract estimates (in cents) so the
                    # realized-credit guard can optionally compare realized-vs-estimate
                    # (Rule 2). None when estimation failed → guard uses Rule 1 only.
                    entry._mkt011_est_call = est_call if estimation_worked else None
                    entry._mkt011_est_put = est_put if estimation_worked else None

                    if gate_result == "skip":
                        # Skip: both non-viable, MKT-032 VIX too high for put-only,
                        # or one side non-viable with one-sided entries disabled.
                        # Fix #79: Increment skip counters (was missing - all other skip paths have this)
                        self.daily_state.entries_skipped += 1
                        self.daily_state.credit_gate_skips += 1
                        self._entry_in_progress = False
                        self._current_entry = None
                        self.state = MEICState.MONITORING
                        self._next_entry_index += 1
                        # Determine specific skip reason for dashboard/alert.
                        skip_reason, skip_details = self._build_credit_gate_skip_message(
                            nonviable_side, est_call, est_put,
                            getattr(entry, "_mkt048_veto", None),
                        )
                        # proposed_entry (2026-09-11): keep the strikes this entry
                        # WOULD have used. `entry` is still in scope here even
                        # though self._current_entry was cleared above, so no
                        # reordering is needed. Found because today's entry #3
                        # was a credit-gate skip and recorded SC=None/SP=None —
                        # the morning's change wired only the GEX/require-both-
                        # sides and degraded-data paths, not this one.
                        self._record_skipped_entry(entry_num, skip_reason, skip_details,
                                                    est_call=est_call, est_put=est_put,
                                                    proposed_entry=entry)
                        return f"Entry #{entry_num} skipped - credit gate (MKT-011/MKT-032)"
                    elif gate_result == "call_only":
                        # MKT-011 retry: Before converting to call-only, try tightening
                        # the put 5pt closer to ATM and re-checking credit. MKT-022 may
                        # have found a borderline strike that moved in the 2s between scans.
                        # Capped at 2 iterations (10pt) to avoid blocking the main loop
                        # (each iteration fetches 4 quotes via REST API).
                        put_retry_succeeded = False
                        current_put_otm = abs(self.current_price - entry.short_put_strike)
                        min_put_floor = self.min_put_otm_distance  # 25pt floor
                        max_retries = 2
                        api_failures = 0

                        for retry_i in range(max_retries):
                            if current_put_otm <= min_put_floor:
                                break  # at floor, can't tighten more

                            # Tighten one strike-increment closer to ATM
                            entry.short_put_strike += self.strike_increment
                            entry.long_put_strike += self.strike_increment
                            current_put_otm = abs(self.current_price - entry.short_put_strike)

                            # Re-estimate credit at new strikes
                            _, est_put_retry = self._estimate_entry_credit(entry)
                            if est_put_retry <= 0:
                                api_failures += 1
                                if api_failures >= 2:
                                    break  # persistent API failure
                                continue  # transient failure, try next 5pt

                            logger.info(
                                f"MKT-011 retry {retry_i + 1}/{max_retries}: Put tightened to "
                                f"{current_put_otm:.0f}pt OTM (SP {entry.short_put_strike:.0f}), "
                                f"credit ${est_put_retry / 100:.2f}"
                            )

                            # Check with MKT-029 fallbacks
                            put_min = self.min_viable_credit_put_side
                            if est_put_retry >= put_min or est_put_retry >= (put_min - 10):
                                put_retry_succeeded = True
                                est_put = est_put_retry
                                logger.info(
                                    f"MKT-011 retry: Put now viable at ${est_put / 100:.2f} "
                                    f"after tightening to {current_put_otm:.0f}pt OTM → proceeding as full IC"
                                )
                                self._log_safety_event(
                                    "MKT-011_RETRY_SUCCESS",
                                    f"Entry #{entry_num}: put viable after retry at {current_put_otm:.0f}pt OTM, "
                                    f"credit ${est_put / 100:.2f}"
                                )
                                break

                        # MKT-048 (review F4): a tightened put can be mid-viable
                        # yet still UNFILLABLE. The re-estimate inside the loop
                        # re-stashed _fillable_put_ps — if it's a confirmed debit,
                        # don't proceed to a full IC (it would fail at leg 4 the
                        # same way the call did); drop back to call-only so the
                        # entry books cleanly.
                        if put_retry_succeeded and self.mkt011_fillability_gate_enabled:
                            fill_put_ps = getattr(entry, "_fillable_put_ps", None)
                            if fill_put_ps is not None and fill_put_ps < self.min_net_credit_per_contract:
                                logger.warning(
                                    f"MKT-048: Entry #{entry_num} tightened put mid-viable "
                                    f"(${est_put / 100:.2f}) but unfillable "
                                    f"(${fill_put_ps:.2f}/sh < ${self.min_net_credit_per_contract:.2f}/sh) "
                                    f"→ call-only instead of full IC"
                                )
                                self._log_safety_event(
                                    "MKT-048_PUT_UNFILLABLE_RETRY",
                                    f"Entry #{entry_num}: tightened put unfillable "
                                    f"${fill_put_ps:.2f}/sh → call-only"
                                )
                                put_retry_succeeded = False

                        if put_retry_succeeded:
                            # Re-run strike conflict checks after changing put strikes
                            # (same bug class as Fix #44, #50, #66, #67 — new strikes
                            # could collide with existing entries)
                            self._adjust_for_strike_conflicts(entry)
                            self._adjust_for_same_strike_overlap(entry)
                            self._adjust_for_strike_conflicts(entry)
                            self._adjust_for_long_strike_overlap(entry)
                            # Full IC — gate passed after tightening
                            credit_gate_handled = True
                        else:
                            # MKT-040: Put still non-viable after retry → convert to call-only
                            logger.info(
                                f"MKT-040: Entry #{entry_num} put credit non-viable after retry "
                                f"(${est_put / 100:.2f}) → converting to call-only "
                                f"(call ${est_call / 100:.2f})"
                            )
                            entry.call_only = True
                            entry.put_only = False
                            entry.put_side_skipped = True
                            entry.override_reason = "mkt-040"
                            place_call_only = True
                            credit_gate_handled = True
                    elif gate_result == "put_only":
                        # v1.7.1: Call credit non-viable → place put-only entry
                        # Data: 87.5% win rate, +$870 net from 6 qualifying entries
                        logger.info(
                            f"MKT-011: Entry #{entry_num} call credit non-viable "
                            f"(${est_call / 100:.2f}) → converting to put-only "
                            f"(put ${est_put / 100:.2f})"
                        )
                        entry.put_only = True
                        entry.call_side_skipped = True
                        entry.override_reason = "mkt-011"
                        place_put_only = True
                        credit_gate_handled = True
                    elif estimation_worked:
                        # MKT-011 worked and said proceed - skip MKT-010
                        credit_gate_handled = True
                    # else: estimation failed, fall through to MKT-010

                # MKT-010: Fallback ONLY when MKT-011 couldn't estimate credit
                # No one-sided entries allowed (v1.4.0) — skip if any wing illiquid
                # Path-B (2026-04-27): dry_run gate removed — fallback must run in dry mode too.
                if not credit_gate_handled:
                    logger.info("MKT-010: Running as fallback (credit estimation failed)")
                    if entry.call_wing_illiquid and not entry.put_wing_illiquid:
                        # Call wing illiquid — no one-sided entries, skip
                        logger.warning(
                            f"MKT-010: Entry #{entry_num} call wing illiquid — "
                            f"SKIPPING (no one-sided entries, trend: {original_trend.value})"
                        )
                        self._log_safety_event(
                            "MKT-010_SKIP",
                            f"Entry #{entry_num} - call illiquid → skip (no one-sided)",
                            "Skipped - No One-Sided"
                        )
                        self.daily_state.entries_skipped += 1
                        self.daily_state.credit_gate_skips += 1
                        self._entry_in_progress = False
                        self._current_entry = None
                        self.state = MEICState.MONITORING
                        self._next_entry_index += 1
                        self._record_skipped_entry(entry_num, "Call spread wings too illiquid to place safely (wide bid/ask) — skipped.")
                        return f"Entry #{entry_num} skipped - call illiquid, no one-sided entries"
                    elif entry.put_wing_illiquid and not entry.call_wing_illiquid:
                        # Put wing illiquid — no one-sided entries, skip
                        logger.warning(
                            f"MKT-010: Entry #{entry_num} put wing illiquid — "
                            f"SKIPPING (no one-sided entries, trend: {original_trend.value})"
                        )
                        self._log_safety_event(
                            "MKT-010_SKIP",
                            f"Entry #{entry_num} - put illiquid → skip (no one-sided)",
                            "Skipped - No One-Sided"
                        )
                        self.daily_state.entries_skipped += 1
                        self.daily_state.credit_gate_skips += 1
                        self._entry_in_progress = False
                        self._current_entry = None
                        self.state = MEICState.MONITORING
                        self._next_entry_index += 1
                        self._record_skipped_entry(entry_num, "Put spread wings too illiquid to place safely (wide bid/ask) — skipped.")
                        return f"Entry #{entry_num} skipped - put illiquid, no one-sided entries"
                    elif entry.call_wing_illiquid and entry.put_wing_illiquid:
                        # Both wings illiquid — skip entry
                        logger.warning(
                            f"MKT-010: Both wings illiquid, skipping entry #{entry.entry_number}"
                        )
                        self._log_safety_event(
                            "MKT-010_BOTH_ILLIQUID",
                            f"Entry #{entry.entry_number} - both wings illiquid → skip",
                            "Skipped - Both Illiquid"
                        )
                        self.daily_state.entries_skipped += 1
                        self.daily_state.credit_gate_skips += 1
                        self._entry_in_progress = False
                        self._current_entry = None
                        self.state = MEICState.MONITORING
                        self._next_entry_index += 1
                        self._record_skipped_entry(entry_num, "Both spreads' wings too illiquid to place safely (wide bid/ask) — skipped.")
                        return f"Entry #{entry_num} skipped - both wings illiquid"

                # Determine entry type and execute
                if place_call_only:
                    logger.info(f"MKT-035: Placing CALL-ONLY entry #{entry_num} (down day)")
                elif place_put_only:
                    logger.info(f"MKT-011: Placing PUT-ONLY entry #{entry_num} (call non-viable)")
                else:
                    if original_trend != TrendSignal.NEUTRAL:
                        logger.info(f"EMA signal: {original_trend.value} (informational only) → placing full iron condor")
                    else:
                        logger.info(f"NEUTRAL → placing full iron condor")

                # REQUIRE-BOTH-SIDES (B/C): when one-sided entries are disabled, skip
                # any credit-gate / E6 / conditional one-sided routing before placement.
                if not getattr(self, "one_sided_entries_enabled", True) and (place_put_only or place_call_only):
                    # locals().get, not a bare reference: est_call/est_put are
                    # assigned on six different branches above, so a bare name
                    # could raise UnboundLocalError on a path that took none of
                    # them — which would turn a clean skip into a crash.
                    return self._skip_require_both_sides(
                        entry, entry_num, "call-only" if place_call_only else "put-only",
                        est_call=locals().get("est_call") or 0.0,
                        est_put=locals().get("est_put") or 0.0,
                    )

                import time as _time
                _fill_start = _time.monotonic()

                if place_call_only:
                    if self.dry_run:
                        success = self._simulate_call_spread_only(entry)
                    else:
                        success = self._execute_call_spread_only(entry)
                elif place_put_only:
                    if self.dry_run:
                        success = self._simulate_put_spread_only(entry)
                    else:
                        success = self._execute_put_spread_only(entry)
                else:
                    if self.dry_run:
                        success = self._simulate_entry(entry)
                    else:
                        success = self._execute_entry(entry)

                # REQUIRE-BOTH-SIDES: the Brandon GEX strike-adjuster runs INSIDE
                # _execute/_simulate_entry and, when one-sided is disabled, sets
                # require_both_abort + returns without placing. Convert to a clean skip.
                if getattr(entry, "require_both_abort", False):
                    return self._skip_require_both_sides(
                        entry, entry_num, "GEX-skip",
                        est_call=locals().get("est_call") or 0.0,
                        est_put=locals().get("est_put") or 0.0,
                    )

                # DEGRADED-DATA: the dry-run net-credit-floor honesty check in
                # _simulate_entry sets abort_entry_reason when the simulated credit
                # can't clear the floor a live entry would require — B would
                # otherwise book a phantom $0-credit IC that C never takes
                # (2026-07-17). Convert the False return into a clean skip.
                if getattr(entry, "abort_entry_reason", None):
                    return self._skip_degraded_entry(entry, entry_num, entry.abort_entry_reason)

                entry._fill_time_ms = int((_time.monotonic() - _fill_start) * 1000)
                entry._fill_attempts = attempt + 1

                if success:
                    entry.entry_time = get_us_market_time()
                    entry.is_complete = True
                    # Fix #59: Capture EMA values at entry time for Trades tab logging
                    entry.ema_20_at_entry = self._last_ema_short
                    entry.ema_40_at_entry = self._last_ema_long
                    self.daily_state.entries.append(entry)
                    self.daily_state.entries_completed += 1
                    self.daily_state.total_credit_received += entry.total_credit

                    # Track commission: 2 legs for one-sided, 4 for full IC.
                    # IMPORTANT: check the entry's actual placement state, not
                    # just the pre-Brandon routing flags. Brandon GEX strike
                    # adjuster runs INSIDE _simulate_entry / _execute_entry
                    # and can mutate a full-IC entry into put-only by setting
                    # call_side_skipped=True (and the symmetric call-only).
                    # Trusting place_put_only/place_call_only alone over-
                    # charged 4-leg commission on every Brandon-skipped-call
                    # entry — observed 2026-05-07: B's 5 put-only entries
                    # each booked $150 open vs the real $75, totalling $375
                    # phantom commission and turning a +$562 realized day
                    # into a displayed -$525 net loss.
                    is_one_sided = (
                        place_put_only or place_call_only
                        or getattr(entry, "call_side_skipped", False)
                        or getattr(entry, "put_side_skipped", False)
                    )
                    num_legs = 2 if is_one_sided else 4
                    entry.open_commission = num_legs * self.commission_per_leg * self.contracts_per_entry
                    self.daily_state.total_commission += entry.open_commission

                    # Track one-sided entry count
                    if place_put_only or place_call_only:
                        self.daily_state.one_sided_entries += 1

                    # Calculate stop losses
                    self._calculate_stop_levels_hydra(entry)

                    # AUDIT #27: Persist state NOW — as soon as the legs are
                    # confirmed filled, the entry is tracked, and its stop
                    # levels are computed — and BEFORE the logging / Sheets / DB
                    # / alert block below. Previously the only save was at the
                    # very end (after all that work), leaving a wide crash window
                    # in which the four legs were LIVE on the broker but absent
                    # from the state file. Recovery is state-file-authoritative
                    # (_load_state_file_history → _reconcile_recovered_entries_with_broker),
                    # so a crash in that window would orphan the untracked legs
                    # AND let the same slot be re-entered on restart. Saving here
                    # closes the window: the entry is now in daily_state.entries
                    # (no orphan) and recovery derives _next_entry_index from
                    # max(entry_number) (no double-entry) even though
                    # _next_entry_index is not advanced until below. The final
                    # _save_state_to_disk() at the end still runs to capture the
                    # advanced index and any later mutations.
                    self._save_state_to_disk()

                    # Log to Google Sheets
                    self._log_entry(entry)

                    # Record to SQLite (with daemon-thread Greeks fetch)
                    entry._spx_at_entry = self.current_price
                    self._record_entry_to_db(entry)

                    # Send entry alert
                    mult = 100 * entry.contracts
                    trend_label = original_trend.value.upper()

                    if place_call_only:
                        # Downday-035/MKT-035/MKT-038/MKT-040: Call-only alert
                        sc_fill = entry.short_call_fill_price
                        lc_fill = entry.long_call_fill_price
                        width = int(entry.long_call_strike - entry.short_call_strike)
                        spx_chg = ((self.current_price - self.market_data.spx_open) / self.market_data.spx_open * 100) if self.market_data.spx_open > 0 else 0
                        cond_tag = " (conditional)" if is_conditional else ""
                        override = getattr(entry, 'override_reason', None) or "downday-035"
                        override_tag = override.upper()
                        if override == "mkt-038":
                            reason_text = "FOMC T+1 → puts skipped"
                        elif override == "mkt-040":
                            reason_text = "Put credit non-viable → call-only"
                        elif override == "downday-035":
                            reason_text = "Down day → puts skipped (Downday-035)"
                        else:
                            reason_text = "Down day → puts skipped"
                        msg_lines = [
                            f"*Entry #{entry_num}* [{override_tag}] Call-Only{cond_tag}",
                            f"SPX {self.current_price:,.2f} ({spx_chg:+.2f}% from open) | VIX {self.current_vix:.2f}",
                            f"Trend: {trend_label} | {reason_text}",
                            "",
                            f"SC {entry.short_call_strike:.0f} @ ${sc_fill:.2f} (${sc_fill * mult:.0f})",
                            f"LC {entry.long_call_strike:.0f} @ ${lc_fill:.2f} (-${lc_fill * mult:.0f})",
                            f"*Call: ${entry.call_spread_credit:.0f}*",
                            "",
                            f"Comm: ${entry.open_commission:.0f} | Width: {width}pt",
                            f"Stop: ${entry.call_side_stop:.0f} ({self._call_only_stop_label(override)})",
                        ]
                    elif place_put_only:
                        # Put-only alert
                        sp_fill = entry.short_put_fill_price
                        lp_fill = entry.long_put_fill_price
                        width = int(entry.short_put_strike - entry.long_put_strike)
                        msg_lines = [
                            f"*Entry #{entry_num}* [MKT-011] Put-Only",
                            f"SPX {self.current_price:,.2f} | VIX {self.current_vix:.2f}",
                            f"Trend: {trend_label} | Call credit non-viable",
                            "",
                            f"SP {entry.short_put_strike:.0f} @ ${sp_fill:.2f} (${sp_fill * mult:.0f})",
                            f"LP {entry.long_put_strike:.0f} @ ${lp_fill:.2f} (-${lp_fill * mult:.0f})",
                            f"*Put: ${entry.put_spread_credit:.0f}*",
                            "",
                            f"Comm: ${entry.open_commission:.0f} | Width: {width}pt",
                            f"Stop: ${entry.put_side_stop:.0f} (credit + buffer)",
                        ]
                    else:
                        # Full IC alert
                        sc_fill = entry.short_call_fill_price
                        lc_fill = entry.long_call_fill_price
                        sp_fill = entry.short_put_fill_price
                        lp_fill = entry.long_put_fill_price
                        width = int(entry.long_call_strike - entry.short_call_strike)
                        msg_lines = [
                            f"*Entry #{entry_num}* [{trend_label}] Full IC",
                            f"SPX {self.current_price:,.2f} | VIX {self.current_vix:.2f}",
                        ]
                        if self._last_ema_short > 0 and self._last_ema_long > 0:
                            msg_lines.append(f"Trend: {trend_label} (EMA {self._last_ema_short:.0f}/{self._last_ema_long:.0f})")
                        else:
                            msg_lines.append(f"Trend: {trend_label}")
                        msg_lines.append("")
                        msg_lines.append(f"SC {entry.short_call_strike:.0f} @ ${sc_fill:.2f} (${sc_fill * mult:.0f})")
                        msg_lines.append(f"LC {entry.long_call_strike:.0f} @ ${lc_fill:.2f} (-${lc_fill * mult:.0f})")
                        msg_lines.append(f"*Call: ${entry.call_spread_credit:.0f}*")
                        msg_lines.append("")
                        msg_lines.append(f"SP {entry.short_put_strike:.0f} @ ${sp_fill:.2f} (${sp_fill * mult:.0f})")
                        msg_lines.append(f"LP {entry.long_put_strike:.0f} @ ${lp_fill:.2f} (-${lp_fill * mult:.0f})")
                        msg_lines.append(f"*Put: ${entry.put_spread_credit:.0f}*")
                        msg_lines.append("")
                        msg_lines.append(f"*Total: ${entry.total_credit:.0f}* (${entry.call_spread_credit:.0f}C + ${entry.put_spread_credit:.0f}P)")
                        msg_lines.append(f"Comm: ${entry.open_commission:.0f} | Width: {width}pt")
                        if entry.call_side_stop != entry.put_side_stop:
                            msg_lines.append(f"Stop: ${entry.call_side_stop:.0f}C / ${entry.put_side_stop:.0f}P")
                        else:
                            msg_lines.append(f"Stop: ${entry.call_side_stop:.0f}/side")

                    alert_details = {"attempts": attempt + 1} if attempt > 0 else {}
                    self.alert_service.send_alert(
                        alert_type=AlertType.POSITION_OPENED,
                        title="Position Opened",
                        message="\n".join(msg_lines),
                        priority=AlertPriority.MEDIUM,
                        details=alert_details,
                        contracts=entry.contracts,
                    )

                    self._record_api_result(True)
                    self._next_entry_index += 1
                    self._entry_in_progress = False
                    self._current_entry = None
                    self.state = MEICState.MONITORING

                    self._save_state_to_disk()

                    if place_call_only:
                        override = getattr(entry, 'override_reason', None) or "downday-035"
                        entry_type = f"Call-Only ({override.upper()})"
                    elif place_put_only:
                        entry_type = "Put-Only (MKT-011)"
                    else:
                        entry_type = f"[{original_trend.value.upper()}]"
                    result_msg = f"Entry #{entry_num} {entry_type} complete - Credit: ${entry.total_credit:.2f}"
                    if attempt > 0:
                        result_msg += f" (after {attempt + 1} attempts)"
                    return result_msg
                else:
                    last_error = "Entry execution failed"

            except Exception as e:
                logger.error(f"Entry #{entry_num} attempt {attempt + 1} error: {e}")
                last_error = str(e)

        # All retries exhausted
        self.daily_state.entries_failed += 1
        self._record_api_result(False, f"Entry #{entry_num} failed: {last_error}")
        # 2026-07-31: this used to be a silent counter bump — no DB row, no
        # dashboard detail, no alert (see _record_failed_entry's docstring for
        # the full incident). _record_api_result above only feeds the circuit
        # breaker's consecutive-failure bookkeeping; it does not alert unless
        # this is the Nth consecutive failure, a much higher bar than "this one
        # entry failed to place."
        self._record_failed_entry(entry_num, last_error or "unknown error")
        self._next_entry_index += 1

        self._entry_in_progress = False
        self._current_entry = None

        if self.daily_state.active_entries:
            self.state = MEICState.MONITORING
        elif self._next_entry_index < len(self.entry_times):
            self.state = MEICState.WAITING_FIRST_ENTRY
        else:
            self.state = MEICState.DAILY_COMPLETE

        return f"Entry #{entry_num} failed after {ENTRY_MAX_RETRIES} retries: {last_error}"

    # =========================================================================
    # PUT-ONLY ENTRY EXECUTION (v1.7.1 — MKT-011 re-enablement)
    # =========================================================================
    # When call credit is non-viable (< active regime call_floor via MKT-029), place only the put
    # spread. Data from Feb 10 - Mar 2: 87.5% win rate, +$870 net from
    # 6 qualifying entries.
    #
    # Leg order (safest): Long Put first (buy protection), then Short Put.
    # Same patterns as _execute_entry(): progressive slippage, rollback,
    # verify fill prices via PositionBase.OpenPrice.
    # =========================================================================

    def _execute_put_spread_only(self, entry: HydraIronCondorEntry) -> bool:
        """
        Execute a put-only entry (MKT-011 conversion).

        Places only the put spread (2 legs) when call credit is non-viable.
        Long put first for safety, then short put.

        Args:
            entry: HydraIronCondorEntry with put_only=True already set

        Returns:
            True if both put legs filled successfully
        """
        expiry = self._get_todays_expiry()
        if not expiry:
            logger.error("Could not determine today's expiry")
            return False

        filled_legs = []

        try:
            # 1. Long Put (buy protection first)
            logger.info(f"Placing Long Put at {entry.long_put_strike}")
            long_put_result = self._place_option_order(
                strike=entry.long_put_strike,
                put_call="Put",
                buy_sell=BuySell.BUY,
                expiry=expiry,
                external_ref=f"{entry.strategy_id}_LP"
            )
            if not long_put_result:
                raise Exception("Long Put order failed")
            entry.long_put_position_id = long_put_result.get("position_id")
            entry.long_put_uic = long_put_result.get("uic")
            long_put_debit = long_put_result.get("debit", 0)
            entry.long_put_fill_price = long_put_result.get("fill_price", 0)
            entry.long_put_mid_at_fill = long_put_result.get("mid_at_fill", 0)
            filled_legs.append(("long_put", entry.long_put_position_id, entry.long_put_uic))
            self._register_position(entry, "long_put")

            # 2. Short Put (now we have the hedge)
            logger.info(f"Placing Short Put at {entry.short_put_strike}")
            short_put_result = self._place_option_order(
                strike=entry.short_put_strike,
                put_call="Put",
                buy_sell=BuySell.SELL,
                expiry=expiry,
                external_ref=f"{entry.strategy_id}_SP"
            )
            if not short_put_result:
                raise Exception("Short Put order failed")
            entry.short_put_position_id = short_put_result.get("position_id")
            entry.short_put_uic = short_put_result.get("uic")
            entry.short_put_fill_price = short_put_result.get("fill_price", 0)
            entry.short_put_mid_at_fill = short_put_result.get("mid_at_fill", 0)
            short_put_credit = short_put_result.get("credit", 0)
            entry.put_spread_credit = short_put_credit - long_put_debit
            logger.debug(
                f"Put spread: short ${short_put_credit:.2f} - long ${long_put_debit:.2f} "
                f"= net ${entry.put_spread_credit:.2f}"
            )
            filled_legs.append(("short_put", entry.short_put_position_id, entry.short_put_uic))
            self._register_position(entry, "short_put")

            # Call side not placed — zero out
            entry.call_spread_credit = 0
            entry.short_call_fill_price = 0
            entry.long_call_fill_price = 0

            # FIX #70 Part A: Verify fill prices against PositionBase.OpenPrice
            self._verify_entry_fill_prices(entry)

            # Set initial monitoring prices for cushion calculation
            entry.short_put_price = entry.short_put_fill_price
            entry.long_put_price = entry.long_put_fill_price
            entry.short_call_price = 0
            entry.long_call_price = 0

            # GUARD-INVERT: reject + unwind if the put vertical legged into a debit.
            if not self._validate_realized_credit(
                entry, filled_legs,
                est_call_pc=None,
                est_put_pc=getattr(entry, "_mkt011_est_put", None),
            ):
                return False

            logger.info(
                f"Entry #{entry.entry_number} put-only complete: "
                f"Put credit ${entry.put_spread_credit:.2f}"
            )

            return True

        except Exception as e:
            logger.error(f"Put-only entry failed at leg {len(filled_legs) + 1}: {e}")

            # Check for naked shorts (short put without long put hedge)
            has_naked_short = False
            naked_short_info = None
            for leg_name, pos_id, uic in filled_legs:
                if leg_name.startswith("short_"):
                    hedge_name = "long_" + leg_name[6:]
                    hedge_filled = any(l[0] == hedge_name for l in filled_legs)
                    if not hedge_filled:
                        has_naked_short = True
                        naked_short_info = (leg_name, pos_id, uic)
                        break

            if has_naked_short and self.requires_protective_wings:
                logger.critical(f"NAKED SHORT DETECTED: {naked_short_info[0]}")
                # Pass `entry` so the emergency close can book its realized P&L
                # (2026-09-10 — it previously booked nothing at all), and drop
                # the leg from filled_legs on success so the unwind below does
                # not fire a SECOND close at an already-flat position.
                if self._handle_naked_short(naked_short_info, entry):
                    filled_legs = [
                        l for l in filled_legs if l[0] != naked_short_info[0]
                    ]

            # Unwind filled legs
            self._unwind_partial_entry(filled_legs, entry)

            return False

    def _simulate_put_spread_only(self, entry: HydraIronCondorEntry) -> bool:
        """
        Simulate a put-only entry (dry-run mode).

        2026-06-23: populate the put leg conids + the REAL estimated credit
        (mirror _simulate_entry's put side) so the heartbeat marks this entry
        from REAL quotes — like a full IC — instead of the moneyness-BLIND
        _simulate_hydra_entry_prices fallback, which time-decayed a credit-
        derived value and so showed a far-OTM put-only entry as deeply negative
        even as SPX moved away from the short (the reported B bug).

        Args:
            entry: HydraIronCondorEntry with put_only=True

        Returns:
            True if simulation successful
        """
        entry.call_spread_credit = 0
        expiry = self._get_todays_expiry()
        if expiry and entry.short_put_strike and entry.long_put_strike:
            try:
                entry.short_put_uic = self._get_option_uic(entry.short_put_strike, "Put", expiry) or 0
                entry.long_put_uic = self._get_option_uic(entry.long_put_strike, "Put", expiry) or 0
                _, est_put = self._estimate_entry_credit(entry)
                if est_put > 0:
                    entry.put_spread_credit = est_put * self.contracts_per_entry
            except Exception as e:
                logger.warning(
                    f"[DRY RUN] Put-only quote/credit lookup failed for Entry "
                    f"#{entry.entry_number}: {e}"
                )
        if not entry.put_spread_credit:
            # Crude fallback ONLY when the real estimate didn't populate a credit.
            spread_width = self._get_vix_adjusted_spread_width(self.current_vix, "put")
            entry.put_spread_credit = spread_width * 0.025 * 100 * self.contracts_per_entry

        base_id = int(datetime.now().timestamp() * 1000)
        entry.short_put_position_id = f"DRY_{base_id}_SP"
        entry.long_put_position_id = f"DRY_{base_id}_LP"

        logger.info(
            f"[DRY RUN] Simulated Put-Only Entry #{entry.entry_number}: "
            f"Put credit ${entry.put_spread_credit:.2f} "
            f"(UICs SP={entry.short_put_uic} LP={entry.long_put_uic})"
        )

        return True

    # =========================================================================
    # CALL-ONLY ENTRY EXECUTION (MKT-035 — call-only on down days)
    # =========================================================================
    # When SPX drops >= threshold% below today's open, place only the call
    # spread. 20-day data: down days have 71% put stop rate but only 7% call
    # stop rate — call-only turns -$15 P&L into +$1,215.
    #
    # Leg order (safest): Long Call first (buy protection), then Short Call.
    # Same patterns as _execute_put_spread_only(): progressive slippage,
    # rollback, verify fill prices via PositionBase.OpenPrice.
    # =========================================================================

    def _execute_call_spread_only(self, entry: HydraIronCondorEntry) -> bool:
        """
        Execute a call-only entry (MKT-035 down-day conversion).

        Places only the call spread (2 legs) when down-day filter triggers.
        Long call first for safety, then short call.

        Args:
            entry: HydraIronCondorEntry with call_only=True already set

        Returns:
            True if both call legs filled successfully
        """
        expiry = self._get_todays_expiry()
        if not expiry:
            logger.error("Could not determine today's expiry")
            return False

        filled_legs = []

        try:
            # 1. Long Call (buy protection first)
            logger.info(f"Placing Long Call at {entry.long_call_strike}")
            long_call_result = self._place_option_order(
                strike=entry.long_call_strike,
                put_call="Call",
                buy_sell=BuySell.BUY,
                expiry=expiry,
                external_ref=f"{entry.strategy_id}_LC"
            )
            if not long_call_result:
                raise Exception("Long Call order failed")
            entry.long_call_position_id = long_call_result.get("position_id")
            entry.long_call_uic = long_call_result.get("uic")
            long_call_debit = long_call_result.get("debit", 0)
            entry.long_call_fill_price = long_call_result.get("fill_price", 0)
            entry.long_call_mid_at_fill = long_call_result.get("mid_at_fill", 0)
            filled_legs.append(("long_call", entry.long_call_position_id, entry.long_call_uic))
            self._register_position(entry, "long_call")

            # 2. Short Call (now we have the hedge)
            logger.info(f"Placing Short Call at {entry.short_call_strike}")
            short_call_result = self._place_option_order(
                strike=entry.short_call_strike,
                put_call="Call",
                buy_sell=BuySell.SELL,
                expiry=expiry,
                external_ref=f"{entry.strategy_id}_SC"
            )
            if not short_call_result:
                raise Exception("Short Call order failed")
            entry.short_call_position_id = short_call_result.get("position_id")
            entry.short_call_uic = short_call_result.get("uic")
            entry.short_call_fill_price = short_call_result.get("fill_price", 0)
            entry.short_call_mid_at_fill = short_call_result.get("mid_at_fill", 0)
            short_call_credit = short_call_result.get("credit", 0)
            entry.call_spread_credit = short_call_credit - long_call_debit
            logger.debug(
                f"Call spread: short ${short_call_credit:.2f} - long ${long_call_debit:.2f} "
                f"= net ${entry.call_spread_credit:.2f}"
            )
            filled_legs.append(("short_call", entry.short_call_position_id, entry.short_call_uic))
            self._register_position(entry, "short_call")

            # Put side not placed — zero out
            entry.put_spread_credit = 0
            entry.short_put_fill_price = 0
            entry.long_put_fill_price = 0

            # FIX #70 Part A: Verify fill prices against PositionBase.OpenPrice
            self._verify_entry_fill_prices(entry)

            # Set initial monitoring prices for cushion calculation
            entry.short_call_price = entry.short_call_fill_price
            entry.long_call_price = entry.long_call_fill_price
            entry.short_put_price = 0
            entry.long_put_price = 0

            # GUARD-INVERT: reject + unwind if the call vertical legged into a debit.
            if not self._validate_realized_credit(
                entry, filled_legs,
                est_call_pc=getattr(entry, "_mkt011_est_call", None),
                est_put_pc=None,
            ):
                return False

            logger.info(
                f"Entry #{entry.entry_number} call-only complete: "
                f"Call credit ${entry.call_spread_credit:.2f}"
            )

            return True

        except Exception as e:
            logger.error(f"Call-only entry failed at leg {len(filled_legs) + 1}: {e}")

            # Check for naked shorts (short call without long call hedge)
            has_naked_short = False
            naked_short_info = None
            for leg_name, pos_id, uic in filled_legs:
                if leg_name.startswith("short_"):
                    hedge_name = "long_" + leg_name[6:]
                    hedge_filled = any(l[0] == hedge_name for l in filled_legs)
                    if not hedge_filled:
                        has_naked_short = True
                        naked_short_info = (leg_name, pos_id, uic)
                        break

            if has_naked_short and self.requires_protective_wings:
                logger.critical(f"NAKED SHORT DETECTED: {naked_short_info[0]}")
                # Pass `entry` so the emergency close can book its realized P&L
                # (2026-09-10 — it previously booked nothing at all), and drop
                # the leg from filled_legs on success so the unwind below does
                # not fire a SECOND close at an already-flat position.
                if self._handle_naked_short(naked_short_info, entry):
                    filled_legs = [
                        l for l in filled_legs if l[0] != naked_short_info[0]
                    ]

            # Unwind filled legs
            self._unwind_partial_entry(filled_legs, entry)

            return False

    def _simulate_call_spread_only(self, entry: HydraIronCondorEntry) -> bool:
        """
        Simulate a call-only entry (dry-run mode).

        2026-06-23: populate the call leg conids + REAL estimated credit (mirror
        _simulate_entry) so the heartbeat marks from REAL quotes, not the
        moneyness-blind fallback (see _simulate_put_spread_only).

        Args:
            entry: HydraIronCondorEntry with call_only=True

        Returns:
            True if simulation successful
        """
        entry.put_spread_credit = 0
        expiry = self._get_todays_expiry()
        if expiry and entry.short_call_strike and entry.long_call_strike:
            try:
                entry.short_call_uic = self._get_option_uic(entry.short_call_strike, "Call", expiry) or 0
                entry.long_call_uic = self._get_option_uic(entry.long_call_strike, "Call", expiry) or 0
                est_call, _ = self._estimate_entry_credit(entry)
                if est_call > 0:
                    entry.call_spread_credit = est_call * self.contracts_per_entry
            except Exception as e:
                logger.warning(
                    f"[DRY RUN] Call-only quote/credit lookup failed for Entry "
                    f"#{entry.entry_number}: {e}"
                )
        if not entry.call_spread_credit:
            # Crude fallback ONLY when the real estimate didn't populate a credit.
            spread_width = self._get_vix_adjusted_spread_width(self.current_vix, "call")
            entry.call_spread_credit = spread_width * 0.010 * 100 * self.contracts_per_entry

        base_id = int(datetime.now().timestamp() * 1000)
        entry.short_call_position_id = f"DRY_{base_id}_SC"
        entry.long_call_position_id = f"DRY_{base_id}_LC"

        logger.info(
            f"[DRY RUN] Simulated Call-Only Entry #{entry.entry_number}: "
            f"Call credit ${entry.call_spread_credit:.2f} "
            f"(UICs SC={entry.short_call_uic} LC={entry.long_call_uic})"
        )

        return True

    # =========================================================================
    # STOP LOSS EXECUTION & CALCULATION
    # =========================================================================
    # MKT-025: Short-only stop loss close. When a stop triggers, only close
    # the SHORT leg via market order. The LONG leg stays open and expires
    # worthless at end-of-day settlement (0DTE). This matches Tammy Chambless
    # and Sandvand's approach: "set stops on the short only, not on the spread."
    #
    # Benefits: reduces slippage (1 market order instead of 2), saves ~$1.15
    # commission per stop (1 leg instead of 2, at the configured IBKR
    # commission_per_leg), avoids selling illiquid long
    # wings at terrible fill prices.
    #
    # Tradeoff: we lose the long leg's residual value (it expires worthless
    # instead of being sold for $5-$65). For far-OTM long wings (MKT-024 2×
    # wider starting distance), this is typically $5-$15 for calls and $20-$50
    # for puts.
    # =========================================================================

    def _execute_stop_loss(self, entry, side: str) -> str:
        """
        Execute a stop loss — mode depends on short_only_stop config.

        When short_only_stop=False (default): delegates to base MEIC which
        closes BOTH short and long legs via market order.

        When short_only_stop=True (MKT-025): closes only the SHORT leg.
        The long leg stays open and expires at end-of-day settlement (0DTE).
        MKT-033 salvage may sell the long if it appreciates >= $10.

        Why: Tammy Chambless and Sandvand (1,344+ trades) both recommend
        "stop on short only, not on the spread" to reduce slippage on the
        illiquid long wing. CBOE post-Aug-2023 improvements make market
        orders on the liquid short leg reliable.

        Settlement cleanup: check_after_hours_settlement() detects the
        orphaned long position (in registry but gone from Saxo after expiry),
        unregisters it, and clears the position_id/uic. _process_expired_credits()
        correctly skips stopped sides (no double-counting).

        Args:
            entry: IronCondorEntry (or HydraIronCondorEntry) with stop triggered
            side: "call" or "put"

        Returns:
            str describing action taken
        """
        # MKT-036: Log confirmation context before executing stop
        breach_time = getattr(entry, f'{side}_breach_time', None)
        breach_count = getattr(entry, f'{side}_breach_count', 0)
        if breach_time and self.stop_confirmation_enabled:
            confirmation_seconds = (datetime.now() - breach_time).total_seconds()
            logger.info(
                f"MKT-036: Stop confirmed after {confirmation_seconds:.0f}s, "
                f"{breach_count} prior recoveries"
            )

        # When short_only_stop is disabled, use base MEIC logic (closes both legs)
        if not self.short_only_stop:
            # stop_level / effective_trigger_level depend only on the entry's
            # own stored state (static side_stop, entry_time, contracts,
            # strikes) and the current clock — none of it is mutated by
            # super()._execute_stop_loss(), so computing both BEFORE the call
            # is safe and lets the same effective_trigger_level feed both the
            # DB write below AND the base class's final summary log line
            # (2026-08-21 execution audit finding: that line printed the
            # static/undecayed level — e.g. $317.50 — instead of the actual
            # MKT-042-decayed trigger that caused the breach, e.g. $405.76,
            # already shown correctly one line above in the STOP-DETAIL/
            # MKT-046 output. Display-only; DB/state/P&L math were already
            # correct — see the trigger_level comment below, unchanged).
            stop_level = entry.call_side_stop if side == "call" else entry.put_side_stop
            effective_trigger_level = self._get_effective_stop_level(entry, side)
            result = super()._execute_stop_loss(
                entry, side, display_trigger_level=effective_trigger_level,
            )
            # Record stop to SQLite. 2026-08-20 (execution audit finding): the
            # trigger_level column used to read entry.call_side_stop/
            # put_side_stop directly — the STATIC base level set once at entry
            # time — while the live trigger check a few lines below (and at
            # MKT-036 confirmation time) fires against
            # _get_effective_stop_level()'s dynamically MKT-042-decayed value,
            # which is never written back to the entry attribute. On a stop
            # that fires inside the ~4h decay window (most 0DTE stops),
            # trade_stops.trigger_level silently recorded the wrong number —
            # any analysis reading "how close was the stop to firing" (buffer
            # calibration, slot_edge, HERMES) was off by the decay multiplier.
            #
            # stop_level here STAYS the static value — round-1 adversarial
            # review found _record_stop_to_db's own net_pnl fallback (fires
            # when the close fill wasn't captured) also keys off this same
            # parameter, and that fallback must stay consistent with
            # daily_state.total_realized_pnl (booked inside
            # super()._execute_stop_loss() above using its own separate,
            # still-static local). The decayed value is passed SEPARATELY as
            # effective_trigger_level, which only feeds the trigger_level
            # column — booked P&L (real fill/debit-driven) and this DB
            # fallback are both untouched by the decay fix.
            actual_debit = entry.actual_call_stop_debit if side == "call" else entry.actual_put_stop_debit
            # 0.0 here = the stop's close fill was never captured (unknown); a real
            # stop buys back an ITM short (cost > 0), never worthless — so map 0.0 to
            # None to keep the trigger-level placeholder (do NOT book +credit).
            self._record_stop_to_db(
                entry, side, stop_level, actual_debit or None,
                effective_trigger_level=effective_trigger_level,
            )
            return result

        logger.warning(
            f"MKT-025 STOP TRIGGERED: Entry #{entry.entry_number} {side} side "
            f"(closing SHORT only, long expires at settlement)"
        )

        self.state = MEICState.STOP_TRIGGERED
        stop_time = get_us_market_time().isoformat()

        # CRITICAL C1: Do NOT mark the side stopped / clear the conid / book
        # the loss yet. The short close can fail for the entire retry budget
        # (broker unreachable or rejecting). We only commit the stop bookkeeping
        # below AFTER the SHORT close actually succeeds, so that on failure the
        # side stays ACTIVE (uic intact) and _check_stop_losses re-attempts the
        # close on later ticks. Here we only select the leg to close + level.
        if side == "call":
            # MKT-025: Only close the short leg — long expires at settlement
            positions_to_close = [
                (entry.short_call_position_id, "short_call", entry.short_call_uic),
            ]
            stop_level = entry.call_side_stop
        else:
            # MKT-025: Only close the short leg — long expires at settlement
            positions_to_close = [
                (entry.short_put_position_id, "short_put", entry.short_put_uic),
            ]
            stop_level = entry.put_side_stop

        # Track actual fill prices for accurate P&L calculation
        actual_close_cost = 0.0  # Cost to close the short leg only
        fill_prices_captured = True
        deferred_legs = []
        # CRITICAL C1: dry-run is treated as a successful close (it places no
        # real order and returns (True, None, None)); the live path sets this
        # from the actual close result below.
        close_succeeded = self.dry_run

        if self.dry_run:
            logger.info(f"[DRY RUN] Would close {side} SHORT of Entry #{entry.entry_number}")
            # Path-B realism: estimate close cost from current real ask (market-order semantics).
            # MKT-025 closes only the short — paying the ask is the conservative buy-back fill.
            short_ask = getattr(entry, f"short_{side}_ask", None)
            short_price = getattr(entry, f"short_{side}_price", 0)
            if short_ask and short_ask > 0:
                actual_close_cost = short_ask * 100 * entry.contracts
                logger.info(f"[DRY RUN] MKT-025 short-only close estimated at ask=${short_ask:.2f} → cost ${actual_close_cost:.0f}")
            elif short_price > 0:
                # Fallback: mid + 10% slippage estimate
                actual_close_cost = short_price * 1.10 * 100 * entry.contracts
                logger.info(f"[DRY RUN] No ask available, using mid×1.10=${short_price*1.10:.2f} → cost ${actual_close_cost:.0f}")
            else:
                actual_close_cost = stop_level
                logger.info(f"[DRY RUN] No price data, using theoretical stop level ${stop_level:.0f}")
        else:
            # Close only the short leg via market order
            for pos_id, leg_name, uic in positions_to_close:
                # P7-audit C1: gate on the conid (`uic`), NOT `pos_id`.
                # IBKR has no per-leg position id — `pos_id` is always
                # None — so an `if pos_id:` gate skipped the close
                # entirely, leaving the breached short open and booking
                # the stop as a profit.
                if uic:
                    # v8: pass entry.contracts (MKT-025 short-only stop of legacy entry)
                    # CRITICAL C1: capture and HONOR the success flag — on a
                    # failed close we must NOT mark the side stopped, clear the
                    # conid, or book the loss (see fail-closed block below).
                    success, fill_price, order_id = self._close_position_with_retry(
                        pos_id, leg_name, uic=uic, entry_number=entry.entry_number,
                        contracts=entry.contracts,
                    )
                    close_succeeded = success
                    if fill_price is not None:
                        # Short leg: we BUY to close (costs money)
                        actual_close_cost += fill_price * 100 * entry.contracts
                        logger.info(f"MKT-025: {leg_name} close cost: +${fill_price * 100 * entry.contracts:.2f}")
                    else:
                        fill_prices_captured = False
                        logger.info(f"MKT-025: No immediate fill price for {leg_name}, will use deferred lookup")
                        if order_id:
                            deferred_legs.append((order_id, uic, leg_name))
                else:
                    # No conid to close — the short is already flat (e.g. cleared
                    # by a prior settlement/salvage). Nothing live to close, so
                    # treat the stop as resolved rather than looping forever.
                    logger.info(
                        f"MKT-025: {leg_name} has no conid — short already flat, "
                        f"booking stop without a close order"
                    )
                    close_succeeded = True

        # CRITICAL C1: FAIL CLOSED on a failed short close.
        # _close_position_with_retry returns success=False only after the FULL
        # retry budget is exhausted (broker unreachable / rejecting), having
        # already fired its CRITICAL EMERGENCY/CIRCUIT_BREAKER alert and logged
        # an EMERGENCY_CLOSE_FAILED safety event. In that case the breached
        # short is STILL LIVE and unhedged. We must NOT mark the side stopped,
        # NOT clear its conid, and NOT book the loss as realized — doing so
        # would orphan a live naked short and book a fake closed P&L. Leave the
        # side ACTIVE (uic intact) so _check_stop_losses re-confirms the breach
        # and re-attempts the close on subsequent ticks until the short is
        # confirmed flat. Persist state so the breach context survives a crash.
        if not close_succeeded:
            logger.critical(
                f"MKT-025 STOP CLOSE FAILED: Entry #{entry.entry_number} {side} "
                f"SHORT did NOT close after full retry budget — leaving side "
                f"ACTIVE (conid intact) for retry on next tick. NOT marking "
                f"stopped, NOT booking loss. Live unhedged short remains open!"
            )
            self._log_safety_event(
                event_type="MKT-025_STOP_CLOSE_FAILED",
                details=(
                    f"Entry #{entry.entry_number} {side} short close failed; side "
                    f"kept active for retry. stop_level=${stop_level:.2f}"
                ),
                result="Retry pending",
            )
            self.state = MEICState.MONITORING
            self._save_state_to_disk()
            # Flush the alerts already queued by the retry path.
            time.sleep(0.1)
            self._flush_batched_alerts()
            return (
                f"MKT-025 Stop loss FAILED to close Entry #{entry.entry_number} "
                f"{side} SHORT — side kept active, will retry next tick"
            )

        # CRITICAL C1: The short close SUCCEEDED (or dry-run). NOW commit the
        # stop bookkeeping that the old code did up front: mark the side
        # stopped, stamp the time, bump the per-side stop counter, and run the
        # double-stop check. This guarantees these only fire once the short is
        # actually flat.
        if side == "call":
            entry.call_side_stopped = True
            entry.call_stop_time = stop_time
            self.daily_state.call_stops_triggered += 1
        else:
            entry.put_side_stopped = True
            entry.put_stop_time = stop_time
            self.daily_state.put_stops_triggered += 1

        # Check for double stop
        if entry.call_side_stopped and entry.put_side_stopped:
            self.daily_state.double_stops += 1
            logger.warning(f"DOUBLE STOP on Entry #{entry.entry_number}")

        # Fix #86: Clear SHORT position IDs and UICs for the stopped side.
        # MKT-025 only closes the short — long stays open for settlement.
        # Only clear the short ID/UIC so reconciliation doesn't flag it as "missing".
        # Long position ID/UIC stay intact for MKT-033 salvage and settlement.
        if side == "call":
            entry.short_call_position_id = None
            entry.short_call_uic = None
        else:
            entry.short_put_position_id = None
            entry.short_put_uic = None

        # Calculate net loss
        # MKT-025: close_cost is SHORT only. credit_received is NET of long cost.
        # So net_loss = short_close - (short_premium - long_cost)
        # = short_close - short_premium + long_cost
        # This includes the long leg's original cost (it expires worthless).
        if side == "call":
            credit_received = entry.call_spread_credit
        else:
            credit_received = entry.put_spread_credit

        if fill_prices_captured and not self.dry_run:
            net_loss = actual_close_cost - credit_received
            # Record actual debit for dashboard per-entry P&L
            if side == "call":
                entry.actual_call_stop_debit = actual_close_cost
            else:
                entry.actual_put_stop_debit = actual_close_cost
            logger.info(
                f"MKT-025: Actual P&L for Entry #{entry.entry_number} {side}: "
                f"short_close=${actual_close_cost:.2f} - credit=${credit_received:.2f} = "
                f"net_loss=${net_loss:.2f} (long expires at settlement)"
            )
        else:
            net_loss = stop_level - credit_received
            if not self.dry_run:
                logger.warning(
                    f"MKT-025: Using theoretical P&L (fill prices unavailable): "
                    f"stop_level=${stop_level:.2f} - credit=${credit_received:.2f} = "
                    f"net_loss=${net_loss:.2f} (may be inaccurate!)"
                )

        self._book_realized_pnl(-net_loss, entry)

        # MKT-025: Commission for 1 close leg only (~$1.15 instead of ~$2.30 at
        # the IBKR commission_per_leg rate).
        # v8: scale by entry.contracts (the count this entry was opened at), NOT
        # self.contracts_per_entry (which may have changed if config flipped).
        close_commission = 1 * self.commission_per_leg * entry.contracts
        entry.close_commission += close_commission
        self.daily_state.total_commission += close_commission

        # Log stop loss to Google Sheets
        self._log_stop_loss(entry, side, stop_level, net_loss)

        # Queue alert
        self._queue_stop_alert(entry, side, stop_level, net_loss)

        # Save state
        self._save_state_to_disk()

        # Spawn background thread for deferred fill price lookup (short leg only)
        if not self.dry_run and deferred_legs:
            self._spawn_async_fill_correction(
                deferred_legs, actual_close_cost, entry, side, credit_received, net_loss
            )

        # Flush batched alerts
        time.sleep(0.1)
        self._flush_batched_alerts()

        # Record stop to SQLite
        # 0.0 = short buy-back fill not captured (unknown); a real MKT-025 short-only
        # stop always buys back an expensive ITM short, so 0.0 is never a worthless
        # close — map to None to retain the placeholder rather than book +credit.
        # 2026-08-20 (round-2 review: the original trigger_level-decay fix only
        # covered the `not short_only_stop` branch above — this MKT-025 branch
        # was left recording the static level too, an incomplete-scope gap,
        # currently dormant since short_only_stop=false on every tracked
        # config today). stop_level itself STAYS untouched here — it directly
        # feeds net_loss/the real booked P&L a few lines up (line 7710), unlike
        # the other branch where the real booking is fully internal to
        # super()._execute_stop_loss(). Only trigger_level's DB column changes.
        effective_trigger_level = self._get_effective_stop_level(entry, side)
        self._record_stop_to_db(
            entry, side, stop_level, actual_close_cost or None,
            effective_trigger_level=effective_trigger_level,
        )

        # MKT-033: Immediately try to sell the long leg if profitable
        if self.long_salvage_enabled and not self.dry_run:
            self._try_sell_long_leg(entry, side)

        return (
            f"MKT-025 Stop loss: Entry #{entry.entry_number} {side} "
            f"SHORT closed at ${effective_trigger_level:.2f} (long expires at settlement)"
        )

    # =========================================================================
    # MKT-033: LONG LEG SALVAGE (SELL PROFITABLE LONGS AFTER SHORT STOP)
    # =========================================================================

    def _try_sell_long_leg(self, entry, side: str, open_positions: list = None) -> bool:
        """
        MKT-033: Sell the surviving long leg if profitable after short stop.

        After MKT-025 stops only the short, the long leg normally expires worthless.
        On directional days, the long can appreciate. This method sells it if the
        gain covers round-trip commission ($5) plus max market order slippage ($5).

        Condition: (current_bid - open_price) × 100 × contracts >= min_profit

        P&L accounting: The long's original cost is already deducted from spread
        credit (and thus from the stop loss P&L). Selling the long is pure recovery
        revenue — added directly to total_realized_pnl.

        Args:
            entry: HydraIronCondorEntry with stopped side
            side: "call" or "put" — the side whose short was stopped
            open_positions: optional pre-fetched _read_open_positions()
                list, so a multi-entry salvage sweep fetches once. None
                lets _position_is_open fetch fresh.

        Returns:
            bool: True if long was sold successfully
        """
        # Path-B dry-run defense (2026-04-27): primary callers (the reconciliation
        # paths) are already gated, but defense-in-depth — calling
        # client.get_closed_position_price for a DRY_* UIC has no real-world
        # meaning and may surface confusing data.
        if self.dry_run:
            return False

        if side == "call":
            long_uic = entry.long_call_uic
            long_pos_id = entry.long_call_position_id
            long_open_price = entry.long_call_fill_price
            already_sold = getattr(entry, 'call_long_sold', False)
        else:
            long_uic = entry.long_put_uic
            long_pos_id = entry.long_put_position_id
            long_open_price = entry.long_put_fill_price
            already_sold = getattr(entry, 'put_long_sold', False)

        # Guard: already sold, or no long-leg instrument id.
        # DEF-3: gate on long_uic only — long_pos_id is None on IBKR
        # (no per-leg position id); gating on it would dead-code MKT-033
        # in live IBKR mode. The downstream _close_position_with_retry
        # keys on uic on the IB path, and registry.unregister(None) is
        # caught, so a None long_pos_id is harmless here.
        if already_sold or not long_uic:
            return False

        try:
            # Verify the long leg still exists on the broker (may have been
            # manually closed). F4.2: quantity-aware check via the
            # broker-agnostic _position_is_open — works for Saxo's per-leg
            # PositionId model AND IBKR's conid-keyed merged positions.
            right = "C" if side == "call" else "P"
            pos_exists = self._position_is_open(
                long_uic, right=right, positions=open_positions
            )
            if not pos_exists:
                logger.info(
                    f"MKT-033 AUTO: Entry #{entry.entry_number} long {side} "
                    f"(pos {long_pos_id}) no longer in Saxo — detecting external close"
                )
                # Look up actual sale price from closed positions (F5.4 —
                # broker-agnostic).
                closed = self._read_closed_position_price(
                    long_uic, buy_or_sell="Sell",
                    not_before=getattr(entry, "entry_time", None),
                    expect_quantity=getattr(entry, "contracts", None),
                )
                if closed and closed.get("closing_price", 0) > 0:
                    fill_price = closed["closing_price"]
                    revenue = fill_price * 100 * entry.contracts
                    # v8: close commission scales with the entry's own contract count,
                    # not current config (important when config flipped mid-day).
                    close_commission = self.commission_per_leg * entry.contracts

                    self._book_realized_pnl(revenue, entry)
                    self.daily_state.total_commission += close_commission
                    entry.close_commission += close_commission

                    if side == "call":
                        entry.call_long_sold = True
                        entry.call_long_sold_revenue = revenue
                        entry.long_call_position_id = None
                        entry.long_call_uic = None
                    else:
                        entry.put_long_sold = True
                        entry.put_long_sold_revenue = revenue
                        entry.long_put_position_id = None
                        entry.long_put_uic = None

                    try:
                        self.registry.unregister(long_pos_id)
                    except Exception:
                        pass

                    net_profit = revenue - close_commission
                    logger.info(
                        f"MKT-033 AUTO: Entry #{entry.entry_number} long {side} sold externally "
                        f"@ ${fill_price:.2f} (revenue=${revenue:.2f}, "
                        f"commission=${close_commission:.2f}, net=+${net_profit:.2f})"
                    )
                    self._log_safety_event(
                        "LONG_SOLD_EXTERNAL",
                        f"Entry #{entry.entry_number} long {side} sold externally "
                        f"@ ${fill_price:.2f}, revenue=${revenue:.2f}"
                    )
                else:
                    # ORDER-011 (2026-09-10): the long was SOLD — it did not
                    # evaporate. Booking $0 (and in fact booking NOTHING: the
                    # old branch never called _book_realized_pnl at all) simply
                    # deletes the long's value from realized P&L. A long that
                    # someone paid for is essentially never worth exactly zero.
                    #
                    # This matters MORE as of today: the opening-vs-closing
                    # filter added to get_closed_position_price deliberately
                    # returns None whenever it cannot distinguish a closing
                    # execution from an opening one, so this branch is now
                    # reached more often than it used to be. Fixing the lookup
                    # without fixing its fallback would have traded a wrong
                    # number for a missing one.
                    #
                    # Estimate from the live bid instead — the price the long
                    # could actually have been sold at — and mark it clearly as
                    # an ESTIMATE so the number is never mistaken for a fill.
                    # Fail closed on a stale/non-real-time quote: an estimate
                    # off a delayed quote is not better than no estimate.
                    est_revenue = 0.0
                    est_source = "none"
                    try:
                        q = self._read_option_quote(long_uic)
                        if q and self._option_quote_is_realtime(q):
                            est_bid = float(q.get("bid") or 0)
                            if est_bid > 0:
                                est_revenue = est_bid * 100 * entry.contracts
                                est_source = f"bid ${est_bid:.2f}"
                    except Exception as e:
                        logger.warning(
                            f"MKT-033 AUTO: quote lookup for the $0 fallback "
                            f"failed ({type(e).__name__}: {e})"
                        )

                    if est_revenue > 0:
                        est_commission = self.commission_per_leg * entry.contracts
                        self._book_realized_pnl(est_revenue, entry)
                        self.daily_state.total_commission += est_commission
                        entry.close_commission += est_commission
                        logger.warning(
                            f"MKT-033 AUTO: Entry #{entry.entry_number} long {side} "
                            f"sold externally but NO closing execution was readable — "
                            f"booking an ESTIMATE of ${est_revenue:.2f} from the live "
                            f"{est_source} (not an actual fill). Previously this booked "
                            f"NOTHING, silently deleting the long's value from P&L."
                        )
                        self._log_safety_event(
                            "LONG_SOLD_EXTERNAL_ESTIMATED",
                            f"Entry #{entry.entry_number} long {side} booked from "
                            f"quote estimate ${est_revenue:.2f} ({est_source}) — "
                            f"no closing execution readable"
                        )
                    else:
                        logger.critical(
                            f"MKT-033 AUTO: Entry #{entry.entry_number} long {side} "
                            f"sold externally, NO closing execution readable AND no "
                            f"usable real-time quote — booking $0. This UNDERSTATES "
                            f"realized P&L by whatever the long was worth; manual "
                            f"review recommended."
                        )

                    if side == "call":
                        entry.call_long_sold = True
                        entry.call_long_sold_revenue = est_revenue
                        entry.long_call_position_id = None
                        entry.long_call_uic = None
                    else:
                        entry.put_long_sold = True
                        entry.put_long_sold_revenue = est_revenue
                        entry.long_put_position_id = None
                        entry.long_put_uic = None
                    try:
                        self.registry.unregister(long_pos_id)
                    except Exception:
                        pass

                self._save_state_to_disk()
                return False  # Not sold by us, but accounted for

            # Fetch quote for bid price (broker-agnostic via _read_option_quote)
            quote = self._read_option_quote(long_uic)
            if not quote:
                logger.debug(f"MKT-033: No quote for Entry #{entry.entry_number} long {side} UIC {long_uic}")
                return False

            # IBKR-audit #11: don't price a salvage off a NON-real-time quote
            # (explicit 6509 D/Z/Y/N) — fail closed; the long simply isn't
            # salvaged this tick. Missing availability passes (see
            # _option_quote_is_realtime).
            if not self._option_quote_is_realtime(quote):
                logger.warning(
                    "MKT-033: Entry #%s long %s quote NOT real-time (6509=%r) — "
                    "skipping salvage", entry.entry_number, side,
                    quote.get("availability"),
                )
                return False

            bid = quote.get("bid") or 0
            if bid <= 0:
                return False

            # Guard: invalid open price (recovery/fill lookup failure) — skip to avoid false profit
            if not long_open_price or long_open_price <= 0:
                logger.warning(
                    f"MKT-033: Skipping Entry #{entry.entry_number} long {side} — "
                    f"invalid open price ${long_open_price}"
                )
                return False

            # Check profitability: appreciation must cover round-trip commission + slippage
            # 2-contract scaling: appreciation is already total $ (× entry.contracts);
            # threshold is per-entry-at-1c so scale by entry.contracts to preserve
            # the "cover round-trip commission + slippage" semantic.
            appreciation = (bid - long_open_price) * 100 * entry.contracts
            salvage_threshold = self.long_salvage_min_profit * entry.contracts
            if appreciation < salvage_threshold:
                logger.debug(
                    f"MKT-033: Entry #{entry.entry_number} long {side} below threshold: "
                    f"bid=${bid:.2f} - open=${long_open_price:.2f} = ${appreciation:.2f} "
                    f"< ${salvage_threshold:.2f} min ({entry.contracts}c)"
                )
                return False

            logger.info(
                f"MKT-033 LONG SALVAGE: Entry #{entry.entry_number} long {side} "
                f"bid=${bid:.2f} (open=${long_open_price:.2f}), appreciation=${appreciation:.2f} "
                f">= ${salvage_threshold:.2f} threshold ({entry.contracts}c) — selling via market order"
            )

            # Sell the long via market order — v8: pass entry.contracts so salvage
            # of a legacy 1c entry under 2c config still orders amount=1.
            success, fill_price, order_id = self._close_position_with_retry(
                long_pos_id, f"long_{side}", uic=long_uic, entry_number=entry.entry_number,
                contracts=entry.contracts,
            )

            if not success:
                logger.warning(f"MKT-033: Failed to sell Entry #{entry.entry_number} long {side}")
                return False

            # Calculate revenue from actual fill (or bid as fallback)
            actual_fill = fill_price if fill_price and fill_price > 0 else bid
            revenue = actual_fill * 100 * entry.contracts

            # Update P&L (revenue is pure recovery — long cost already in spread credit)
            self._book_realized_pnl(revenue, entry)

            # Commission for closing 1 leg
            # v8: use entry.contracts (stamped at entry creation) not current config —
            # preserves correct commission even if config flipped since this entry opened.
            close_commission = self.commission_per_leg * entry.contracts
            entry.close_commission += close_commission
            self.daily_state.total_commission += close_commission

            # Mark entry as long sold
            if side == "call":
                entry.call_long_sold = True
                entry.call_long_sold_revenue = revenue
                entry.long_call_position_id = None
                entry.long_call_uic = None
            else:
                entry.put_long_sold = True
                entry.put_long_sold_revenue = revenue
                entry.long_put_position_id = None
                entry.long_put_uic = None

            # Unregister from position registry
            try:
                self.registry.unregister(long_pos_id)
            except Exception as e:
                _swallow.note("salvage.registry_unregister", e)
                logger.debug(f"MKT-033: Registry unregister for {long_pos_id}: {e}")

            net_profit = revenue - close_commission
            logger.info(
                f"MKT-033 SOLD: Entry #{entry.entry_number} long {side} @ ${actual_fill:.2f} "
                f"(revenue=${revenue:.2f}, commission=${close_commission:.2f}, net=+${net_profit:.2f})"
            )

            # Log to Trades tab in Google Sheets
            try:
                if side == "call":
                    long_strike = entry.long_call_strike
                    strike_str = f"C:{long_strike} (long)"
                else:
                    long_strike = entry.long_put_strike
                    strike_str = f"P:{long_strike} (long)"

                self.trade_logger.log_trade(
                    action=f"{self.BOT_NAME} Salvage #{entry.entry_number} ({side.upper()})",
                    strike=strike_str,
                    price=actual_fill,
                    delta=0.0,
                    pnl=net_profit,  # Positive: revenue minus commission
                    saxo_client=self.broker,
                    underlying_price=self.current_price,
                    vix=self.current_vix,
                    option_type=f"MKT-033 Long {side.title()}",
                    trade_reason=f"Long Salvage | Open=${long_open_price:.2f} Close=${actual_fill:.2f} Rev=${revenue:.2f}"
                )
            except Exception as e:
                _swallow.note("salvage.sheets_log", e)
                logger.debug(f"MKT-033: Failed to log salvage to Sheets: {e}")

            # Send Telegram alert (MEDIUM priority — same as position closed)
            try:
                self.alert_service.send_alert(
                    alert_type=AlertType.POSITION_CLOSED,
                    title=f"MKT-033 Long Salvage — Entry #{entry.entry_number}",
                    message=(
                        f"Long {side} sold @ ${actual_fill:.2f} "
                        f"(open ${long_open_price:.2f}, +${bid - long_open_price:.2f} appreciation)\n"
                        f"Revenue: ${revenue:.0f} | Commission: ${close_commission:.0f} | "
                        f"Net: +${net_profit:.0f}"
                    ),
                    priority=AlertPriority.MEDIUM,
                    details={
                        "entry_number": entry.entry_number,
                        "side": side,
                        "fill_price": actual_fill,
                        "open_price": long_open_price,
                        "revenue": revenue,
                        "net_profit": net_profit,
                    },
                    contracts=entry.contracts,
                )
            except Exception:
                pass  # Alert failure shouldn't block trading

            # Log safety event for audit trail
            try:
                self._log_safety_event(
                    "MKT-033_LONG_SALVAGE",
                    f"Entry #{entry.entry_number} long {side} sold @ ${actual_fill:.2f} "
                    f"(open=${long_open_price:.2f}, revenue=${revenue:.2f}, net=+${net_profit:.2f})",
                    f"Salvaged +${net_profit:.2f}"
                )
            except Exception:
                pass  # Logging failure shouldn't block trading

            # Save state
            self._save_state_to_disk()
            return True

        except Exception as e:
            logger.warning(f"MKT-033: Error checking Entry #{entry.entry_number} long {side}: {e}")
            return False

    def _check_long_salvage(self):
        """
        MKT-033: Periodic check for profitable long legs to sell.

        Called from _handle_monitoring() after stop loss checks. Iterates all
        entries with stopped sides and unsold long legs, attempting to sell
        if the appreciation threshold is met.

        Only runs during regular market hours (9:30 AM - 4:00 PM ET).
        """
        if not self.long_salvage_enabled or self.dry_run:
            return

        # Only during regular market hours
        now = get_us_market_time()
        if now.hour < 9 or (now.hour == 9 and now.minute < 30) or now.hour >= 16:
            return

        # Fetch positions once for all long salvage checks (avoid N API calls).
        # F4.1: broker-agnostic — _read_open_positions returns [] on failure.
        open_positions = self._read_open_positions()
        if not open_positions:
            logger.warning("MKT-033: No open positions returned — skipping salvage sweep")
            return

        for entry in self.daily_state.entries:
            # Check call side: short stopped, long still open and unsold.
            # DEF-3: gate on the long leg's instrument id (*_uic) only —
            # IBKR has no per-leg position id, so gating on
            # *_position_id would dead-code MKT-033 in live IBKR mode.
            if entry.call_side_stopped and not getattr(entry, 'call_long_sold', False):
                if entry.long_call_uic:
                    self._try_sell_long_leg(entry, "call", open_positions)

            # Check put side: short stopped, long still open and unsold
            if entry.put_side_stopped and not getattr(entry, 'put_long_sold', False):
                if entry.long_put_uic:
                    self._try_sell_long_leg(entry, "put", open_positions)

    def _get_broker_pnl_for_entry(self, entry, positions=None):
        """MKT-025: Exclude stopped sides' positions from broker P&L lookup.

        When MKT-025 stops only the short leg, the long leg remains open.
        Its unrealized P&L would double-count a loss already booked into
        total_realized_pnl — so only non-stopped sides are summed.

        F4.7: matches legs by conid (``instrument_id``) against the
        broker-agnostic :meth:`_read_open_positions` shape, not by Saxo
        ``PositionId``. Note: if two entries genuinely share a conid (a
        merge — which MKT-013/015 strike deconfliction works to
        prevent), the merged position's P&L is attributed to each — a
        known limitation of any post-merge per-entry attribution.

        Args:
            entry: the entry to price.
            positions: pre-fetched :meth:`_read_open_positions` list, or
                None to fetch fresh.

        Returns:
            float — summed unrealized P&L of the entry's open legs.
        """
        # DRY-RUN coexistence (2026-06-23): a dry-run bot holds NO real broker
        # positions — the SHARED IBKR account carries the LIVE variant's (C's)
        # positions. Matching this simulated entry's conids against that account
        # returns C's P&L (the variant-B contamination, exposed once conids were
        # re-resolved to strikes overlapping C's). Use the SIMULATED mark.
        if getattr(self, "dry_run", False):
            return entry.unrealized_pnl
        try:
            if positions is None:
                positions = self._read_open_positions()

            # conids of legs on non-stopped sides
            conids = set()
            if not entry.call_side_stopped:
                for leg in ("short_call", "long_call"):
                    uic = getattr(entry, f"{leg}_uic", None)
                    if uic:
                        conids.add(uic)
            if not entry.put_side_stopped:
                for leg in ("short_put", "long_put"):
                    uic = getattr(entry, f"{leg}_uic", None)
                    if uic:
                        conids.add(uic)

            total_pnl = 0.0
            for pos in positions:
                if pos.get("instrument_id") in conids:
                    total_pnl += pos.get("unrealized_pnl") or 0
            return total_pnl

        except Exception as e:
            _swallow.note("pnl.broker_entry", e)
            logger.debug(f"Error getting broker P&L for Entry #{entry.entry_number}: {e}")
            return entry.unrealized_pnl

    def _calculate_stop_levels_hydra(self, entry: HydraIronCondorEntry):
        """
        Calculate stop loss levels for trend-following entries.

        - Full IC: stop = total_credit + buffer (call $0.75, put $1.75)
        - Put-only (MKT-039): credit + put_stop_buffer ($1.75)
        - Call-only (MKT-040): call_credit + theo $2.60 put + call_stop_buffer ($0.75)

        MKT-020/MKT-022 progressive tightening + regime-dependent credit minimums
        reduced skew from 3-7x to 1-3x.

        2-contract scaling: buffers, theoretical put, and MIN_STOP_LEVEL are stored
        in per-contract dollars. At `contracts_per_entry > 1` they must be multiplied
        by contracts_per_entry so they match the contracts-scaled credit/spread_value.

        Args:
            entry: HydraIronCondorEntry to calculate stops for
        """
        # Size from the ENTRY, not from config (2026-09-11). These are
        # identical today — this is called once, at entry time, immediately
        # after `entry.contracts = self.contracts_per_entry` — so this is
        # DEFENSIVE, not a live bug fix. It matters the moment either of two
        # things becomes true:
        #   * anything recalculates stops later, after a config change or a
        #     state restore carrying a different contract count; or
        #   * the combo/BAG path lands, where IBKR can partially fill the whole
        #     structure and `entry.contracts` becomes the only truth. The leg
        #     ladder cannot produce that today — ORDER-010 flattens an
        #     incompletable leg rather than keeping it — but a BAG order has no
        #     equivalent guard.
        # Sizing a stop off config while holding a different quantity gets the
        # trigger wrong in proportion, silently.
        n = getattr(entry, "contracts", None) or self.contracts_per_entry
        min_stop_level = 50.0 * n
        call_buf = self.call_stop_buffer * n
        put_buf = self.put_stop_buffer * n
        theo_put = self.downday_theoretical_put_credit * n

        if entry.call_only:
            # Only call spread placed
            credit = entry.call_spread_credit
            if credit < min_stop_level:
                # Routine for narrow-spread variants (Brandon 10c): the credit is
                # below the MIN_STOP_LEVEL floor, so the floor sets the stop. NOT
                # an error — logged INFO to avoid CRITICAL alert-fatigue.
                logger.info(f"Credit ${credit:.2f} below ${min_stop_level:.2f} min-stop floor — using floor for stop ({n}c)")
                credit = min_stop_level

            # All call-only entries use theoretical put for stop calculation:
            # stop = call_credit + theoretical_put ($260) + buffer
            # This applies to MKT-035 (conditional), MKT-038 (FOMC T+1),
            # and MKT-040 (put non-viable) — consistent formula for all.
            base_stop = credit + theo_put
            override = getattr(entry, 'override_reason', None) or "mkt-040"
            logger.info(
                f"{override.upper()}: Call-only stop = call ${credit:.2f} + "
                f"theoretical put ${theo_put:.2f} + buffer ${call_buf:.2f} "
                f"= ${base_stop + call_buf:.2f} ({n}c)"
            )

            stop_level = base_stop + call_buf
            stop_level = max(stop_level, min_stop_level)

            entry.call_side_stop = stop_level
            entry.put_side_stop = 0  # No put side

        elif entry.put_only:
            # Only put spread placed
            credit = entry.put_spread_credit
            if credit < min_stop_level:
                # Routine for narrow-spread variants (Brandon 10c): credit below
                # the MIN_STOP_LEVEL floor → floor sets the stop. NOT an error.
                logger.info(f"Credit ${credit:.2f} below ${min_stop_level:.2f} min-stop floor — using floor for stop ({n}c)")
                credit = min_stop_level

            # MKT-039: Put-only stop = credit + $1.75 buffer (same pattern as full IC puts).
            # The $1.75 put buffer prevents false stops (walk-forward optimized); the old
            # 2× multiplier was redundant and inflated max loss.
            # Note: Call-only legacy keeps 2× because call buffer is only $0.10.
            base_stop = credit
            stop_level = base_stop + put_buf

            entry.put_side_stop = stop_level
            entry.call_side_stop = 0  # No call side
            logger.info(f"Stop level for put spread: ${stop_level:.2f} (credit ${credit:.2f} + buffer ${put_buf:.2f}, {n}c)")

        else:
            # Full IC — stop = total_credit + asymmetric buffer (call_stop_buffer,
            # put_stop_buffer). MKT-020/MKT-022 tightening + regime-dependent credit
            # minimums keep skew manageable.
            total_credit = entry.total_credit

            if total_credit < min_stop_level:
                # Routine for narrow-spread variants: total credit below the
                # MIN_STOP_LEVEL floor → floor sets the stop. NOT an error.
                logger.info(f"Total credit ${total_credit:.2f} below ${min_stop_level:.2f} min-stop floor — using floor for stop ({n}c)")
                total_credit = min_stop_level

            base_stop = total_credit
            call_stop_level = base_stop + call_buf
            put_stop_level = base_stop + put_buf

            entry.call_side_stop = call_stop_level
            entry.put_side_stop = put_stop_level
            if put_buf != call_buf:
                logger.info(
                    f"Stop level for full IC: call=${call_stop_level:.2f}, put=${put_stop_level:.2f} "
                    f"(total credit ${total_credit:.2f} + call buffer ${call_buf:.2f} / put buffer ${put_buf:.2f}, {n}c)"
                )
            else:
                logger.info(
                    f"Stop level for full IC: ${call_stop_level:.2f} per side "
                    f"(total credit: call=${entry.call_spread_credit:.2f} + put=${entry.put_spread_credit:.2f} = ${total_credit:.2f} + buffer ${call_buf:.2f}, {n}c)"
                )
            # MKT-042: Log initial decayed stop levels if buffer decay is active
            if (self.buffer_decay_start_mult is not None
                    and self.buffer_decay_start_mult > 1.0
                    and self.buffer_decay_hours is not None):
                eff_call = self._get_effective_stop_level(entry, "call")
                eff_put = self._get_effective_stop_level(entry, "put")
                logger.info(
                    f"MKT-042: Buffer decay ACTIVE — effective stops: call=${eff_call:.2f}, put=${eff_put:.2f} "
                    f"({self.buffer_decay_start_mult:.2f}× decaying to 1× over {self.buffer_decay_hours:.1f}h)"
                )

        # A2: %-of-width narrow-spread stop OVERRIDE — applied after all three
        # branches set the credit+buffer stops, so it covers call-only / put-only /
        # full-IC uniformly. Replaces each non-zero side's trigger with
        # pct × width × 100 × contracts. Config-gated (default OFF → A and
        # un-migrated C unchanged). Decay is bypassed for these stops in
        # _get_effective_stop_level so the % trigger isn't re-widened early-day.
        if getattr(self, "narrow_spread_stop_enabled", False):
            pct = self.narrow_spread_stop_pct
            for side in ("call", "put"):
                cur = getattr(entry, f"{side}_side_stop", 0) or 0
                if cur <= 0:
                    continue  # side not placed
                if side == "call":
                    width = (entry.long_call_strike or 0) - (entry.short_call_strike or 0)
                else:
                    width = (entry.short_put_strike or 0) - (entry.long_put_strike or 0)
                if width and width > 0:
                    # entry.contracts, not config — see _calculate_stop_levels_hydra.
                    n = getattr(entry, "contracts", None) or self.contracts_per_entry
                    new_stop = pct * width * 100 * n
                    setattr(entry, f"{side}_side_stop", new_stop)
                    logger.info(
                        f"A2: Entry #{entry.entry_number} {side} %-of-width stop = "
                        f"{pct:.0%} × {width:.0f}pt × {n}c = ${new_stop:.2f} "
                        f"(was credit+buffer ${cur:.2f})"
                    )

    # =========================================================================
    # OVERRIDE: P&L sanity validation for one-sided entries (Fix #39)
    # =========================================================================

    def _validate_pnl_sanity(self, entry: IronCondorEntry) -> Tuple[bool, str]:
        """
        DATA-003/DATA-004: Validate P&L values for one-sided entries.

        OVERRIDE (Fix #39, 2026-02-05): The parent class checks both call and put
        sides unconditionally. For one-sided entries (call_only or put_only),
        the non-placed side has zero prices, which triggers DATA-004 warnings
        every ~8 seconds. This override only validates the side that was actually
        placed.

        Args:
            entry: IronCondorEntry (or HydraIronCondorEntry) to validate

        Returns:
            Tuple of (is_valid, message)
        """
        if not PNL_SANITY_CHECK_ENABLED:
            return True, "P&L sanity check disabled"

        is_hydra_entry = isinstance(entry, HydraIronCondorEntry)

        # =====================================================================
        # CALL-ONLY ENTRY: Only validate call side prices
        # =====================================================================
        if is_hydra_entry and entry.call_only:
            # Only check call side - put side was never placed
            if not entry.call_side_stopped:
                call_long_sold = getattr(entry, 'call_long_sold', False)
                if entry.short_call_price == 0 and entry.long_call_price == 0 and not call_long_sold:
                    logger.warning(
                        f"DATA-004: Entry #{entry.entry_number} call side has zero prices "
                        f"(SC=${entry.short_call_price:.2f}, LC=${entry.long_call_price:.2f}) - skipping stop check"
                    )
                    return False, "Call side prices are zero"
                if not call_long_sold and (entry.short_call_price == 0 or entry.long_call_price == 0):
                    logger.warning(
                        f"DATA-004: Entry #{entry.entry_number} call side has partial zero prices "
                        f"(SC=${entry.short_call_price:.2f}, LC=${entry.long_call_price:.2f}) - skipping stop check"
                    )
                    return False, "Call side has partial zero price"

            # Check P&L bounds for call-only entry
            # Bounds scale with contracts via instance attrs (config-overridable
            # so 15c × narrow-spread variants don't trip a 1c-baseline floor).
            pnl = entry.unrealized_pnl
            n = max(1, getattr(entry, "contracts", self.contracts_per_entry))
            max_bound = self.max_pnl_per_ic * n
            min_bound = self.min_pnl_per_ic * n
            if pnl > max_bound:
                logger.error(
                    f"DATA-003: Impossible P&L for call-only Entry #{entry.entry_number}: "
                    f"${pnl:.2f} > max ${max_bound:.2f}"
                )
                return False, f"P&L too high: ${pnl:.2f}"
            if pnl < min_bound:
                logger.error(
                    f"DATA-003: Impossible P&L for call-only Entry #{entry.entry_number}: "
                    f"${pnl:.2f} < min ${min_bound:.2f}"
                )
                return False, f"P&L too low: ${pnl:.2f}"

            return True, "OK"

        # =====================================================================
        # PUT-ONLY ENTRY: Only validate put side prices
        # =====================================================================
        elif is_hydra_entry and entry.put_only:
            # Only check put side - call side was never placed
            if not entry.put_side_stopped:
                put_long_sold = getattr(entry, 'put_long_sold', False)
                if entry.short_put_price == 0 and entry.long_put_price == 0 and not put_long_sold:
                    logger.warning(
                        f"DATA-004: Entry #{entry.entry_number} put side has zero prices "
                        f"(SP=${entry.short_put_price:.2f}, LP=${entry.long_put_price:.2f}) - skipping stop check"
                    )
                    return False, "Put side prices are zero"
                if not put_long_sold and (entry.short_put_price == 0 or entry.long_put_price == 0):
                    logger.warning(
                        f"DATA-004: Entry #{entry.entry_number} put side has partial zero prices "
                        f"(SP=${entry.short_put_price:.2f}, LP=${entry.long_put_price:.2f}) - skipping stop check"
                    )
                    return False, "Put side has partial zero price"

            # Check P&L bounds for put-only entry — same contracts-aware
            # scaling as the call-only path above.
            pnl = entry.unrealized_pnl
            n = max(1, getattr(entry, "contracts", self.contracts_per_entry))
            max_bound = self.max_pnl_per_ic * n
            min_bound = self.min_pnl_per_ic * n
            if pnl > max_bound:
                logger.error(
                    f"DATA-003: Impossible P&L for put-only Entry #{entry.entry_number}: "
                    f"${pnl:.2f} > max ${max_bound:.2f}"
                )
                return False, f"P&L too high: ${pnl:.2f}"
            if pnl < min_bound:
                logger.error(
                    f"DATA-003: Impossible P&L for put-only Entry #{entry.entry_number}: "
                    f"${pnl:.2f} < min ${min_bound:.2f}"
                )
                return False, f"P&L too low: ${pnl:.2f}"

            return True, "OK"

        # =====================================================================
        # FULL IC: Use parent's validation for both sides
        # =====================================================================
        else:
            return super()._validate_pnl_sanity(entry)

    # =========================================================================
    # OVERRIDE: Price updates for one-sided entries (Fix #41, 2026-02-05)
    # =========================================================================

    def _repopulate_dry_conids(self, entry) -> None:
        """Dry-run: re-resolve any MISSING leg conids from the entry's persisted
        strikes, so the heartbeat marks from REAL quotes rather than the crude
        moneyness-blind _simulate_hydra_entry_prices fallback. Needed because the
        state file doesn't carry live conids, so every entry comes back conid-
        less after a restart-recovery (and the legacy one-sided sim never set
        them at all). Only resolves legs whose strike is set (skips
        inactive/skipped sides). `_get_option_uic` is conid-cached so repeated
        calls are cheap; a resolution failure leaves the leg None → fallback.
        """
        expiry = self._get_todays_expiry()
        if not expiry:
            return
        legs = (
            ("short_call", getattr(entry, "short_call_strike", 0), "Call"),
            ("long_call", getattr(entry, "long_call_strike", 0), "Call"),
            ("short_put", getattr(entry, "short_put_strike", 0), "Put"),
            ("long_put", getattr(entry, "long_put_strike", 0), "Put"),
        )
        for leg, strike, right in legs:
            if getattr(entry, f"{leg}_uic", 0):
                continue  # already resolved
            if not strike or strike <= 0:
                continue  # inactive / skipped side
            try:
                uic = self._get_option_uic(strike, right, expiry)
                if uic:
                    setattr(entry, f"{leg}_uic", uic)
            except Exception as e:
                _swallow.note("dryrun.conid_reresolve", e)
                logger.debug(f"[DRY RUN] conid re-resolve failed for {leg} @ {strike}: {e}")

    def _batch_update_entry_prices(self):
        """
        Override parent to handle Hydra one-sided entry simulation in dry-run
        AND capture Saxo bid/ask for backtest calibration (schema v6).

        In live mode: duplicate parent's batch logic but preserve bid/ask on
        each entry as transient attributes (short_call_bid, short_call_ask, etc.).
        These get written to spread_snapshots by _record_heartbeat_to_db.

        In dry-run mode: use _simulate_hydra_entry_prices() for one-sided entries.
        """
        if self.dry_run:
            # Path-B realism: if entry has real UICs (populated by Path-B
            # _simulate_entry), use REAL Saxo quotes. Fall back to simulation
            # only for entries lacking UICs (recovery edge cases).
            uic_map = {}
            legacy_entries = []
            for entry in self.daily_state.active_entries:
                call_done = entry.call_side_stopped or getattr(entry, 'call_side_expired', False) or getattr(entry, 'call_side_skipped', False)
                put_done = entry.put_side_stopped or getattr(entry, 'put_side_expired', False) or getattr(entry, 'put_side_skipped', False)
                if call_done and put_done:
                    continue
                has_uic = any(getattr(entry, f"{leg}_uic", 0) for leg in LEG_NAMES)
                if not has_uic:
                    # An entry can lack conids after a restart-recovery (state
                    # doesn't carry live conids) or from the legacy one-sided
                    # sim. Re-resolve them from the persisted strikes so we mark
                    # from REAL quotes instead of the moneyness-blind fallback
                    # (2026-06-23 — the variant-B put-only / restart marks bug).
                    self._repopulate_dry_conids(entry)
                    has_uic = any(getattr(entry, f"{leg}_uic", 0) for leg in LEG_NAMES)
                if has_uic:
                    for leg in LEG_NAMES:
                        uic = getattr(entry, f"{leg}_uic", 0)
                        if uic:
                            uic_map.setdefault(uic, []).append((entry, leg))
                else:
                    legacy_entries.append(entry)

            if uic_map:
                # F4.9: broker-agnostic batch quotes. _read_option_quotes_batch
                # returns {} on failure (never raises) — an empty result with
                # a non-empty uic_map means the fetch failed, so fall back to
                # simulation, preserving the old try/except behavior.
                quotes = self._read_option_quotes_batch(list(uic_map.keys()))
                if not quotes:
                    logger.warning(
                        "[DRY RUN] Real-quote batch fetch returned nothing — "
                        "using simulation"
                    )
                    for entry in self.daily_state.active_entries:
                        self._simulate_hydra_entry_prices(entry)
                    return
                for uic, targets in uic_map.items():
                    quote = quotes.get(uic)
                    if not quote:
                        # Per-leg quote miss — keep this leg's prior price
                        # rather than stamping a bogus 0.0.
                        continue
                    mid_price = self._quote_mid(quote)
                    bid = quote.get("bid") or None
                    ask = quote.get("ask") or None
                    for entry, leg in targets:
                        setattr(entry, f"{leg}_price", mid_price)
                        setattr(entry, f"{leg}_bid", bid)
                        setattr(entry, f"{leg}_ask", ask)
                        # v22: when this entry's marks were last refreshed, so
                        # `trade_stops.quoted_mid_age_seconds` can say how stale the
                        # mark behind `quoted_mid_at_stop` was when a stop was recorded.
                        entry._marks_refreshed_at = get_us_market_time()

            # Fall back to simulation for entries without UICs
            for entry in legacy_entries:
                self._simulate_hydra_entry_prices(entry)
                # v22: when this entry's marks were last refreshed, so
                # `trade_stops.quoted_mid_age_seconds` can say how stale the
                # mark behind `quoted_mid_at_stop` was when a stop was recorded.
                entry._marks_refreshed_at = get_us_market_time()
            return

        # Live mode: collect UICs + targets (mirror of parent logic)
        uic_map = {}  # UIC -> list of (entry, leg_name)
        for entry in self.daily_state.active_entries:
            if entry.call_side_stopped and entry.put_side_stopped:
                continue
            for leg in LEG_NAMES:
                uic = getattr(entry, f"{leg}_uic", 0)
                if uic:
                    uic_map.setdefault(uic, []).append((entry, leg))

        if not uic_map:
            return

        # F4.9: broker-agnostic batch quotes. An empty result with a
        # non-empty uic_map is a fetch failure — skip this tick's price
        # update (prior prices stand) rather than writing bogus zeros.
        quotes = self._read_option_quotes_batch(list(uic_map.keys()))
        if not quotes:
            logger.warning(
                "_batch_update_entry_prices: quote batch returned nothing "
                "— keeping prior prices for this tick"
            )
            return

        # Distribute prices + preserve bid/ask as transient attributes
        for uic, targets in uic_map.items():
            quote = quotes.get(uic)
            if not quote:
                # Per-leg quote miss — keep this leg's prior price rather
                # than stamping a bogus 0.0 onto a monitored position.
                continue
            mid_price = self._quote_mid(quote)
            # Raw bid/ask for calibration capture (v6 schema)
            bid = quote.get("bid") or None
            ask = quote.get("ask") or None
            for entry, leg in targets:
                setattr(entry, f"{leg}_price", mid_price)
                # Transient bid/ask — written to spread_snapshots each tick
                setattr(entry, f"{leg}_bid", bid)
                setattr(entry, f"{leg}_ask", ask)
                # v22: when this entry's marks were last refreshed, so
                # `trade_stops.quoted_mid_age_seconds` can say how stale the
                # mark behind `quoted_mid_at_stop` was when a stop was recorded.
                entry._marks_refreshed_at = get_us_market_time()

    def _simulate_hydra_entry_prices(self, entry: IronCondorEntry):
        """
        Simulate option prices for Hydra entries in dry-run mode.

        Similar to parent's _simulate_entry_prices but handles one-sided entries.

        Args:
            entry: The entry to simulate prices for
        """
        if not entry.entry_time:
            return

        # Calculate time decay factor (theta)
        hold_minutes = (get_us_market_time() - entry.entry_time).total_seconds() / 60
        decay_factor = 1 - (hold_minutes / 360)  # Assume ~6 hours to expiry
        decay_factor = max(0.1, decay_factor)  # Floor at 10%

        is_hydra_entry = isinstance(entry, HydraIronCondorEntry)

        # Set the legs so the spread VALUE starts at the credit and decays with
        # theta. spread_value = (short − long) × 100 × c, and long = short × 0.3,
        # so short × 0.7 × 100 × c = credit at decay=1 → short = credit/(70×c).
        # 2026-06-23 FIX: the old `credit / 100` ignored the contract count AND
        # the 0.7 spread factor, so the value STARTED at ~7× the credit → an
        # instant deep-negative P&L that then only time-decayed (the reported B
        # put-only bug). This fallback is still moneyness-BLIND — the real mark
        # comes from real quotes once conids are populated (Fix 1 above) — but
        # it at least no longer fabricates a 7× loss.
        c = max(1, int(getattr(entry, "contracts", 0) or self.contracts_per_entry or 1))
        if is_hydra_entry and entry.call_only:
            # Only simulate call side
            initial_short_price = entry.call_spread_credit / (70.0 * c)
            entry.short_call_price = initial_short_price * decay_factor
            entry.long_call_price = initial_short_price * decay_factor * 0.3

        elif is_hydra_entry and entry.put_only:
            # Only simulate put side
            initial_short_price = entry.put_spread_credit / (70.0 * c)
            entry.short_put_price = initial_short_price * decay_factor
            entry.long_put_price = initial_short_price * decay_factor * 0.3

        else:
            # Full IC. Each side starts at ~half the total credit and decays, so
            # call_value + put_value ≈ total_credit at entry. short × 0.7 × 100 ×
            # c = total_credit/2 → short = total_credit/(140×c). 2026-06-23 FIX:
            # the old `/200` ignored the contract count (and the 0.7 factor), so
            # at 10c it inflated the value ~7× → a fabricated deep-negative P&L
            # on any full IC that hit this fallback (e.g. after a restart-recovery
            # dropped its conids — the variant-B regression).
            initial_short_price = entry.total_credit / (140.0 * c)
            entry.short_call_price = initial_short_price * decay_factor
            entry.short_put_price = initial_short_price * decay_factor
            entry.long_call_price = initial_short_price * decay_factor * 0.3
            entry.long_put_price = initial_short_price * decay_factor * 0.3

    # =========================================================================
    # MKT-042: Effective stop level with buffer decay
    # =========================================================================

    def acting_stop_label(self) -> str:
        """Name the stop that will ACTUALLY fire, for log lines and status text.

        MIRRORS the decision site in ``_calculate_stop_levels_hydra`` (the A2
        %-of-width override) and ``_get_effective_stop_level`` (which bypasses
        MKT-042 decay in that mode). Anything that tells an operator which stop
        is primary must call this rather than hardcode a name — the Brandon
        breach advisory hardcoded "credit+buffer stop is primary" and was
        therefore WRONG on variant B from the 2026-07-24 swap onward, where
        ``narrow_spread_stop.enabled=true`` makes the 40%-of-width trigger the
        acting stop. It stayed wrong in ~2,200 WARNING lines.

        ``shadow`` is deliberately NOT consulted: the shadow variants are used
        with ``enabled=false`` and never act, so they cannot be the acting stop.
        """
        if getattr(self, "narrow_spread_stop_enabled", False):
            return "A2 %%-of-width (%.0f%% of width)" % (
                100.0 * float(getattr(self, "narrow_spread_stop_pct", 0.40)))
        return "credit+buffer"

    def _get_effective_stop_level(self, entry, side: str) -> float:
        """Return effective stop level with MKT-042 buffer decay applied.
        Used by heartbeat and Telegram for accurate cushion display."""
        base_stop = getattr(entry, f'{side}_side_stop', 0)
        # A2: in %-of-width mode the stop IS the % trigger; MKT-042 buffer decay
        # would re-widen it back toward max (the L-C2c trap), defeating the
        # tightening — so skip decay entirely for these stops.
        if getattr(self, "narrow_spread_stop_enabled", False):
            return base_stop
        if (self.buffer_decay_start_mult is not None
                and self.buffer_decay_hours is not None
                and self.buffer_decay_hours > 0
                and self.buffer_decay_start_mult > 1.0
                and hasattr(entry, 'entry_time') and entry.entry_time is not None):
            try:
                elapsed_h = (get_us_market_time() - entry.entry_time).total_seconds() / 3600
            except (TypeError, AttributeError):
                # entry_time may be a string after state file restore
                return base_stop
            decay_factor = max(0.0, min(1.0, 1.0 - elapsed_h / self.buffer_decay_hours))
            if decay_factor > 0:
                # 2-contract scaling: buffer is per-contract; scale via entry.contracts
                # to match the contract count the entry was placed at (not current config).
                buf = self.call_stop_buffer if side == "call" else self.put_stop_buffer
                extra = buf * entry.contracts * (self.buffer_decay_start_mult - 1) * decay_factor
                effective = base_stop + extra
                # L-C2c (2026-06-10): the decayed effective stop must stay BELOW the
                # spread_value clamp ceiling (width×100×contracts), or the credit+buffer
                # stop is physically UNFIRABLE — spread_value is clamped to that ceiling
                # (base_strategy L-C2b), so a trigger above it can never be reached. On
                # wide spreads the 2.5× buffer is a small fraction of width and this never
                # bites; on Brandon's NARROW 5pt spreads the decayed trigger can exceed
                # width, so cap at 0.9×ceiling to keep the stop reachable.
                if side == "call":
                    width = (getattr(entry, "long_call_strike", 0) or 0) - (getattr(entry, "short_call_strike", 0) or 0)
                else:
                    width = (getattr(entry, "short_put_strike", 0) or 0) - (getattr(entry, "long_put_strike", 0) or 0)
                if width and width > 0:
                    cap = 0.9 * width * 100 * max(int(getattr(entry, "contracts", 1)), 1)
                    return min(effective, cap)
                return effective
        return base_stop

    # MKT-036: Stop confirmation timer helper
    # =========================================================================

    def _log_stop_detail(self, entry, side: str, spread_value: float, stop_level: float, event: str):
        """Enhanced stop logging with bid/ask detail for diagnosing false stops."""
        sc_bid = getattr(entry, "short_call_bid", None)
        sc_ask = getattr(entry, "short_call_ask", None)
        lc_bid = getattr(entry, "long_call_bid", None)
        lc_ask = getattr(entry, "long_call_ask", None)
        sp_bid = getattr(entry, "short_put_bid", None)
        sp_ask = getattr(entry, "short_put_ask", None)
        lp_bid = getattr(entry, "long_put_bid", None)
        lp_ask = getattr(entry, "long_put_ask", None)

        if side == "call":
            if sc_bid is not None and sc_ask is not None:
                detail = (
                    f"SC bid={sc_bid:.2f}/ask={sc_ask:.2f} "
                    f"LC bid={lc_bid or 0:.2f}/ask={lc_ask or 0:.2f}"
                )
            else:
                detail = "no bid/ask data"
            # Cosmetic C-7: scale diagnostic ask/bid spread values by entry.contracts
            # so the STOP-DETAIL log line compares apples to apples against the
            # (already-scaled) spread_value and stop_level on the same line.
            _n = getattr(entry, "contracts", 1) or 1
            ask_sv = ((sc_ask or 0) - (lc_bid or 0)) * 100 * _n
            bid_sv = ((sc_bid or 0) - (lc_ask or 0)) * 100 * _n
        else:
            if sp_bid is not None and sp_ask is not None:
                detail = (
                    f"SP bid={sp_bid:.2f}/ask={sp_ask:.2f} "
                    f"LP bid={lp_bid or 0:.2f}/ask={lp_ask or 0:.2f}"
                )
            else:
                detail = "no bid/ask data"
            _n = getattr(entry, "contracts", 1) or 1
            ask_sv = ((sp_ask or 0) - (lp_bid or 0)) * 100 * _n
            bid_sv = ((sp_bid or 0) - (lp_ask or 0)) * 100 * _n

        logger.warning(
            f"STOP-DETAIL [{event}]: E#{entry.entry_number} {side} | "
            f"SV=${spread_value:.0f} vs trigger=${stop_level:.0f} | "
            f"mid_sv=${spread_value:.0f} ask_sv=${ask_sv:.0f} bid_sv=${bid_sv:.0f} | "
            f"{detail}"
        )

    def _settlement_hold_active(self, entry, side: str, spread_value: float) -> bool:
        """A2: True when a defined-risk spread is already deep ITM within the final
        minutes before the 4pm cash settlement, so we should HOLD rather than buy
        it back through a wide late-day quote. Only active in the %-of-width regime
        (config-gated) — A and un-migrated C are unaffected.
        """
        if not getattr(self, "settlement_hold_enabled", False):
            return False
        if not getattr(self, "narrow_spread_stop_enabled", False):
            return False
        if side == "call":
            width = (getattr(entry, "long_call_strike", 0) or 0) - (getattr(entry, "short_call_strike", 0) or 0)
        else:
            width = (getattr(entry, "short_put_strike", 0) or 0) - (getattr(entry, "long_put_strike", 0) or 0)
        if not width or width <= 0:
            return False
        max_val = width * 100 * max(int(getattr(entry, "contracts", 1)), 1)
        if max_val <= 0 or spread_value < self.settlement_hold_itm_pct * max_val:
            return False  # not deep ITM enough
        try:
            now = get_us_market_time()
            close_dt = now.replace(hour=16, minute=0, second=0, microsecond=0)
            mins_to_close = (close_dt - now).total_seconds() / 60.0
        except Exception:
            return False
        if 0 <= mins_to_close <= self.settlement_hold_minutes:
            logger.warning(
                f"A2 SETTLEMENT-HOLD: E#{entry.entry_number} {side} deep ITM "
                f"(SV ${spread_value:.0f} >= {self.settlement_hold_itm_pct:.0%} of ${max_val:.0f} max) "
                f"with {mins_to_close:.0f}min to close — HOLDING to 4pm cash settlement "
                f"(intrinsic for $0) instead of a wide-quote buy-back."
            )
            return True
        return False

    def _check_stop_with_confirmation(self, entry, side: str, spread_value: float, stop_level: float) -> Optional[str]:
        """
        MKT-036: Check stop with confirmation timer (when enabled).
        MKT-042: Time-decaying buffer — wider stop early, normal after decay_hours.
        MKT-046: Two-consecutive-breach filter (when MKT-036 disabled).

        When MKT-036 is disabled, MKT-046 requires the breach to persist for
        two consecutive heartbeat cycles (2-5 seconds) before executing. This
        filters momentary bid/ask spikes that inflate mid-price without a real
        underlying move — confirmed as the cause of 80% of false call stops.

        Returns stop result string if stop executed, or None.
        """
        # MKT-042: Apply time-decaying buffer via shared helper
        stop_level = self._get_effective_stop_level(entry, side)

        # MKT-046 minimum confirmation time (seconds). Breach must persist for
        # at least this long before executing. Originally built to filter
        # momentary bid/ask spikes that inflate mid-price (documented cause of
        # 80% of false call stops at the time — see
        # docs/HYDRA_STRATEGY_SPECIFICATION.md, and NOT part of Tammy
        # Chambless's or Sandvand's original MEIC research — a CALYPSO-only
        # addition, v1.23.0). Now configurable per variant via
        # self.mkt046_confirm_seconds (default 10.0, set in __init__) — was a
        # hardcoded constant here until a 2026-08-28 full-history study of
        # B+C found zero cases where waiting ever avoided a stop that didn't
        # happen anyway, and the wait made the eventual exit worse in 19 of
        # 22 delayed stops (never better). B, C, F, and G all set this to
        # 0.0 as of 2026-08-28 (same day, second change) — extended past B
        # once C's own independent data confirmed the same result and it was
        # established the mechanism was never part of any of these
        # strategies' original research in the first place; F/G have their
        # own real-money risk at zero (dry-run-locked) so the extension
        # didn't need each variant's own historical proof first. D/E (the
        # calendar variants) have a SEPARATE, un-investigated "MKT-046
        # analogue" of their own in calendar_strategy_base.py /
        # double_calendar_strategy.py — deliberately not touched here.

        if spread_value >= stop_level:
            # A2 SETTLEMENT-HOLD: on a defined-risk spread already deep ITM in the
            # final minutes before the 4pm close, prefer the cash settlement (pays
            # intrinsic for $0) over a wide-quote marketable buy-back that can
            # realize WORSE than intrinsic. The defined max loss already caps the
            # risk. Checked BEFORE the severity bypass so even a 2× breach holds.
            if self._settlement_hold_active(entry, side, spread_value):
                setattr(entry, f'{side}_breach_time', None)
                return None
            # L-M6: severity bypass. MKT-046's 10s confirmation exists to filter
            # momentary bid/ask spikes — but a breach FAR beyond the stop is a
            # real fast move, not a spike. Waiting 10s lets the loss balloon (and
            # compounds L-H3). Execute IMMEDIATELY when the spread is at least
            # MKT046_SEVERITY_MULT × the stop level. 2.0× (spread value DOUBLE the
            # stop) is deliberately conservative: a 2× breach is unambiguously a
            # real adverse move, not a momentary spike, so this preserves MKT-046's
            # spike-filtering for the common 1–2× breach band (re-audit money-path).
            MKT046_SEVERITY_MULT = 2.0
            if stop_level > 0 and spread_value >= MKT046_SEVERITY_MULT * stop_level:
                self._log_stop_detail(entry, side, spread_value, stop_level, "SEVERITY_BYPASS")
                logger.warning(
                    f"MKT-046: E#{entry.entry_number} {side} SEVERITY BYPASS — "
                    f"SV ${spread_value:.0f} >= {MKT046_SEVERITY_MULT}x trigger "
                    f"${stop_level:.0f}; executing immediately (no 10s confirm)"
                )
                setattr(entry, f'{side}_breach_time', None)
                return self._execute_stop_loss(entry, side)

            breach_time = getattr(entry, f'{side}_breach_time', None)
            now = datetime.now()

            if breach_time is None:
                # First breach — start timer
                setattr(entry, f'{side}_breach_time', now)
                self._log_stop_detail(entry, side, spread_value, stop_level, "FIRST_BREACH")
                confirm_secs = self.stop_confirmation_seconds if self.stop_confirmation_enabled else self.mkt046_confirm_seconds
                logger.info(
                    f"MKT-046: E#{entry.entry_number} {side} breached stop "
                    f"(SV=${spread_value:.0f} >= ${stop_level:.0f}), "
                    f"confirming {confirm_secs}s..."
                )
            else:
                elapsed = (now - breach_time).total_seconds()
                confirm_secs = self.stop_confirmation_seconds if self.stop_confirmation_enabled else self.mkt046_confirm_seconds
                if elapsed >= confirm_secs:
                    # Confirmed — breach persisted long enough
                    self._log_stop_detail(entry, side, spread_value, stop_level, "CONFIRMED")
                    logger.info(
                        f"MKT-046: E#{entry.entry_number} {side} CONFIRMED "
                        f"after {elapsed:.0f}s (threshold {confirm_secs}s)"
                    )
                    setattr(entry, f'{side}_breach_time', None)
                    setattr(entry, f'{side}_confirm_secs_at_stop', int(elapsed))
                    return self._execute_stop_loss(entry, side)
                else:
                    self._log_stop_detail(entry, side, spread_value, stop_level,
                                          f"CONFIRMING ({elapsed:.0f}s/{confirm_secs}s)")
        else:
            # Spread recovered below stop level — reset timer
            breach_time = getattr(entry, f'{side}_breach_time', None)
            if breach_time is not None:
                elapsed = (datetime.now() - breach_time).total_seconds()
                count = getattr(entry, f'{side}_breach_count', 0) + 1
                setattr(entry, f'{side}_breach_count', count)
                setattr(entry, f'{side}_breach_time', None)
                self.daily_state.stops_avoided_mkt036 += 1
                self._log_stop_detail(entry, side, spread_value, stop_level, "RECOVERED")
                logger.info(
                    f"MKT-046: E#{entry.entry_number} {side} RECOVERED after {elapsed:.0f}s "
                    f"(breach #{count}, SV=${spread_value:.0f} < ${stop_level:.0f})"
                )
                self._log_safety_event(
                    event_type="MKT-046_FALSE_STOP_AVOIDED",
                    details=(
                        f"Entry #{entry.entry_number} {side}: recovered after {elapsed:.0f}s | "
                        f"SV: ${spread_value:.0f} < ${stop_level:.0f} | Breach #{count}"
                    ),
                    result="Stop avoided"
                )
        return None

    # =========================================================================
    # OVERRIDE: Stop loss checking for one-sided entries
    # =========================================================================

    def _check_stop_losses(self) -> Optional[str]:
        """
        Check all active entries for stop loss triggers.

        Overrides parent to handle one-sided entries correctly.
        Prices are batch-fetched via _batch_update_entry_prices() before the loop.

        Returns:
            str describing stop action taken, or None
        """
        # Batch-fetch ALL option prices in a single API call
        self._batch_update_entry_prices()

        # Price-based stop: SPX price from the per-loop REST snapshot taken in
        # _update_market_data (no streaming in REST-only mode); freshness is
        # bounded by the heartbeat cadence.
        price_stop_pts = self.price_based_stop_points  # None = use credit-based stop
        spx_now = self.current_price if price_stop_pts is not None else 0.0

        for entry in self.daily_state.active_entries:
            # Handle as HydraIronCondorEntry if possible
            is_hydra_entry = isinstance(entry, HydraIronCondorEntry)

            if is_hydra_entry and entry.call_only:
                # Only check call side
                if entry.call_side_stopped:
                    continue

                pnl_valid, pnl_message = self._validate_pnl_sanity(entry)
                if not pnl_valid:
                    logger.error(f"DATA-003: Skipping stop check - {pnl_message}")
                    continue

                if price_stop_pts is not None:
                    # Price-based: stop when SPX >= short_call - N pts
                    if spx_now > 0 and entry.short_call_strike > 0:
                        trigger = entry.short_call_strike - price_stop_pts
                        if spx_now >= trigger:
                            logger.warning(
                                f"PRICE-STOP E#{entry.entry_number} call-only: "
                                f"SPX {spx_now:.2f} >= trigger {trigger:.2f} "
                                f"(short_call={entry.short_call_strike:.0f} - {price_stop_pts}pts)"
                            )
                            result = self._execute_stop_loss(entry, "call")
                            if result:
                                return result
                else:
                    MIN_VALID_STOP = 50.0
                    if entry.call_side_stop < MIN_VALID_STOP:
                        logger.error(f"SAFETY: Invalid call stop ${entry.call_side_stop:.2f}")
                        continue
                    result = self._check_stop_with_confirmation(entry, "call", entry.call_spread_value, entry.call_side_stop)
                    if result:
                        return result
                    # MKT-041: Cushion recovery check (only if stop didn't fire)
                    result = self._check_cushion_recovery(entry, "call", entry.call_spread_value, entry.call_side_stop)
                    if result:
                        return result

            elif is_hydra_entry and entry.put_only:
                # Only check put side
                if entry.put_side_stopped:
                    continue

                pnl_valid, pnl_message = self._validate_pnl_sanity(entry)
                if not pnl_valid:
                    logger.error(f"DATA-003: Skipping stop check - {pnl_message}")
                    continue

                if price_stop_pts is not None:
                    # Price-based: stop when SPX <= short_put + N pts
                    if spx_now > 0 and entry.short_put_strike > 0:
                        trigger = entry.short_put_strike + price_stop_pts
                        if spx_now <= trigger:
                            logger.warning(
                                f"PRICE-STOP E#{entry.entry_number} put-only: "
                                f"SPX {spx_now:.2f} <= trigger {trigger:.2f} "
                                f"(short_put={entry.short_put_strike:.0f} + {price_stop_pts}pts)"
                            )
                            result = self._execute_stop_loss(entry, "put")
                            if result:
                                return result
                else:
                    MIN_VALID_STOP = 50.0
                    if entry.put_side_stop < MIN_VALID_STOP:
                        logger.error(f"SAFETY: Invalid put stop ${entry.put_side_stop:.2f}")
                        continue
                    result = self._check_stop_with_confirmation(entry, "put", entry.put_spread_value, entry.put_side_stop)
                    if result:
                        return result
                    # MKT-041: Cushion recovery check (only if stop didn't fire)
                    result = self._check_cushion_recovery(entry, "put", entry.put_spread_value, entry.put_side_stop)
                    if result:
                        return result

            else:
                # Full IC
                # FIX #47: Check stopped/expired/skipped for completeness
                call_done = entry.call_side_stopped or entry.call_side_expired or entry.call_side_skipped
                put_done = entry.put_side_stopped or entry.put_side_expired or entry.put_side_skipped
                if call_done and put_done:
                    continue

                pnl_valid, pnl_message = self._validate_pnl_sanity(entry)
                if not pnl_valid:
                    logger.error(f"DATA-003: Skipping stop check - {pnl_message}")
                    continue

                MIN_VALID_STOP = 50.0
                if not call_done:
                    if price_stop_pts is not None:
                        # Price-based: stop when SPX >= short_call - N pts
                        if spx_now > 0 and entry.short_call_strike > 0:
                            trigger = entry.short_call_strike - price_stop_pts
                            if spx_now >= trigger:
                                logger.warning(
                                    f"PRICE-STOP E#{entry.entry_number} call (IC): "
                                    f"SPX {spx_now:.2f} >= trigger {trigger:.2f} "
                                    f"(short_call={entry.short_call_strike:.0f} - {price_stop_pts}pts)"
                                )
                                result = self._execute_stop_loss(entry, "call")
                                if result:
                                    return result
                    else:
                        if entry.call_side_stop < MIN_VALID_STOP:
                            logger.error(f"SAFETY: Invalid call stop ${entry.call_side_stop:.2f} for Entry #{entry.entry_number}")
                        else:
                            result = self._check_stop_with_confirmation(entry, "call", entry.call_spread_value, entry.call_side_stop)
                            if result:
                                return result
                            # MKT-041: Cushion recovery check
                            result = self._check_cushion_recovery(entry, "call", entry.call_spread_value, entry.call_side_stop)
                            if result:
                                return result

                if not put_done:
                    if price_stop_pts is not None:
                        # Price-based: stop when SPX <= short_put + N pts
                        if spx_now > 0 and entry.short_put_strike > 0:
                            trigger = entry.short_put_strike + price_stop_pts
                            if spx_now <= trigger:
                                logger.warning(
                                    f"PRICE-STOP E#{entry.entry_number} put (IC): "
                                    f"SPX {spx_now:.2f} <= trigger {trigger:.2f} "
                                    f"(short_put={entry.short_put_strike:.0f} + {price_stop_pts}pts)"
                                )
                                result = self._execute_stop_loss(entry, "put")
                                if result:
                                    return result
                    else:
                        if entry.put_side_stop < MIN_VALID_STOP:
                            logger.error(f"SAFETY: Invalid put stop ${entry.put_side_stop:.2f} for Entry #{entry.entry_number}")
                        else:
                            result = self._check_stop_with_confirmation(entry, "put", entry.put_spread_value, entry.put_side_stop)
                            if result:
                                return result
                            # MKT-041: Cushion recovery check
                            result = self._check_cushion_recovery(entry, "put", entry.put_spread_value, entry.put_side_stop)
                            if result:
                                return result

        return None

    def _check_cushion_recovery(self, entry: HydraIronCondorEntry, side: str,
                                 spread_value: float, stop_level: float) -> Optional[str]:
        """
        MKT-041: Cushion recovery exit — close a side that nearly stopped then recovered.

        If spread_value reaches >= nearstop_pct × stop_level (danger zone), set a flag.
        If the flag is set AND spread_value drops to <= recovery_pct × stop_level, close it.

        Returns:
            str describing close action, or None
        """
        if self.cushion_nearstop_pct is None or self.cushion_recovery_pct is None:
            return None
        if stop_level <= 0 or spread_value <= 0:
            return None

        ratio = spread_value / stop_level

        # Track danger zone entry
        if side == "call":
            if ratio >= self.cushion_nearstop_pct:
                if not entry.call_hit_danger:
                    entry.call_hit_danger = True
                    logger.info(
                        f"MKT-041 E#{entry.entry_number} call DANGER: "
                        f"spread_value ${spread_value:.0f} = {ratio:.1%} of stop ${stop_level:.0f}"
                    )
            # Check recovery (only if previously in danger)
            if entry.call_hit_danger and ratio <= self.cushion_recovery_pct:
                logger.warning(
                    f"MKT-041 E#{entry.entry_number} call RECOVERY EXIT: "
                    f"spread_value ${spread_value:.0f} = {ratio:.1%} of stop ${stop_level:.0f} "
                    f"(recovered from danger zone >= {self.cushion_nearstop_pct:.0%})"
                )
                return self._execute_stop_loss(entry, "call")
        else:  # put
            if ratio >= self.cushion_nearstop_pct:
                if not entry.put_hit_danger:
                    entry.put_hit_danger = True
                    logger.info(
                        f"MKT-041 E#{entry.entry_number} put DANGER: "
                        f"spread_value ${spread_value:.0f} = {ratio:.1%} of stop ${stop_level:.0f}"
                    )
            # Check recovery
            if entry.put_hit_danger and ratio <= self.cushion_recovery_pct:
                logger.warning(
                    f"MKT-041 E#{entry.entry_number} put RECOVERY EXIT: "
                    f"spread_value ${spread_value:.0f} = {ratio:.1%} of stop ${stop_level:.0f} "
                    f"(recovered from danger zone >= {self.cushion_nearstop_pct:.0%})"
                )
                return self._execute_stop_loss(entry, "put")

        return None

    # =========================================================================
    # OVERRIDE: Status summary with trend info
    # =========================================================================

    def get_status_summary(self) -> Dict:
        """
        Get current strategy status summary with trend info.

        Automatically refreshes trend detection if not checked in last 60 seconds
        to ensure heartbeat displays accurate trend data.

        Returns:
            Dict with status information including current trend and EMA values
        """
        # Refresh trend if not checked recently (every 30 seconds)
        # This ensures heartbeat shows current trend without excessive API calls
        now = get_us_market_time()
        if self._last_trend_check is None or (now - self._last_trend_check).total_seconds() >= 30:
            try:
                self._get_trend_signal()
            except Exception as e:
                logger.warning(f"Failed to refresh trend for status: {e}")

        status = super().get_status_summary()

        # Add trend info
        status['current_trend'] = self._current_trend.value if self._current_trend else "unknown"
        status['trend_enabled'] = self.trend_enabled

        # Add EMA values for detailed logging
        status['ema_short'] = self._last_ema_short
        status['ema_long'] = self._last_ema_long
        status['ema_diff_pct'] = self._last_ema_diff_pct

        # SPX vs open % for heartbeat display
        spx_ref = self.market_data.spx_open
        if spx_ref and spx_ref > 0 and self.current_price > 0:
            change_pct = (self.current_price - spx_ref) / spx_ref * 100
            status['spx_open'] = self.market_data.spx_open
            status['spx_high'] = self.market_data.spx_high
            status['spx_vs_open_pct'] = change_pct
            # Base-entry down-day call-only status
            status['base_downday_threshold'] = -(self.base_entry_downday_callonly_pct * 100) if self.base_entry_downday_callonly_pct else None
            status['base_downday_triggered'] = (
                self.base_entry_downday_callonly_pct is not None
                and change_pct <= -(self.base_entry_downday_callonly_pct * 100)
            )

        # MKT-018: Early close status for heartbeat display
        if self.early_close_enabled:
            if self._early_close_triggered:
                status['early_close_status'] = {
                    'triggered': True,
                    'trigger_time': self._early_close_time.strftime('%I:%M %p ET') if self._early_close_time else 'N/A',
                    'locked_pnl': self._early_close_pnl or 0,
                }
            elif self._next_entry_index >= len(self.entry_times) and len(self.daily_state.active_entries) > 0:
                unrealized = status.get('unrealized_pnl', 0)
                total_pnl = status['realized_pnl'] + unrealized
                net_pnl_val = total_pnl - status.get('total_commission', 0)
                active_legs = self._count_active_position_legs()
                close_cost = active_legs * self.early_close_cost_per_position
                capital = status.get('capital_deployed', 0)
                roc = (net_pnl_val - close_cost) / capital if capital > 0 else 0
                ec_dict: Dict[str, Any] = {
                    'tracking': True,
                    'roc': roc,
                    'threshold': self.early_close_roc_threshold,
                    'close_cost': close_cost,
                    'active_legs': active_legs,
                }
                # MKT-023: Add hold check preview for heartbeat display
                if self.hold_check_enabled:
                    pnl_after_close = net_pnl_val - close_cost
                    should_close, hold_details = self._check_hold_vs_close(pnl_after_close)
                    hold_details['should_close'] = should_close
                    ec_dict['hold_check'] = hold_details
                status['early_close_status'] = ec_dict
            else:
                status['early_close_status'] = {}

        # MKT-031: Continuous scout score for backtesting data
        if self.smart_entry_enabled and self._cached_chart_bars:
            spike_score = self._score_post_spike_calm()
            momentum_score = self._score_momentum_pause()
            total_score = spike_score + momentum_score
            status['scout_score'] = total_score
            status['scout_spike'] = spike_score
            status['scout_momentum'] = momentum_score

        return status

    def get_detailed_position_status(self) -> List[str]:
        """
        Get detailed position status lines with trend info.

        Returns:
            List of status lines for logging with EMA values
        """
        lines = super().get_detailed_position_status()

        # Add trend line at the start with actual EMA values
        if self._current_trend:
            if self._last_ema_short > 0 and self._last_ema_long > 0:
                diff_sign = "+" if self._last_ema_diff_pct >= 0 else ""
                trend_line = (
                    f"  Trend: {self._current_trend.value.upper()} | "
                    f"EMA{self.ema_short_period}: {self._last_ema_short:.2f} | "
                    f"EMA{self.ema_long_period}: {self._last_ema_long:.2f} | "
                    f"Diff: {diff_sign}{self._last_ema_diff_pct*100:.3f}%"
                )
            else:
                trend_line = f"  Trend: {self._current_trend.value.upper()} (EMA {self.ema_short_period}/{self.ema_long_period})"
            lines.insert(0, trend_line)

        # MKT-034: Add VIX gate shift info to heartbeat
        if self.vix_gate_enabled and self._vix_gate_resolved and self._vix_gate_start_slot > 0:
            lines.insert(0, f"  VIX-shift: slot {self._vix_gate_start_slot}")

        # SPX vs open indicator (after trend line, before entries)
        # Shows base entry mode (E1-E{N}) and conditional entry eligibility (E6/E7)
        spx_ref = self.market_data.spx_open
        if self._show_ic_schedule_in_heartbeat and spx_ref and spx_ref > 0 and self.current_price > 0:
            change_pct = (self.current_price - spx_ref) / spx_ref * 100
            sign = "+" if change_pct >= 0 else ""
            base_count = self._base_entry_count

            # Base-entry down-day call-only check
            base_downday_active = (
                self.base_entry_downday_callonly_pct is not None
                and change_pct <= -(self.base_entry_downday_callonly_pct * 100)
            )
            base_thr = self.base_entry_downday_callonly_pct * 100 if self.base_entry_downday_callonly_pct else 0
            if base_downday_active:
                base_label = f"E1-E{base_count}: call-only (>{base_thr:.2f}% drop)"
            else:
                base_label = f"E1-E{base_count}: full IC (<{base_thr:.2f}% drop)"

            # Conditional entry eligibility
            # When both up + down conditional are enabled at the same slot, show a
            # single combined line with both thresholds. Downday-035 (2026-04-19)
            # introduces the conditional_downday threshold (default 0.25%) for
            # call-only on down days — separate from legacy downday_threshold_pct.
            cond_parts = []
            upday_active = self.upday_putonly_enabled
            downday_active = self.downday_callonly_conditional_enabled
            upday_thr = self.upday_threshold_pct * 100 if upday_active else 0
            downday_thr = self.conditional_downday_threshold_pct * 100 if downday_active else 0

            if upday_active and downday_active:
                # Combined line showing active direction
                if change_pct >= upday_thr:
                    cond_parts.append(f"E6: put-only ({sign}{change_pct:.2f}% >= +{upday_thr:.2f}%, Upday-035)")
                elif change_pct < -downday_thr:
                    cond_parts.append(f"E6: call-only ({sign}{change_pct:.2f}% <= -{downday_thr:.2f}%, Downday-035)")
                else:
                    cond_parts.append(f"E6: pending (-{downday_thr:.2f}% / +{upday_thr:.2f}%)")
            elif upday_active:
                if change_pct >= upday_thr:
                    cond_parts.append(f"E6: put-only ({sign}{change_pct:.2f}% >= +{upday_thr:.2f}%)")
                else:
                    cond_parts.append(f"E6: pending (+{upday_thr:.2f}%)")
            elif downday_active:
                if change_pct < -downday_thr:
                    cond_parts.append(f"E6: call-only ({sign}{change_pct:.2f}% <= -{downday_thr:.2f}%)")
                else:
                    cond_parts.append(f"E6: pending (-{downday_thr:.2f}%)")

            cond_label = " | ".join(cond_parts) if cond_parts else ""
            separator = " | " if cond_label else ""

            insert_idx = 1 if lines else 0  # After trend line
            lines.insert(insert_idx,
                f"  {'Down' if change_pct < 0 else 'Up'}-day: SPX {sign}{change_pct:.2f}% vs open "
                f"({self.current_price:.1f} vs {spx_ref:.1f}) | "
                f"{base_label}{separator}{cond_label}"
            )

        return lines

    def _with_contracts_footer(self, lines: list) -> str:
        """Phase 2 T-4: Append a contract-count footer to Telegram command responses.

        Silent at contracts_per_entry == 1 (no change from legacy output). When > 1,
        adds a blank line + italic footer `_[Nc per entry — credit/stop/P&L scaled ×N]_`
        so every /status, /snapshot, /entry, /lastday, /week, /account, /stops,
        /config response is self-describing about scale. Complements T-1's
        auto-[Nc] prefix on push alerts.
        """
        n = getattr(self, "contracts_per_entry", 1) or 1
        if n > 1:
            lines = list(lines) + [
                "",
                f"_[{n}c per entry — credit / stop / P&L scaled ×{n}]_",
            ]
        return "\n".join(lines)

    def build_telegram_snapshot(self, variant_id: Optional[str] = None) -> str:
        """
        Build a formatted Telegram message showing current HYDRA position snapshot.

        Sent every 30 minutes during market hours after first entry.
        Uses Telegram legacy Markdown: *bold* only (no _ ` [ in message body).
        ``variant_id`` (item 6) routes ``/snapshot <name>`` to the named
        variant's unified view; None / "a" renders this (A) bot.

        Returns:
            str: Formatted Markdown message for Telegram
        """
        if variant_id and variant_id.strip().lower() != strategy_taxonomy.DEFAULT_ID:
            return self._build_telegram_variant_view(variant_id)
        lines = []

        # Market data header
        spx = self.current_price
        vix = self.current_vix
        lines.append(f"*SPX* {spx:,.2f}  *VIX* {vix:.2f}")

        # Trend line
        trend_str = self._current_trend.value.upper() if self._current_trend else "N/A"
        if self._last_ema_short > 0 and self._last_ema_long > 0:
            lines.append(f"Trend: {trend_str} (EMA {self._last_ema_short:.0f}/{self._last_ema_long:.0f})")
        else:
            lines.append(f"Trend: {trend_str}")

        # Entry count header — use effective count (E#1 @ 10:15 always dropped)
        total_entries = self._effective_total_entry_count()
        completed = self.daily_state.entries_completed
        active_count = len(self.daily_state.active_entries)
        lines.append("")
        lines.append(f"━━━ Entries {completed}/{total_entries} | Active {active_count} ━━━")

        # Fetch positions once for P&L calculations (F4.7: broker-agnostic;
        # _read_open_positions returns [] on failure — no try/except needed).
        positions = self._read_open_positions()

        # Per-entry details
        for entry in self.daily_state.entries:
            # Determine entry status icon
            call_stopped = entry.call_side_stopped
            put_stopped = entry.put_side_stopped
            call_expired = getattr(entry, 'call_side_expired', False)
            put_expired = getattr(entry, 'put_side_expired', False)
            call_skipped = getattr(entry, 'call_side_skipped', False)
            put_skipped = getattr(entry, 'put_side_skipped', False)

            call_done = call_stopped or call_expired or call_skipped
            put_done = put_stopped or put_expired or put_skipped

            # Check if this was a fully skipped entry (MKT-011)
            if call_skipped and put_skipped:
                lines.append("")
                lines.append(f"⏩ #{entry.entry_number} Skipped (MKT-011)")
                continue

            # Status icon logic:
            # - Green: all opened sides still active (skipped sides don't count against)
            # - Yellow: MKT-036 stop confirmation in progress
            # - Red: any opened side was stopped
            # A "done-bad" side is one that was stopped (actual loss).
            # A "done-ok" side is one that expired or was skipped (no negative impact).
            call_confirming = getattr(entry, 'call_breach_time', None) is not None
            put_confirming = getattr(entry, 'put_breach_time', None) is not None
            any_stopped = call_stopped or put_stopped
            # Check if all OPENED sides are done (exclude skipped sides)
            call_opened = not call_skipped
            put_opened = not put_skipped
            all_opened_done = (not call_opened or call_done) and (not put_opened or put_done)

            both_stopped = call_stopped and put_stopped
            if both_stopped:
                icon = "🔴"  # Both opened sides stopped (worst case)
            elif any_stopped:
                icon = "🟡"  # One side stopped (other active, expired, or skipped)
            elif call_confirming or put_confirming:
                icon = "🟡"  # MKT-036: Confirming stop
            else:
                icon = "🟢"  # All opened sides active or expired/skipped (good)

            # Strikes line — show "SKIP" for sides that weren't placed
            call_strike_str = (
                "SKIP"
                if call_skipped
                else f"{entry.short_call_strike:.0f}/{entry.long_call_strike:.0f}"
            )
            put_strike_str = (
                "SKIP"
                if put_skipped
                else f"{entry.short_put_strike:.0f}/{entry.long_put_strike:.0f}"
            )
            lines.append("")
            lines.append(
                f"{icon} #{entry.entry_number} "
                f"C:{call_strike_str} "
                f"P:{put_strike_str}"
            )

            # Credit, P&L, cushion line
            entry_pnl = self._get_broker_pnl_for_entry(entry, positions=positions)
            pnl_sign = "+" if entry_pnl >= 0 else ""

            # Cushion percentages (same logic as get_detailed_position_status)
            call_value = entry.call_spread_value if not call_stopped else 0
            put_value = entry.put_spread_value if not put_stopped else 0

            if call_skipped:
                call_str = "SKIP"
            elif call_stopped:
                # MKT-033: Show salvage revenue if long was sold
                if getattr(entry, 'call_long_sold', False):
                    call_str = f"SAL+${getattr(entry, 'call_long_sold_revenue', 0):.0f}"
                else:
                    call_str = "STOP"
            elif call_expired:
                call_str = "EXP"
            elif getattr(entry, 'call_breach_time', None) is not None:
                # MKT-036: Stop confirmation in progress
                elapsed = (datetime.now() - entry.call_breach_time).total_seconds()
                call_str = f"⏳{elapsed:.0f}s"
            else:
                eff_call = self._get_effective_stop_level(entry, "call")
                call_pct = ((eff_call - call_value) / eff_call * 100) if eff_call > 0 else 0
                call_str = f"{call_pct:.0f}%"

            if put_skipped:
                put_str = "SKIP"
            elif put_stopped:
                # MKT-033: Show salvage revenue if long was sold
                if getattr(entry, 'put_long_sold', False):
                    put_str = f"SAL+${getattr(entry, 'put_long_sold_revenue', 0):.0f}"
                else:
                    put_str = "STOP"
            elif put_expired:
                put_str = "EXP"
            elif getattr(entry, 'put_breach_time', None) is not None:
                # MKT-036: Stop confirmation in progress
                elapsed = (datetime.now() - entry.put_breach_time).total_seconds()
                put_str = f"⏳{elapsed:.0f}s"
            else:
                eff_put = self._get_effective_stop_level(entry, "put")
                put_pct = ((eff_put - put_value) / eff_put * 100) if eff_put > 0 else 0
                put_str = f"{put_pct:.0f}%"

            lines.append(
                f"   ${entry.total_credit:.0f} cr | "
                f"{pnl_sign}${entry_pnl:.0f} | "
                f"C:{call_str} P:{put_str}"
            )

        # P&L summary (use already-fetched positions to avoid second API call)
        realized = self.daily_state.total_realized_pnl
        unrealized = sum(
            self._get_broker_pnl_for_entry(e, positions=positions)
            for e in self.daily_state.active_entries
        )
        commission = self.daily_state.total_commission
        net_pnl = realized + unrealized - commission
        capital = self._calculate_capital_deployed()
        roc = (net_pnl / capital * 100) if capital > 0 else 0

        r_sign = "+" if realized >= 0 else ""
        u_sign = "+" if unrealized >= 0 else ""
        n_sign = "+" if net_pnl >= 0 else ""
        roc_sign = "+" if roc >= 0 else ""

        lines.append("")
        lines.append("━━━ P&L ━━━")
        lines.append(f"Real: {r_sign}${realized:.0f} | Unreal: {u_sign}${unrealized:.0f}")
        lines.append(f"Comm: -${commission:.0f}")
        lines.append(f"*Net: {n_sign}${net_pnl:.0f}* (ROC {roc_sign}{roc:.1f}%)")

        # Bottom info
        call_stops = self.daily_state.call_stops_triggered
        put_stops = self.daily_state.put_stops_triggered
        lines.append("")
        lines.append(f"Capital: ${capital:,.0f} | Stops: {call_stops}C/{put_stops}P")

        # Next entry (only if more pending)
        if self._next_entry_index < len(self.entry_times):
            next_time = self.entry_times[self._next_entry_index]
            lines.append(f"Next: #{self._next_entry_index + 1} @ {next_time.strftime('%I:%M %p')}")

        # Early close tracking (only when active)
        if self.early_close_enabled and self._early_close_triggered:
            ec_pnl = self._early_close_pnl or 0
            ec_time = self._early_close_time.strftime('%I:%M %p') if self._early_close_time else 'N/A'
            lines.append(f"Early Close: TRIGGERED @ {ec_time} (${ec_pnl:.0f})")
        elif (self.early_close_enabled and
              self._next_entry_index >= len(self.entry_times) and
              len(self.daily_state.active_entries) > 0):
            threshold_pct = self.early_close_roc_threshold * 100
            lines.append(f"Early Close: {roc_sign}{roc:.1f}% / {threshold_pct:.0f}% target")

        return self._with_contracts_footer(lines)

    # =========================================================================
    # VARIANT COMPARISON (1v1 dry-run experiment)
    # =========================================================================

    def _discover_variant_ids(self, group_id: Optional[str] = None) -> list:
        """Find all non-A variant ids that have current on-disk artifacts,
        restricted to a comparability ``group_id`` (the apples-to-apples fix).

        Globs ``data/variant_*/``. ``group_id`` defaults to the POLLER's group
        (variant A → ``ic_0dte``), so a bare call returns exactly ``["b", "c"]``
        as before — the hardcoded ``if vid == "d": continue`` guard is GONE,
        replaced by the taxonomy: D/E simply belong to ``calendar_multiday`` and
        are excluded from the IC group by data, not by a scattered ``if``.

        The artifact probed is family-specific so we never mistake a net-debit
        calendar for an IC: IC variants must have ``hydra_state.json``; calendar
        variants must have the calendar sidecar ``dc_open_trades.json`` OR
        ``dc_calendar.db``. Returns lowercase ids sorted alphabetically.
        """
        if group_id is None:
            group_id = strategy_taxonomy.group(strategy_taxonomy.variant_id()).id
        try:
            # Data root = the directory holding this (variant-A) bot's state
            # file — i.e. <repo>/data — the SAME root build_telegram_calendars /
            # _format_calendar_comparison use, so discovery and rendering agree.
            variant_dir = os.path.dirname(self.state_file)
            ids = []
            if not os.path.isdir(variant_dir):
                return []
            for name in os.listdir(variant_dir):
                if not name.startswith("variant_"):
                    continue
                vid = name[len("variant_"):]
                if not vid or vid == "a":
                    continue
                # Group-scoped: only consider variants registered to the target
                # comparability group (credit ICs vs net-debit calendars never mix).
                if strategy_taxonomy.meta(vid).group_id != group_id:
                    continue
                vdir = os.path.join(variant_dir, name)
                family = strategy_taxonomy.meta(vid).structure_family
                if family == "double_calendar":
                    # Calendar variants persist via a sidecar + isolated DB, NOT
                    # hydra_state.json. Either artifact existing means it ran.
                    if (os.path.exists(os.path.join(vdir, "dc_open_trades.json"))
                            or os.path.exists(os.path.join(vdir, "dc_calendar.db"))):
                        ids.append(vid)
                else:
                    if os.path.exists(os.path.join(vdir, "hydra_state.json")):
                        ids.append(vid)
            return sorted(ids)
        except Exception as e:
            logger.warning(f"Variant discovery failed: {e}")
            return []

    def _load_variant_state(self, vid: str) -> Optional[Dict]:
        """Read a non-A variant's state file. Returns None if not running today.

        Each variant writes to data/variant_<id>/hydra_state.json on every
        heartbeat. We trust the state file by 4 PM ET — all bots are on the
        same heartbeat cadence so by the time variant A's daily-summary
        trigger fires, the others' state files have today's final entries +
        total_realized_pnl.

        Stale-data guard: if the file's mtime is more than 30 minutes old, we
        treat the file as invalid (the variant is stopped or hung) and return
        None — that variant is silently dropped from the comparison rather
        than contributing a possibly-wrong delta.
        """
        try:
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
            state_path = os.path.join(project_root, "data", f"variant_{vid}", "hydra_state.json")
            if not os.path.exists(state_path):
                return None
            stale_threshold_seconds = 30 * 60  # 30 min — generous for end-of-day timing
            age = time.time() - os.path.getmtime(state_path)
            if age > stale_threshold_seconds:
                logger.info(
                    f"Variant {vid.upper()} state stale ({age/60:.1f} min old) — skipping in comparison"
                )
                return None
            with open(state_path, "r") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Failed to read variant {vid.upper()} state: {e}")
            return None

    def _build_variant_summary(self, state: Dict) -> Dict:
        """Distill a variant's state file into a summary dict shaped like
        get_daily_summary() so the formatter can use a uniform interface."""
        entries = state.get("entries", [])
        total_credit = state.get("total_credit_received", 0) or 0
        realized = state.get("total_realized_pnl", 0) or 0
        commission = state.get("total_commission", 0) or 0
        return {
            "date": state.get("date"),
            "entries_completed": state.get("entries_completed", 0),
            "total_credit": total_credit,
            "total_pnl": realized,
            "total_commission": commission,
            "net_pnl": realized - commission,
            "call_stops": state.get("call_stops_triggered", 0),
            "put_stops": state.get("put_stops_triggered", 0),
            "entries": entries,
        }

    def _build_telegram_variant_view(self, vid: str) -> str:
        """Pragmatic per-variant status for ``/status <name>`` (item 6, 2026-06-22).

        Renders a NAMED variant from its OWN state file (read off disk) so you
        can check B/C from Telegram without the dashboard. The poller's own
        variant (A) falls through to the full status view; the calendar group
        (D/E) points at ``/calendars`` (its debit-native renderer). One unified
        view — same shape regardless of which command (``/status`` / ``/snapshot``
        / ``/stops``) carried the name.
        """
        vid = (vid or "").strip().lower()
        meta = strategy_taxonomy.STRATEGIES.get(vid)
        if meta is None:
            valid = "/".join(strategy_taxonomy.STRATEGIES.keys())
            return f"Unknown variant '{vid}'. Valid: {valid} (or /calendars for D/E)."
        if vid == strategy_taxonomy.DEFAULT_ID:
            return self.build_telegram_status()  # this bot IS variant A
        if meta.group_id == "calendar_multiday":
            return (
                f"\U0001f4c5 {meta.display_name} ({vid.upper()}) is a multi-day "
                f"calendar — use /calendars for the D/E view."
            )
        state = self._load_variant_state(vid)
        if not state:
            return (
                f"{meta.display_name} ({vid.upper()}): no fresh state today "
                f"(variant stopped, or hasn't traded yet)."
            )
        s = self._build_variant_summary(state)
        return "\n".join([
            f"\U0001f4ca *{meta.display_name}* ({vid.upper()}) — _{meta.status}_",
            f"Date: {s.get('date', '?')}",
            f"Entries: {s.get('entries_completed', 0)} | "
            f"Credit: ${float(s.get('total_credit') or 0):.0f}",
            f"Realized: ${float(s.get('total_pnl') or 0):.2f} | "
            f"Comm: ${float(s.get('total_commission') or 0):.2f}",
            f"*Net P&L: ${float(s.get('net_pnl') or 0):.2f}*",
            f"Stops: {s.get('call_stops', 0)} call / {s.get('put_stops', 0)} put",
        ])

    def _read_variant_spread_width(self, vid: str) -> Optional[int]:
        """Read a non-A variant's actual max_spread_width from its config so
        the comparison message header reflects the real spread (not a
        hard-coded literal). Returns None if the file can't be read."""
        try:
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
            config_path = os.path.join(
                project_root, "bots", "hydra", "config", f"config_variant_{vid}.json"
            )
            with open(config_path, "r") as f:
                cfg = json.load(f)
            width = cfg.get("strategy", {}).get("max_spread_width")
            return int(width) if width is not None else None
        except Exception:
            return None

    def _peak_buffer_for_state(self, entries: list) -> tuple:
        """(call_pct, put_pct) — largest buffer utilization seen on any side.

        Accepts both formats:
        - dataclass entries (HydraIronCondorEntry from self.daily_state.entries)
        - dict entries (deserialized from variant B's state JSON file)

        Earlier version used `e.get(...)` which raised
        `'HydraIronCondorEntry' object has no attribute 'get'` when called
        from variant A's path with live entries — that crash silently
        suppressed the whole VARIANT_COMPARISON_DAILY Telegram alert today.
        """
        def _g(e, key, default=None):
            if isinstance(e, dict):
                return e.get(key, default)
            return getattr(e, key, default)

        peak_call = 0.0
        peak_put = 0.0
        for e in entries or []:
            if _g(e, "is_complete"):
                # only true after settlement-time _process_expired_credits;
                # during monitoring this is False so we still measure stress.
                # Once an entry is fully done we skip it (no live buffer).
                continue
            csv = _g(e, "call_spread_value")
            css = _g(e, "call_side_stop")
            if csv is not None and css and css > 0 and not _g(e, "call_side_stopped"):
                pct = min(100.0, max(0.0, csv / css * 100))
                if pct > peak_call:
                    peak_call = pct
            psv = _g(e, "put_spread_value")
            pss = _g(e, "put_side_stop")
            if psv is not None and pss and pss > 0 and not _g(e, "put_side_stopped"):
                pct = min(100.0, max(0.0, psv / pss * 100))
                if pct > peak_put:
                    peak_put = pct
        return (peak_call, peak_put)

    def _format_variant_comparison(
        self, a_summary: Dict, others: list
    ) -> str:
        """Build the multi-line comparison body used by both Telegram alert and
        the on-demand /compare command. ``others`` is a list of dicts:
        ``[{"id": "B", "summary": {...}, "spread": 110, "entries": [...]}]``.

        Renders A first, then each other variant with a Δ vs A line. Plain
        text (no Markdown) so the existing AlertService Telegram path renders
        it identically to other snapshot-style alerts.
        """
        from datetime import datetime as _dt
        date_str = a_summary.get("date") or _dt.now().strftime("%Y-%m-%d")

        a_net = a_summary.get("net_pnl", 0)
        a_spread = self.strategy_config.get("max_spread_width", "?")
        a_peak_c, a_peak_p = self._peak_buffer_for_state(self.daily_state.entries)

        lines = [
            f"🏁 HYDRA Variant Comparison · {date_str}",
            "",
            f"A ({a_spread}pt):  net {self._fmt_money(a_net)} | "
            f"{a_summary.get('entries_completed', 0)} entries | "
            f"{a_summary.get('call_stops', 0)+a_summary.get('put_stops', 0)} stops",
        ]

        # Per-other-variant net P&L line + capture deltas for the leader call
        deltas = []
        for o in others:
            v_id = o["id"].upper()
            v_summary = o["summary"]
            v_spread = o.get("spread")
            spread_str = f"{v_spread}pt" if v_spread is not None else "?pt"
            v_net = v_summary.get("net_pnl", 0)
            stops = v_summary.get("call_stops", 0) + v_summary.get("put_stops", 0)
            lines.append(
                f"{v_id} ({spread_str}): net {self._fmt_money(v_net)} | "
                f"{v_summary.get('entries_completed', 0)} entries | {stops} stops"
            )
            deltas.append((v_id, v_net - a_net))  # signed: + = beats A

        # Leader summary — N-way: highest net wins
        all_scores = [("A", a_net)]
        for v_id, d in deltas:
            all_scores.append((v_id, a_net + d))
        best = max(s for _, s in all_scores)
        leaders = [v for v, s in all_scores if abs(s - best) < 0.01]
        if len(leaders) > 1:
            winner_line = f"Tied: {', '.join(leaders)}"
        else:
            leader = leaders[0]
            runner_up = max(s for v, s in all_scores if v != leader)
            margin = best - runner_up
            base = abs(runner_up) if abs(runner_up) > 0.01 else abs(best)
            pct = (margin / base * 100) if base else 0
            winner_line = f"{leader} leads by {self._fmt_money(margin)} ({pct:.1f}%)"

        lines.append("")
        for v_id, d in deltas:
            lines.append(f"Δ {v_id}−A: {self._fmt_money(d, signed=True)}")
        lines.append(f"Leader: {winner_line}")
        lines.append("")

        # Total-credit + peak-buffer rows (A first, then each other)
        credit_parts = [f"A ${a_summary.get('total_credit', 0):.0f}"]
        for o in others:
            credit_parts.append(f"{o['id'].upper()} ${o['summary'].get('total_credit', 0):.0f}")
        lines.append(f"Total credit: {' | '.join(credit_parts)}")

        put_parts = [f"A {a_peak_p:.0f}%"]
        call_parts = [f"A {a_peak_c:.0f}%"]
        for o in others:
            o_peak_c, o_peak_p = self._peak_buffer_for_state(
                o["summary"].get("entries", [])
            )
            put_parts.append(f"{o['id'].upper()} {o_peak_p:.0f}%")
            call_parts.append(f"{o['id'].upper()} {o_peak_c:.0f}%")
        lines.append(f"Peak put buffer: {' | '.join(put_parts)}")
        lines.append(f"Peak call buffer: {' | '.join(call_parts)}")

        return "\n".join(lines)

    @staticmethod
    def _fmt_money(value: float, signed: bool = False) -> str:
        """Format dollar amount for variant-comparison messages."""
        sign = ""
        if signed and value > 0:
            sign = "+"
        elif value < 0:
            sign = "-"
        return f"{sign}${abs(value):.2f}"

    def _send_variant_comparison_summary(self) -> None:
        """End-of-day comparison alert. Fires only when:
         - This is variant A (HYDRA_VARIANT_ID is None — variant B never sends)
         - Variant B's state file exists and is fresh (< 30 min old)
         - Alerts are enabled in this bot's config
         - The alert hasn't already been sent for today's trading date

        Idempotency mirrors the parent log_daily_summary FIX-71/83 pattern:
        cumulative_metrics["variant_comparison_sent_date"] stores the YYYY-MM-DD
        of the most recent successful send. On restart after settlement,
        log_daily_summary's parent guard returns early but our override still
        invokes this method, so we need our OWN guard or the comparison alert
        would re-broadcast on every restart that day.

        Suppressed silently otherwise — never raises into the calling daily-
        summary path.
        """
        try:
            if HYDRA_VARIANT_ID is not None:
                # Variant B: never broadcasts, alerts.enabled=false anyway.
                return
            if not getattr(self, "alert_service", None):
                return

            # Idempotency: skip if we already sent today's comparison.
            today_et = get_us_market_time().date().isoformat()
            sent_date = self.cumulative_metrics.get("variant_comparison_sent_date", "")
            if sent_date == today_et:
                logger.debug(
                    f"Variant comparison already sent for {today_et} — skipping (idempotent)"
                )
                return

            others = self._collect_other_variants()
            if not others:
                return  # no non-A variants running or all stale
            a_summary = self.get_daily_summary()
            body = self._format_variant_comparison(a_summary, others)
            from shared.alert_service import AlertType, AlertPriority
            other_ids = ", ".join(o["id"].upper() for o in others)
            self.alert_service.send_alert(
                alert_type=AlertType.VARIANT_COMPARISON_DAILY,
                title=f"Variant A vs {other_ids} · {a_summary.get('date')}",
                message=body,
                priority=AlertPriority.LOW,
            )
            # Record successful send so a restart on the same trading day
            # doesn't re-broadcast. Persist via _save_cumulative_metrics so
            # the flag survives across restarts.
            self.cumulative_metrics["variant_comparison_sent_date"] = today_et
            try:
                self._save_cumulative_metrics(trading_date=today_et)
            except Exception as save_e:
                logger.warning(f"Failed to persist variant_comparison_sent_date: {save_e}")
            logger.info("Sent VARIANT_COMPARISON_DAILY alert (variant A → Telegram)")
        except Exception as e:
            logger.warning(f"Variant comparison alert send failed (non-fatal): {e}")

    def _collect_other_variants(self, group_id: Optional[str] = None) -> list:
        """Discover and load every non-A IC variant whose state file is fresh.

        Returns a list of dicts: ``[{"id": "b", "summary": {...}, "spread": 110,
        "entries": [...]}]`` sorted by id. Stale or missing variants are
        silently dropped — they just don't appear in the comparison.

        ``group_id`` (default = the poller's IC group) scopes discovery so this
        IC-shaped collector is never fed a net-debit calendar variant.
        """
        out = []
        for vid in self._discover_variant_ids(group_id):
            state = self._load_variant_state(vid)
            if not state:
                continue
            out.append({
                "id": vid,
                "summary": self._build_variant_summary(state),
                "spread": self._read_variant_spread_width(vid),
            })
        return out

    @staticmethod
    def _resolve_compare_group(selector: str) -> Optional[str]:
        """Map a free-text /compare selector to a canonical group_id, or None.

        Accepts the exact group id (``ic_0dte`` / ``calendar_multiday``), the
        group label (case-insensitive), or friendly aliases (``calendars``,
        ``calendar``, ``ic``, ``condor``, ``0dte``). Returns None for anything
        unrecognized so the caller refuses rather than guessing a group (the
        credit-vs-debit mix must stay impossible).
        """
        if not selector:
            return None
        s = selector.strip().lower()
        if s in strategy_taxonomy.GROUPS:
            return s
        for gid, g in strategy_taxonomy.GROUPS.items():
            if s == g.label.lower():
                return gid
        aliases = {
            "calendars": "calendar_multiday",
            "calendar": "calendar_multiday",
            "multiday": "calendar_multiday",
            "dc": "calendar_multiday",
            "ic": "ic_0dte",
            "condor": "ic_0dte",
            "ironcondor": "ic_0dte",
            "iron_condor": "ic_0dte",
            "0dte": "ic_0dte",
        }
        return aliases.get(s)

    def _format_calendar_comparison(self, group_id: str) -> str:
        """Calendar-native renderer for the ``calendar_multiday`` group.

        Reads EACH calendar-group member's (D and E) authoritative dry-run
        artifacts — the open-calendar SIDECAR (``dc_open_trades.json``) + the
        ``dc_outcomes`` table in its isolated ``dc_calendar.db`` — via
        ``dc_status``. Renders DEBIT-native (net_debit / open calendars /
        transformed-credit / outcomes). NEVER touches the IC credit/buffer/
        spread-width fields (those don't exist for a net-debit calendar and
        would be fabricated nonsense).

        Enumerates every registered calendar-group member from the taxonomy
        (not just a hardcoded ``variant_d``), labeled with its display name.
        """
        from bots.hydra.dc_status import dc_status, format_calendars_telegram
        from shared import strategy_taxonomy as _tax

        g = _tax.GROUPS.get(group_id)
        group_label = g.label if g else "Multi-day Calendar"
        data_root = os.path.dirname(self.state_file)  # variant A → data/

        sections = [f"📅 *{group_label}* — Calendar comparison (dry-run)"]
        rendered_any = False
        for vid in _tax.members(group_id):
            vdir = os.path.join(data_root, f"variant_{vid}")
            sidecar = os.path.join(vdir, "dc_open_trades.json")
            db = os.path.join(vdir, "dc_calendar.db")  # isolated calendar DB
            if not (os.path.exists(sidecar) or os.path.exists(db)):
                continue  # this calendar variant hasn't run — skip silently
            rendered_any = True
            name = _tax.display_name(vid)
            try:
                # Title the inner section with THIS member's display name so E
                # isn't mislabeled "Strategy D".
                body = format_calendars_telegram(
                    dc_status(sidecar, db), title=f"{name} ({vid.upper()})"
                )
            except Exception as e:
                logger.error("calendar status for variant %s failed: %s", vid, e)
                body = "status unavailable."
            sections.append(f"\n{body}")
        if not rendered_any:
            sections.append("\nNo calendar strategies have run yet.")
        return "\n".join(sections)

    def build_telegram_calendars(self) -> str:
        """Telegram /calendars command — thin alias to the calendar-group path
        of :meth:`build_telegram_compare`.

        The calendar group is a multi-day net-DEBIT family (D = DC Time Machine,
        E = SPY Double Calendar), deliberately kept OUT of the 0DTE iron-condor
        ``/compare`` head-to-head (credit/Sharpe are apples-to-oranges). This
        renders every calendar-group member's native view: open calendars
        (phase / risk-free / debit→credit) + recent outcomes. Available on
        variant A's poller; reads the calendars' files cross-variant.
        """
        return self.build_telegram_compare(group_id="calendar_multiday")

    def build_telegram_longstrangle(self) -> str:
        """Telegram ``/longstrangle`` — variant H's native, long-gamma view.

        NOT a ``/compare`` selector, and that is deliberate. H's group
        (``long_gamma_0dte``) has a single member and nothing else in the fleet
        shares its P&L shape — A/B/C/F/G sell premium and D/E are net debit but
        theta-POSITIVE — so there is no head-to-head to render and a credit-shaped
        comparison would state H's numbers backwards ("expired worthless" is the
        best outcome there and the maximum LOSS here).

        Reads H's isolated ``long_strangle.db`` cross-variant, the same way
        ``build_telegram_calendars`` reads D's and E's. Runs on variant A's
        poller.
        """
        from bots.hydra.ls_status import format_long_strangle_telegram, ls_status
        from shared import strategy_taxonomy as _tax

        data_root = os.path.dirname(self.state_file)  # variant A → data/
        today = get_us_market_time().strftime("%Y-%m-%d")
        sections = []
        for vid in _tax.members("long_gamma_0dte"):
            db = os.path.join(data_root, f"variant_{vid}", "long_strangle.db")
            if not os.path.exists(db):
                continue
            name = _tax.display_name(vid)
            try:
                sections.append(format_long_strangle_telegram(
                    ls_status(db, today), title=f"{name} ({vid.upper()})"))
            except Exception as e:
                logger.error("long-strangle status for variant %s failed: %s", vid, e)
                sections.append(f"{name} ({vid.upper()}): status unavailable.")
        if not sections:
            return ("🎯 *Long-Gamma 0DTE* — no long-strangle strategy has recorded "
                    "anything yet (variant H is dry-run-locked and not installed).")
        return "\n\n".join(sections)

    def build_telegram_compare(self, group_id: Optional[str] = None) -> str:
        """Telegram /compare command — group-scoped, on-demand comparison.

        ``group_id`` defaults to the POLLER's group (variant A → ``ic_0dte``),
        so a bare ``/compare`` reproduces the exact ``{a,b,c}`` IC head-to-head
        as before (behavior-preserving). The handler may also pass a group
        selector parsed from the command text (e.g. ``/compare calendars`` →
        ``calendar_multiday``).

        Comparison is scoped to ONE comparability group, so a credit IC and a
        net-debit calendar can NEVER share an axis. The renderer is chosen by
        the group's ``pnl_shape``/``structure_family``: the IC summary renderer
        for ``ic_0dte`` (credit), the calendar-native renderer for
        ``calendar_multiday`` (debit).
        """
        if HYDRA_VARIANT_ID is not None:
            return f"/compare is only available on variant A (this bot is variant {HYDRA_VARIANT_ID.upper()})."

        if group_id is None:
            group_id = strategy_taxonomy.group(strategy_taxonomy.variant_id()).id
        else:
            group_id = self._resolve_compare_group(group_id)
            if group_id is None:
                return (
                    "Unknown comparison group. Refusing to mix groups — pick one:\n"
                    "`/compare` (0DTE Iron Condor) or `/compare calendars` (Multi-day Calendar)."
                )

        g = strategy_taxonomy.GROUPS.get(group_id)
        if g is None:
            return f"Unknown comparison group {group_id!r}. Try `/compare` or `/compare calendars`."

        # Calendar group → debit-native renderer (reads sidecar + dc_calendar.db).
        if group_id == "calendar_multiday" or g.pnl_shape == "debit":
            return self._format_calendar_comparison(group_id)

        # IC (credit) group → the existing IC summary renderer, scoped to members.
        others = self._collect_other_variants(group_id)
        if not others:
            return (
                "No other variants running (or state files stale).\n"
                "Start one: `sudo systemctl start hydra_variant_b` "
                "or `sudo systemctl start hydra_variant_c`"
            )
        a_summary = self.get_daily_summary()
        return self._format_variant_comparison(a_summary, others)

    def log_daily_summary(self):
        """Override to fire the variant-comparison alert after the canonical
        daily summary completes. Variant A is the only sender; variant B's
        config disables alerts so it would no-op anyway."""
        super().log_daily_summary()
        self._send_variant_comparison_summary()

    # =========================================================================
    # TELEGRAM HISTORICAL DATA COMMANDS
    # =========================================================================

    def build_telegram_lastday(self) -> str:
        """
        Build a formatted Telegram message showing the most recent complete trading day.

        The Daily Summary tab only gets rows AFTER settlement (post 4 PM ET),
        so the last row is always the most recent complete day — no special
        weekend/holiday logic needed.

        Returns:
            str: Formatted Markdown message for Telegram
        """
        try:
            last_day = self.trade_logger.get_last_daily_summary()
            if not last_day:
                return "No trading data available yet."

            date_str = last_day.get("Date", "Unknown")

            # Market context
            spx_close = last_day.get("SPX Close", 0) or 0
            vix_close = last_day.get("VIX Close", 0) or 0

            # Activity
            entries = last_day.get("Entries Completed", 0) or 0
            skipped = last_day.get("Entries Skipped", 0) or 0
            full_ics = last_day.get("Full ICs", 0) or 0
            one_sided = last_day.get("One-Sided Entries", 0) or 0

            # Stops
            call_stops = last_day.get("Call Stops", 0) or 0
            put_stops = last_day.get("Put Stops", 0) or 0
            double_stops = last_day.get("Double Stops", 0) or 0

            # P&L
            total_credit = last_day.get("Total Credit ($)", 0) or 0
            expired_credits = last_day.get("Expired Credits ($)", 0) or 0
            stop_debits = last_day.get("Stop Loss Debits ($)", 0) or 0
            long_salvage = last_day.get("Long Salvage ($)", 0) or 0
            commission = last_day.get("Commission ($)", 0) or 0
            daily_pnl = last_day.get("Daily P&L ($)", 0) or 0
            roc = last_day.get("Return on Capital (%)", 0) or 0
            capital = last_day.get("Capital Deployed ($)", 0) or 0

            # Cumulative
            cum_pnl = last_day.get("Cumulative P&L ($)", 0) or 0

            # Early close
            early_close = last_day.get("Early Close", "No")
            early_close_time = last_day.get("Early Close Time", "")

            # Format P&L
            pnl_icon = "\U0001f7e2" if daily_pnl >= 0 else "\U0001f534"
            pnl_str = f"+${daily_pnl:,.0f}" if daily_pnl >= 0 else f"-${abs(daily_pnl):,.0f}"
            cum_str = f"+${cum_pnl:,.0f}" if cum_pnl >= 0 else f"-${abs(cum_pnl):,.0f}"

            lines = [
                f"\U0001f4c5 *HYDRA* | {date_str}",
                "",
                f"SPX {spx_close:,.2f}  |  VIX {vix_close:.2f}",
                "",
                "\u2501\u2501\u2501 Activity \u2501\u2501\u2501",
                f"Entries: {entries} placed, {skipped} skipped",
                f"Full ICs: {full_ics}  |  One-sided: {one_sided}",
                f"Stops: {call_stops}C / {put_stops}P / {double_stops}D",
                "",
                "\u2501\u2501\u2501 P&L Breakdown \u2501\u2501\u2501",
                f"Credit collected: ${total_credit:,.0f}",
                f"Expired (profit): ${expired_credits:,.0f}",
                f"Stop debits: -${abs(stop_debits):,.0f}",
            ]
            # MKT-033: Show long salvage revenue if any
            if long_salvage > 0:
                lines.append(f"Long salvage: +${long_salvage:,.0f}")
            lines += [
                f"Commission: -${abs(commission):,.0f}",
                "",
                f"{pnl_icon} *Net P&L: {pnl_str}*",
                f"ROC: {roc:.1f}%  |  Capital: ${capital:,.0f}",
            ]

            if str(early_close).lower() == "yes" and early_close_time:
                lines.append(f"Early Close: {early_close_time}")

            lines.append("")
            lines.append(f"Cumulative: {cum_str}")

            return self._with_contracts_footer(lines)

        except Exception as e:
            logger.error("Failed to build /lastday message: %s", e)
            return "Failed to retrieve last day data. Try again shortly."

    def build_telegram_account(self) -> str:
        """
        Build a formatted Telegram message showing lifetime HYDRA performance.

        Reads ALL rows from Daily Summary tab and aggregates.
        Falls back to hydra_metrics.json if Sheets unavailable.

        Returns:
            str: Formatted Markdown message for Telegram
        """
        try:
            all_days = self.trade_logger.get_all_daily_summaries()
            metrics = self.cumulative_metrics or {}

            if not all_days and not metrics:
                return "No trading history available yet."

            if all_days:
                total_days = len(all_days)
                first_date = all_days[0].get("Date", "N/A")
                last_date = all_days[-1].get("Date", "N/A")

                total_entries = sum(
                    (d.get("Entries Completed", 0) or 0) for d in all_days
                )
                total_credit = sum(
                    (d.get("Total Credit ($)", 0) or 0) for d in all_days
                )
                total_commission = sum(
                    (d.get("Commission ($)", 0) or 0) for d in all_days
                )
                total_call_stops = sum(
                    (d.get("Call Stops", 0) or 0) for d in all_days
                )
                total_put_stops = sum(
                    (d.get("Put Stops", 0) or 0) for d in all_days
                )
                total_stops = total_call_stops + total_put_stops
                total_double_stops = sum(
                    (d.get("Double Stops", 0) or 0) for d in all_days
                )

                daily_pnls = [(d.get("Daily P&L ($)", 0) or 0) for d in all_days]
                winning_days = sum(1 for p in daily_pnls if p > 0)
                losing_days = sum(1 for p in daily_pnls if p < 0)
                breakeven_days = total_days - winning_days - losing_days

                cum_pnl = (all_days[-1].get("Cumulative P&L ($)", 0) or 0)
                avg_daily = cum_pnl / total_days if total_days > 0 else 0

                best_day_pnl = max(daily_pnls) if daily_pnls else 0
                worst_day_pnl = min(daily_pnls) if daily_pnls else 0
                best_idx = daily_pnls.index(best_day_pnl)
                worst_idx = daily_pnls.index(worst_day_pnl)
                best_date = all_days[best_idx].get("Date", "N/A")
                worst_date = all_days[worst_idx].get("Date", "N/A")

                win_rate = (winning_days / total_days * 100) if total_days > 0 else 0
                annualized = (all_days[-1].get("Annualized Return (%)", 0) or 0)
                cum_roc = (all_days[-1].get("Cumulative ROC (%)", 0) or 0)
            else:
                # Fallback to metrics file (less detail)
                total_days = (metrics.get("winning_days", 0)
                              + metrics.get("losing_days", 0))
                first_date = "N/A"
                last_date = metrics.get("last_updated", "N/A")
                total_entries = metrics.get("total_entries", 0)
                total_credit = metrics.get("total_credit_collected", 0)
                total_commission = 0
                total_stops = metrics.get("total_stops", 0)
                total_double_stops = metrics.get("double_stops", 0)
                winning_days = metrics.get("winning_days", 0)
                losing_days = metrics.get("losing_days", 0)
                breakeven_days = 0
                cum_pnl = metrics.get("cumulative_pnl", 0)
                avg_daily = cum_pnl / total_days if total_days > 0 else 0
                best_day_pnl = 0
                worst_day_pnl = 0
                best_date = "N/A"
                worst_date = "N/A"
                win_rate = (winning_days / total_days * 100) if total_days > 0 else 0
                annualized = 0
                cum_roc = 0

            def _fmt(val, prefix=""):
                """Format a P&L value with sign (e.g. +$280 or -$740)."""
                if val >= 0:
                    return f"{prefix}+${val:,.0f}"
                else:
                    return f"{prefix}-${abs(val):,.0f}"

            lines = [
                "\U0001f4ca *HYDRA* | Lifetime Performance",
                f"{first_date} to {last_date}",
                "",
                "\u2501\u2501\u2501 Record \u2501\u2501\u2501",
                f"Trading days: {total_days}",
                f"W / L / B: {winning_days} / {losing_days} / {breakeven_days}",
                f"Win rate: {win_rate:.0f}%",
                "",
                "\u2501\u2501\u2501 P&L \u2501\u2501\u2501",
                f"*Cumulative: {_fmt(cum_pnl)}*",
                f"Avg daily: {_fmt(avg_daily)}",
                f"Best day: {_fmt(best_day_pnl)} ({best_date})",
                f"Worst day: {_fmt(worst_day_pnl)} ({worst_date})",
                "",
                "\u2501\u2501\u2501 Activity \u2501\u2501\u2501",
                f"Total entries: {total_entries}",
                f"Total stops: {total_stops} ({total_double_stops} double)",
                f"Credit collected: ${total_credit:,.0f}",
                f"Commission paid: ${total_commission:,.0f}",
            ]

            if cum_roc or annualized:
                lines.append("")
                lines.append("\u2501\u2501\u2501 Returns \u2501\u2501\u2501")
                if cum_roc:
                    lines.append(f"Cumulative ROC: {cum_roc:.1f}%")
                if annualized:
                    lines.append(f"Annualized: {annualized:.0f}%")

            return self._with_contracts_footer(lines)

        except Exception as e:
            logger.error("Failed to build /account message: %s", e)
            return "Failed to retrieve account data. Try again shortly."

    # =========================================================================
    # TELEGRAM NEW COMMANDS (v1.7.0)
    # =========================================================================

    def build_telegram_status(self, variant_id: Optional[str] = None) -> str:
        """
        Build a formatted Telegram message showing current HYDRA bot status.

        All data is in-memory — zero I/O, zero API calls. ``variant_id`` (item
        6) routes ``/status <name>`` to the named variant's unified view (read
        from its state file); None / "a" renders this (A) bot.

        Returns:
            str: Formatted Markdown message for Telegram
        """
        if variant_id and variant_id.strip().lower() != strategy_taxonomy.DEFAULT_ID:
            return self._build_telegram_variant_view(variant_id)
        # State & mode
        state_str = self.state.value if self.state else "UNKNOWN"
        mode_str = "DRY-RUN" if self.dry_run else "LIVE"

        # Uptime
        uptime = datetime.now() - self._bot_start_time
        hours, remainder = divmod(int(uptime.total_seconds()), 3600)
        minutes = remainder // 60
        uptime_str = f"{hours}h {minutes}m"

        # Market data
        spx = self.current_price
        vix = self.current_vix

        # Trend
        if self._current_trend:
            trend_str = self._current_trend.value.upper()
        else:
            trend_str = "PENDING"
        if self._last_ema_short > 0 and self._last_ema_long > 0:
            trend_detail = f"{trend_str} (EMA {self._last_ema_short:.0f}/{self._last_ema_long:.0f})"
        else:
            trend_detail = trend_str

        # Entries — use effective count (E#1 @ 10:15 always dropped by VIX regime)
        total_scheduled = self._effective_total_entry_count()
        completed = self.daily_state.entries_completed
        skipped = self.daily_state.entries_skipped
        active_count = len(self.daily_state.active_entries)
        call_stops = self.daily_state.call_stops_triggered
        put_stops = self.daily_state.put_stops_triggered

        # P&L
        realized = self.daily_state.total_realized_pnl
        commission = self.daily_state.total_commission
        r_sign = "+" if realized >= 0 else ""

        # Next entry
        if self._next_entry_index < len(self.entry_times):
            next_time = self.entry_times[self._next_entry_index]
            time_fmt = '%I:%M:%S %p' if self.vix_gate_enabled else '%I:%M %p'
            next_str = f"#{self._next_entry_index + 1} @ {next_time.strftime(time_fmt)}"
        else:
            next_str = "All entries placed"

        # Filters
        if self.max_vix_entry >= 999:
            vix_detail = f"No limit (VIX {vix:.1f})"
        else:
            vix_open = "Open" if vix < self.max_vix_entry else "BLOCKED"
            vix_detail = f"{vix_open} ({vix:.1f} {'<' if vix < self.max_vix_entry else '>='} {self.max_vix_entry:.0f})"

        try:
            from shared.event_calendar import is_fomc_meeting_day, is_fomc_announcement_day
            if is_fomc_announcement_day():
                fomc = "ANNOUNCEMENT DAY (entries skipped)"
            elif is_fomc_meeting_day():
                fomc = "Day 1 (no announcement, normal trading)"
            elif is_fomc_t_plus_one():
                if self.fomc_t1_skip_enabled:
                    fomc = "T+1 (BLACKOUT — entries skipped)"
                elif self.fomc_t1_callonly_enabled:
                    fomc = "T+1 (call-only MKT-038)"
                else:
                    fomc = "T+1 (trading normally)"
            else:
                fomc = "No"
        except Exception:
            fomc = "No"

        # Early close status
        if self._early_close_triggered:
            ec_time = self._early_close_time.strftime('%I:%M %p') if self._early_close_time else "N/A"
            ec_str = f"TRIGGERED @ {ec_time}"
        elif self.early_close_enabled:
            ec_str = f"Armed ({self.early_close_roc_threshold * 100:.1f}% ROC)"
        else:
            ec_str = "Disabled"

        lines = [
            f"\U0001f916 *HYDRA* | Status",
            "",
            f"State: {state_str} ({mode_str})",
            f"Uptime: {uptime_str}",
            "",
            "\u2501\u2501\u2501 Market \u2501\u2501\u2501",
            f"SPX {spx:,.2f}  |  VIX {vix:.2f}",
            f"Trend: {trend_detail}",
            "",
            "\u2501\u2501\u2501 Today \u2501\u2501\u2501",
            f"Entries: {completed}/{total_scheduled} completed  |  {skipped} skipped",
            f"Active: {active_count}  |  Stops: {call_stops}C / {put_stops}P",
            f"Next: {next_str}",
        ]

        # MKT-034: Show VIX time shift status
        if self.vix_gate_enabled:
            if self._vix_gate_resolved:
                if self._vix_gate_start_slot > 0:
                    schedule_str = ", ".join(t.strftime('%H:%M:%S') for t in self.entry_times)
                    lines.append(f"VIX shift: slot {self._vix_gate_start_slot} [{schedule_str}]")
                else:
                    lines.append("VIX shift: default schedule (VIX < 20)")
            else:
                lines.append("VIX shift: pending (checking at next slot)")

        # MKT-031: Show scouting status when active
        if self._scouting_active and self.smart_entry_enabled:
            lines.append(
                f"Scout: #{self._scouting_entry_index + 1} "
                f"score {self._last_scout_score}/{self.scout_score_threshold}"
            )

        # MKT-033: Calculate salvage stats for display
        salvage_count = 0
        salvage_total = 0.0
        for entry in self.daily_state.entries:
            for s in ("call", "put"):
                if getattr(entry, f'{s}_long_sold', False):
                    salvage_count += 1
                    salvage_total += getattr(entry, f'{s}_long_sold_revenue', 0.0)

        lines += [
            "",
            "\u2501\u2501\u2501 P&L \u2501\u2501\u2501",
            f"Realized: {r_sign}${realized:.0f}  |  Commission: -${commission:.0f}",
        ]
        if salvage_count > 0:
            lines.append(f"Salvages: {salvage_count} longs for +${salvage_total:.0f}")
        lines += [
            "",
            "\u2501\u2501\u2501 Filters \u2501\u2501\u2501",
            f"VIX gate: {vix_detail}",
            f"FOMC: {fomc}",
            f"Early close: {ec_str}",
        ]

        return self._with_contracts_footer(lines)

    def build_telegram_hermes(self) -> str:
        """
        Build a Telegram message with the most recent HERMES daily report.

        Tries today, yesterday, then 2 days back. Returns raw Markdown content
        — the Telegram handler sanitizes before sending.

        Returns:
            str: Raw report content with header, or "not available" message
        """
        now_et = get_us_market_time()

        for days_back in range(3):
            check_date = now_et.date() - timedelta(days=days_back)
            date_str = check_date.strftime("%Y-%m-%d")
            report_path = os.path.join("intel", "hermes", f"{date_str}.md")

            try:
                with open(report_path, "r") as f:
                    content = f.read()
                if content.strip():
                    return f"\U0001f4dd *HYDRA* | HERMES \u2014 {date_str}\n\n{content}"
            except (FileNotFoundError, IOError):
                continue

        return "No recent HERMES report available."

    def build_telegram_apollo(self) -> str:
        """
        Build a Telegram message with the most recent APOLLO morning briefing.

        Tries today, yesterday, then 2 days back. Returns raw Markdown content
        — the Telegram handler sanitizes before sending.

        Returns:
            str: Raw briefing content with header, or "not available" message
        """
        now_et = get_us_market_time()

        for days_back in range(3):
            check_date = now_et.date() - timedelta(days=days_back)
            date_str = check_date.strftime("%Y-%m-%d")
            report_path = os.path.join("intel", "apollo", f"{date_str}.md")

            try:
                with open(report_path, "r") as f:
                    content = f.read()
                if content.strip():
                    return f"\U0001f52d *HYDRA* | APOLLO \u2014 {date_str}\n\n{content}"
            except (FileNotFoundError, IOError):
                continue

        return "No recent APOLLO briefing available."

    def build_telegram_clio(self) -> str:
        """Build a Telegram message with the most recent CLIO weekly analysis.

        Searches intel/clio/ for the latest week_*.md report file.
        Returns raw Markdown content — the Telegram handler sanitizes before sending.
        """
        clio_dir = os.path.join("intel", "clio")
        try:
            files = sorted(
                [f for f in os.listdir(clio_dir) if f.startswith("week_") and f.endswith(".md")],
                reverse=True,
            )
        except (FileNotFoundError, IOError):
            return "No CLIO reports available."

        for filename in files[:3]:
            report_path = os.path.join(clio_dir, filename)
            try:
                with open(report_path, "r") as f:
                    content = f.read()
                if content.strip():
                    week_label = filename.replace("week_", "").replace(".md", "").replace("_", "-")
                    return f"\U0001f4dc *HYDRA* | CLIO \u2014 {week_label}\n\n{content}"
            except (FileNotFoundError, IOError):
                continue

        return "No CLIO weekly analysis available."

    def build_telegram_week(self) -> str:
        """
        Build a formatted Telegram message showing current week's trading summary.

        Reads from Google Sheets Daily Summary tab (timeout-protected).
        Falls back to previous week if current week has no data.

        Returns:
            str: Formatted Markdown message for Telegram
        """
        try:
            all_days = self.trade_logger.get_all_daily_summaries()
            if not all_days:
                return "No trading data available yet."

            now_et = get_us_market_time()
            today = now_et.date()

            # Find Monday of current week
            monday = today - timedelta(days=today.weekday())

            # Try current week, then previous week
            for week_offset in [0, -7]:
                week_monday = monday + timedelta(days=week_offset)
                week_friday = week_monday + timedelta(days=4)

                # Filter days to this week
                week_days = {}
                for d in all_days:
                    date_str = d.get("Date", "")
                    try:
                        d_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                        if week_monday <= d_date <= week_friday:
                            week_days[d_date] = d
                    except (ValueError, TypeError):
                        continue

                if week_days:
                    break
            else:
                return "No trading data available yet."

            # Build header
            week_label = week_monday.strftime("%b %-d")
            lines = [f"\U0001f4c5 *HYDRA* | Week of {week_label}", ""]

            # Per-day lines
            day_names = ["Mon", "Tue", "Wed", "Thu", "Fri"]
            total_pnl = 0
            total_entries = 0
            total_stops = 0
            winning = 0
            losing = 0

            for i, day_name in enumerate(day_names):
                day_date = week_monday + timedelta(days=i)
                day_data = week_days.get(day_date)

                if day_data:
                    pnl = day_data.get("Daily P&L ($)", 0) or 0
                    entries = (day_data.get("Entries Completed", 0) or 0)
                    call_s = (day_data.get("Call Stops", 0) or 0)
                    put_s = (day_data.get("Put Stops", 0) or 0)
                    stops = call_s + put_s

                    total_pnl += pnl
                    total_entries += entries
                    total_stops += stops
                    if pnl > 0:
                        winning += 1
                    elif pnl < 0:
                        losing += 1

                    if pnl > 0:
                        icon = "\U0001f7e2"
                        pnl_str = f"+${pnl:,.0f}"
                    elif pnl < 0:
                        icon = "\U0001f534"
                        pnl_str = f"-${abs(pnl):,.0f}"
                    else:
                        icon = "\u26aa"
                        pnl_str = "$0"

                    lines.append(f"{day_name}: {icon} {pnl_str} ({entries} entries, {stops} stops)")
                elif day_date <= today:
                    lines.append(f"{day_name}: \u2014 (no data)")
                else:
                    lines.append(f"{day_name}: \u2014")

            # Week totals
            pnl_sign = "+" if total_pnl >= 0 else ""
            lines.append("")
            lines.append("\u2501\u2501\u2501 Week Total \u2501\u2501\u2501")
            lines.append(f"*Net P&L: {pnl_sign}${total_pnl:,.0f}*")
            lines.append(f"Entries: {total_entries}  |  Stops: {total_stops}")
            total_days = winning + losing
            win_rate = (winning / total_days * 100) if total_days > 0 else 0
            lines.append(f"Win rate: {win_rate:.0f}% ({winning}W / {losing}L)")

            return self._with_contracts_footer(lines)

        except Exception as e:
            logger.error("Failed to build /week message: %s", e)
            return "Failed to retrieve week data. Try again shortly."

    def build_telegram_entry(self, entry_num: int) -> str:
        """
        Build a formatted Telegram message showing details for a specific entry.

        Args:
            entry_num: 1-based entry number

        Returns:
            str: Formatted Markdown message for Telegram
        """
        entries = self.daily_state.entries
        if not entries:
            return "No entries placed today."

        if entry_num < 1 or entry_num > len(entries):
            return f"Entry #{entry_num} not found. Today has {len(entries)} entries so far."

        entry = entries[entry_num - 1]

        # Entry metadata
        if entry.entry_time:
            time_str = entry.entry_time.strftime('%I:%M %p ET')
        else:
            time_str = "pending"

        # Trend and type
        trend = entry.trend_signal.value.upper() if hasattr(entry, 'trend_signal') and entry.trend_signal else "N/A"
        if getattr(entry, 'structure', None) == "long_strangle":
            entry_type = "Long Strangle"   # bought premium; not an IC in any sense
        elif getattr(entry, 'structure', None) == "strangle":
            entry_type = "Strangle"  # item 6: don't mislabel a naked strangle as an IC
        elif getattr(entry, 'call_only', False):
            entry_type = "Call Only"
        elif getattr(entry, 'put_only', False):
            entry_type = "Put Only"
        else:
            entry_type = "Full IC"

        lines = [
            f"\U0001f50d *HYDRA* | Entry #{entry_num}",
            "",
            f"Placed: {time_str}",
            f"Trend: {trend}  |  Type: {entry_type}",
        ]

        # Strikes
        call_width = abs(entry.long_call_strike - entry.short_call_strike)
        put_width = abs(entry.short_put_strike - entry.long_put_strike)

        lines.append("")
        lines.append("\u2501\u2501\u2501 Strikes \u2501\u2501\u2501")

        call_skipped = getattr(entry, 'call_side_skipped', False)
        put_skipped = getattr(entry, 'put_side_skipped', False)

        if not call_skipped:
            lines.append(f"Call: Short {entry.short_call_strike:.0f} / Long {entry.long_call_strike:.0f} ({call_width:.0f}pt)")
        else:
            lines.append("Call: SKIPPED")

        if not put_skipped:
            lines.append(f"Put: Short {entry.short_put_strike:.0f} / Long {entry.long_put_strike:.0f} ({put_width:.0f}pt)")
        else:
            lines.append("Put: SKIPPED")

        # Credits
        lines.append("")
        lines.append("\u2501\u2501\u2501 Credits \u2501\u2501\u2501")
        if not call_skipped:
            lines.append(f"Call: ${entry.call_spread_credit:.0f}")
        if not put_skipped:
            lines.append(f"Put: ${entry.put_spread_credit:.0f}")
        lines.append(f"Total: ${entry.total_credit:.0f}")

        # Fill prices
        lines.append("")
        lines.append("\u2501\u2501\u2501 Fill Prices \u2501\u2501\u2501")
        if not call_skipped:
            sc = f"${entry.short_call_fill_price:.2f}" if entry.short_call_fill_price > 0 else "pending"
            lc = f"${entry.long_call_fill_price:.2f}" if entry.long_call_fill_price > 0 else "pending"
            lines.append(f"SC: {sc}  LC: {lc}")
        if not put_skipped:
            sp = f"${entry.short_put_fill_price:.2f}" if entry.short_put_fill_price > 0 else "pending"
            lp = f"${entry.long_put_fill_price:.2f}" if entry.long_put_fill_price > 0 else "pending"
            lines.append(f"SP: {sp}  LP: {lp}")

        # Status per side
        lines.append("")
        lines.append("\u2501\u2501\u2501 Status \u2501\u2501\u2501")

        for side, label in [("call", "Call"), ("put", "Put")]:
            skipped = getattr(entry, f'{side}_side_skipped', False)
            stopped = getattr(entry, f'{side}_side_stopped', False)
            expired = getattr(entry, f'{side}_side_expired', False)
            base_stop = getattr(entry, f'{side}_side_stop', 0)
            eff_stop = self._get_effective_stop_level(entry, side)
            spread_value = getattr(entry, f'{side}_spread_value', 0)

            if skipped:
                lines.append(f"{label}: SKIPPED")
            elif stopped:
                # MKT-033: Show salvage info if long was sold
                long_sold = getattr(entry, f'{side}_long_sold', False)
                if long_sold:
                    salvage_rev = getattr(entry, f'{side}_long_sold_revenue', 0)
                    lines.append(f"{label}: STOPPED + LONG SALVAGED +${salvage_rev:.0f}")
                else:
                    lines.append(f"{label}: STOPPED (stop @ ${base_stop:.0f})")
            elif expired:
                lines.append(f"{label}: EXPIRED")
            elif eff_stop > 0:
                cushion = (eff_stop - spread_value) / eff_stop * 100 if eff_stop > 0 else 0
                decay_tag = f" [decay→${eff_stop:.0f}]" if eff_stop > base_stop + 1 else ""
                lines.append(f"{label}: {cushion:.0f}% cushion (stop @ ${base_stop:.0f}{decay_tag})")
            else:
                lines.append(f"{label}: \u2014")

        # P&L
        pnl = entry.unrealized_pnl if hasattr(entry, 'unrealized_pnl') else 0
        pnl_sign = "+" if pnl >= 0 else ""
        lines.append("")
        lines.append(f"P&L: {pnl_sign}${pnl:.0f}")

        return self._with_contracts_footer(lines)

    def build_telegram_stops(self, variant_id: Optional[str] = None) -> str:
        """
        Build a formatted Telegram message showing stop loss analysis.

        Today's data from in-memory daily_state. Historical from Google Sheets.
        ``variant_id`` (item 6) routes ``/stops <name>`` to the named variant's
        unified view; None / "a" renders this (A) bot.

        Returns:
            str: Formatted Markdown message for Telegram
        """
        if variant_id and variant_id.strip().lower() != strategy_taxonomy.DEFAULT_ID:
            return self._build_telegram_variant_view(variant_id)
        lines = ["\U0001f6d1 *HYDRA* | Stop Analysis"]

        # Today's stops
        call_stops = self.daily_state.call_stops_triggered
        put_stops = self.daily_state.put_stops_triggered
        double_stops = self.daily_state.double_stops

        lines.append("")
        lines.append("\u2501\u2501\u2501 Today \u2501\u2501\u2501")
        lines.append(f"Stops: {call_stops}C / {put_stops}P / {double_stops}D")
        avoided = self.daily_state.stops_avoided_mkt036
        if avoided > 0:
            lines.append(f"MKT-036 recoveries: {avoided} (stops avoided by timer)")

        # Detail per stopped entry
        has_stops_today = False
        for entry in self.daily_state.entries:
            call_stopped = entry.call_side_stopped
            put_stopped = entry.put_side_stopped

            if call_stopped or put_stopped:
                has_stops_today = True
                sides = []
                if call_stopped:
                    sides.append("Call")
                if put_stopped:
                    sides.append("Put")
                sides_str = " + ".join(sides)
                lines.append("")
                lines.append(f"#{entry.entry_number} {sides_str} STOPPED")
                if call_stopped:
                    salvage_str = ""
                    if getattr(entry, 'call_long_sold', False):
                        salvage_str = f"  SALVAGED +${getattr(entry, 'call_long_sold_revenue', 0):.0f}"
                    lines.append(f"  Call credit: ${entry.call_spread_credit:.0f}  |  Stop: ${entry.call_side_stop:.0f}{salvage_str}")
                if put_stopped:
                    salvage_str = ""
                    if getattr(entry, 'put_long_sold', False):
                        salvage_str = f"  SALVAGED +${getattr(entry, 'put_long_sold_revenue', 0):.0f}"
                    lines.append(f"  Put credit: ${entry.put_spread_credit:.0f}  |  Stop: ${entry.put_side_stop:.0f}{salvage_str}")

        if not has_stops_today and (call_stops + put_stops) == 0:
            lines.append("No stops triggered today.")

        # MKT-033: Salvage summary
        salvage_count = 0
        salvage_total = 0.0
        for entry in self.daily_state.entries:
            for s in ("call", "put"):
                if getattr(entry, f'{s}_long_sold', False):
                    salvage_count += 1
                    salvage_total += getattr(entry, f'{s}_long_sold_revenue', 0.0)
        if salvage_count > 0:
            lines.append("")
            lines.append(f"Salvages: {salvage_count} longs sold for +${salvage_total:.0f}")

        # Historical from Sheets
        try:
            all_days = self.trade_logger.get_all_daily_summaries()
            if all_days:
                total_days = len(all_days)
                hist_call = sum((d.get("Call Stops", 0) or 0) for d in all_days)
                hist_put = sum((d.get("Put Stops", 0) or 0) for d in all_days)
                hist_double = sum((d.get("Double Stops", 0) or 0) for d in all_days)
                hist_total = hist_call + hist_put

                lines.append("")
                lines.append(f"\u2501\u2501\u2501 Lifetime ({total_days} days) \u2501\u2501\u2501")
                lines.append(f"Total: {hist_call}C / {hist_put}P / {hist_double}D")

                if hist_total > 0:
                    avg_per_day = hist_total / total_days
                    call_pct = hist_call / hist_total * 100
                    put_pct = hist_put / hist_total * 100
                    lines.append(f"Avg stops/day: {avg_per_day:.1f}")
                    lines.append(f"Call: {hist_call} ({call_pct:.0f}%)  |  Put: {hist_put} ({put_pct:.0f}%)")
        except Exception as e:
            logger.error("Failed to get historical stop data: %s", e)
            lines.append("")
            lines.append("Historical data temporarily unavailable.")

        return self._with_contracts_footer(lines)

    def build_telegram_config(self) -> str:
        """
        Build a formatted Telegram message showing current HYDRA configuration.

        All data from in-memory attributes — zero I/O.

        Returns:
            str: Formatted Markdown message for Telegram
        """
        # Entry schedule
        time_fmt = '%I:%M:%S' if self.vix_gate_enabled else '%I:%M'
        schedule = ", ".join(t.strftime(time_fmt) for t in self.entry_times)
        contracts = self.strategy_config.get("contracts_per_entry", 1)
        mode = "DRY-RUN" if self.dry_run else "LIVE"

        # Credits (convert cents to dollars)
        min_credit_call = self.min_viable_credit_per_side / 100
        min_credit_put = self.min_viable_credit_put_side / 100

        # Stop buffer — read the LIVE attributes (in cents), which reflect
        # both the $0.75 default and any in-force VIX-regime override. The
        # static strategy_config showed a stale pre-regime value and a wrong
        # $0.10 default (audit M8).
        stop_buffer_dollars = self.call_stop_buffer / 100
        put_buffer_dollars = self.put_stop_buffer / 100
        if put_buffer_dollars != stop_buffer_dollars:
            stop_buffer_str = f"call +${stop_buffer_dollars:.2f} / put +${put_buffer_dollars:.2f}"
        else:
            stop_buffer_str = f"+${stop_buffer_dollars:.2f}"

        # Early close
        if self.early_close_enabled:
            ec_str = f"{self.early_close_roc_threshold * 100:.1f}% ROC"
        else:
            ec_str = "Disabled"

        # Hold check
        hold_str = "Enabled" if self.hold_check_enabled else "Disabled"

        lines = [
            f"\u2699\ufe0f *HYDRA* | Config (v{HYDRA_VERSION})",
        ]
        # v8: surface contract count prominently when > 1 so users don't miss the scaling.
        # All credit/stop/buffer figures below are per-contract; live P&L is total.
        if contracts > 1:
            lines.append(
                f"\u26a0\ufe0f *CONTRACTS/ENTRY = {contracts}* \u2014 all credit/P&L/stop figures scale \u00d7{contracts}"
            )
        lines.extend([
            "",
            "\u2501\u2501\u2501 Entries \u2501\u2501\u2501",
            f"Schedule: {schedule}",
            f"Contracts: {contracts}  |  Mode: {mode}",
            "",
            "\u2501\u2501\u2501 Strikes \u2501\u2501\u2501",
            f"Starting OTM: Call {self.call_starting_otm_multiplier}x  |  Put {self.put_starting_otm_multiplier}x",
            f"Spread floors: Call {self.call_min_spread_width}pt  |  Put {self.put_min_spread_width}pt",
            f"Spread cap: {self.max_spread_width}pt (VIX x {self.spread_vix_multiplier})",
            "",
            "\u2501\u2501\u2501 Credits \u2501\u2501\u2501",
            f"Min credit: Call ${min_credit_call:.2f}  |  Put ${min_credit_put:.2f}",
            "",
            "\u2501\u2501\u2501 Risk \u2501\u2501\u2501",
            f"Max VIX: {'No limit' if self.max_vix_entry >= 999 else f'{self.max_vix_entry:.0f}'}",
            f"Stop: credit {stop_buffer_str}",
            "",
            "\u2501\u2501\u2501 Exits \u2501\u2501\u2501",
            f"Early close: {ec_str}",
            f"Hold check: {hold_str}",
            "",
            "\u2501\u2501\u2501 Smart Entry (MKT-031) \u2501\u2501\u2501",
            f"Enabled: {'Yes' if self.smart_entry_enabled else 'No'}",
        ])

        if self.smart_entry_enabled:
            lines.append(f"Window: {self.scout_window_minutes}min | Threshold: {self.scout_score_threshold}")

        # Base-entry down-day call-only (MKT-035 family, applies to E1-E3)
        if self.base_entry_downday_callonly_pct is not None:
            base_dn_str = f"{self.base_entry_downday_callonly_pct * 100:.2f}% drop from open"
        else:
            base_dn_str = "Disabled"
        lines.extend([
            "",
            "\u2501\u2501\u2501 Base Down-Day Call-Only \u2501\u2501\u2501",
            f"Threshold: {base_dn_str}",
            f"Theo put: ${self.downday_theoretical_put_credit / 100:.2f}",
        ])

        # Conditional E6/E7 (Upday-035 + Downday-035)
        upday_e6 = self.strategy_config.get("conditional_upday_e6_enabled", False)
        downday_e6 = self.strategy_config.get("conditional_downday_e6_enabled", False)
        if self._conditional_entry_times and (upday_e6 or downday_e6 or self._conditional_upday_entry_times or self._conditional_downday_times_set):
            up_thr = self.upday_threshold_pct * 100
            dn_thr = self.conditional_downday_threshold_pct * 100
            up_slots = ", ".join(t.strftime('%H:%M') for t in self._conditional_upday_entry_times) or "—"
            dn_slots = ", ".join(t.strftime('%H:%M') for t in sorted(self._conditional_downday_times_set)) or "—"
            lines.extend([
                "",
                "\u2501\u2501\u2501 Conditional E6 (Up/Down-035) \u2501\u2501\u2501",
                f"Upday-035: {'ENABLED' if self.upday_putonly_enabled else 'DISABLED'} "
                f"(put-only at +{up_thr:.2f}%, slots: {up_slots})",
                f"Downday-035: {'ENABLED' if self.downday_callonly_conditional_enabled else 'DISABLED'} "
                f"(call-only at -{dn_thr:.2f}%, slots: {dn_slots})",
            ])

        # FOMC handling (2026-04-19): T+1 blackout + Day 2 + MKT-038 fallback
        day2_skip = self.strategy_config.get("fomc_announcement_skip", False)
        lines.extend([
            "",
            "\u2501\u2501\u2501 FOMC handling \u2501\u2501\u2501",
            f"Day 2 (announcement): {'SKIP' if day2_skip else 'TRADE'}",
            f"T+1 (day after): "
            f"{'BLACKOUT — skip all entries' if self.fomc_t1_skip_enabled else ('MKT-038 call-only' if self.fomc_t1_callonly_enabled else 'TRADE NORMALLY')}",
        ])

        # MKT-036: Stop confirmation timer
        lines.extend([
            "",
            "\u2501\u2501\u2501 Stop Confirmation (MKT-036) \u2501\u2501\u2501",
            f"Enabled: {'Yes' if self.stop_confirmation_enabled else 'No'}",
            f"Window: {self.stop_confirmation_seconds}s",
        ])

        if self.vix_gate_enabled:
            lines.extend([
                "",
                "\u2501\u2501\u2501 VIX Time Shift (MKT-034) \u2501\u2501\u2501",
                f"Thresholds: {self.vix_medium_threshold:.0f} / {self.vix_high_threshold:.0f}",
                f"Floor: slot 2 (12:14:30)",
            ])

        return self._with_contracts_footer(lines)

    def get_dashboard_metrics(self) -> Dict[str, Any]:
        """
        Get dashboard metrics with HYDRA specific fields.

        Adds to base MEIC metrics:
        - Current trend signal (BULLISH/BEARISH/NEUTRAL)
        - EMA values
        - One-sided entry counts
        - Trend override statistics

        Returns:
            Dict with all dashboard metrics including trend data
        """
        # Fix #62: Ensure trend detection runs to populate EMA values
        # On startup, _last_ema_short/long are initialized to 0.0, not None
        if self._last_ema_short <= 0 or self._last_ema_long <= 0:
            try:
                self._get_trend_signal()
            except Exception as e:
                logger.warning(f"Could not detect trend for dashboard: {e}")

        # Get base MEIC metrics
        metrics = super().get_dashboard_metrics()

        # Add trend data
        metrics['current_trend'] = self._current_trend.value if self._current_trend else "NEUTRAL"
        metrics['ema_20'] = self._last_ema_short
        metrics['ema_40'] = self._last_ema_long
        metrics['ema_diff_pct'] = self._last_ema_diff_pct

        # Fix #65: Count signals using actual trend_signal, not entry type
        # Entry type (call_only/put_only) can differ from trend signal when MKT-011
        # credit gate converts a NEUTRAL entry to one-sided
        full_ics = 0
        one_sided = 0
        bullish_count = 0
        bearish_count = 0
        neutral_count = 0

        for entry in self.daily_state.entries:
            # Count entry type (full IC vs one-sided)
            if isinstance(entry, HydraIronCondorEntry) and entry.is_one_sided:
                one_sided += 1
            else:
                full_ics += 1

            # Count trend signals from actual trend_signal field
            if isinstance(entry, HydraIronCondorEntry) and entry.trend_signal:
                if entry.trend_signal == TrendSignal.BULLISH:
                    bullish_count += 1
                elif entry.trend_signal == TrendSignal.BEARISH:
                    bearish_count += 1
                else:
                    neutral_count += 1
            else:
                neutral_count += 1

        metrics['full_ics'] = full_ics
        metrics['one_sided_entries'] = one_sided
        metrics['bullish_signals'] = bullish_count
        metrics['bearish_signals'] = bearish_count
        metrics['neutral_signals'] = neutral_count

        # Track MKT-010/MKT-011 overrides (trend overrides and credit gate skips)
        # Fix #55/#56/#57: Now tracked directly on daily_state
        metrics['trend_overrides'] = self.daily_state.trend_overrides
        metrics['credit_gate_skips'] = self.daily_state.credit_gate_skips
        metrics['stops_avoided_mkt036'] = self.daily_state.stops_avoided_mkt036

        return metrics

    def get_daily_summary(self) -> Dict:
        """
        Get daily summary with HYDRA specific fields.

        Adds to base MEIC summary:
        - Full IC vs one-sided entry counts
        - Trend signal distribution

        Returns:
            Dict with daily summary data including trend statistics
        """
        # Get base MEIC summary
        summary = super().get_daily_summary()

        # Fix #65: Count signals using actual trend_signal, not entry type
        full_ics = 0
        one_sided = 0
        bullish_count = 0
        bearish_count = 0
        neutral_count = 0

        for entry in self.daily_state.entries:
            # Count entry type (full IC vs one-sided)
            if isinstance(entry, HydraIronCondorEntry) and entry.is_one_sided:
                one_sided += 1
            else:
                full_ics += 1

            # Count trend signals from actual trend_signal field
            if isinstance(entry, HydraIronCondorEntry) and entry.trend_signal:
                if entry.trend_signal == TrendSignal.BULLISH:
                    bullish_count += 1
                elif entry.trend_signal == TrendSignal.BEARISH:
                    bearish_count += 1
                else:
                    neutral_count += 1
            else:
                neutral_count += 1

        summary['full_ics'] = full_ics
        summary['one_sided_entries'] = one_sided
        summary['bullish_signals'] = bullish_count
        summary['bearish_signals'] = bearish_count
        summary['neutral_signals'] = neutral_count

        # MKT-033: Long leg salvage revenue
        long_salvage_revenue = 0.0
        for entry in self.daily_state.entries:
            if isinstance(entry, HydraIronCondorEntry):
                long_salvage_revenue += getattr(entry, 'call_long_sold_revenue', 0.0)
                long_salvage_revenue += getattr(entry, 'put_long_sold_revenue', 0.0)
        summary['long_salvage_revenue'] = long_salvage_revenue

        # MKT-036: Stop confirmation stats
        summary['stops_avoided_mkt036'] = self.daily_state.stops_avoided_mkt036

        return summary

    # =========================================================================
    # OVERRIDE: API pacing — multiply normal-mode check interval by the
    # variant's `api_pacing_multiplier` so parallel variants don't blow past
    # the broker's IBKR rate gate (CALYPSO_IBKR_MAX_RPS=5, under IBKR's
    # 10 req/s/session limit). Vigilant mode is left at the
    # parent's value (2s) because stop detection latency is safety-critical.
    # Multiplier 1.0 (default) is a no-op — parent behavior unchanged.
    # =========================================================================

    def get_recommended_check_interval(self) -> int:
        base = super().get_recommended_check_interval()
        mode = self.get_monitoring_mode()
        if mode == "vigilant":
            return base
        scaled = max(base, int(round(base * self.api_pacing_multiplier)))
        return scaled

    # =========================================================================
    # OVERRIDE: Logging for trend-following entries
    # =========================================================================

    def log_account_summary(self, force: bool = False):
        """
        Log HYDRA account summary to Google Sheets dashboard.

        ``force`` (I-M1): settlement passes True to bypass the intraday write
        throttle so the final settled-state snapshot is never silently dropped.

        Overrides parent to include EMA values in the Account Summary tab.
        Fix #62: EMA 20/40 values were showing as N/A because parent's
        log_account_summary() didn't pass them to the logger.
        """
        try:
            metrics = self.get_dashboard_metrics()
            self.trade_logger.log_account_summary({
                # Market data
                "spx_price": metrics["spx_price"],
                "vix": metrics["vix"],
                # Entry status
                "entries_completed": metrics["entries_completed"],
                "active_ics": metrics["active_entries"],
                "entries_skipped": metrics["entries_skipped"],
                # P&L
                "total_credit": metrics["total_credit"],
                "unrealized_pnl": metrics["unrealized_pnl"],
                "realized_pnl": metrics["realized_pnl"],
                # Stops
                "call_stops": metrics["call_stops"],
                "put_stops": metrics["put_stops"],
                # HYDRA specific: Trend data (Fix #62)
                "current_trend": metrics.get("current_trend", "NEUTRAL"),
                "ema_20": metrics.get("ema_20"),
                "ema_40": metrics.get("ema_40"),
                # Risk
                "daily_loss_percent": metrics["pnl_percent"],
                "circuit_breaker": metrics["circuit_breaker_open"],
                # State
                "state": metrics["state"],
                # MKT-018: Early close status
                "early_close": "TRIGGERED" if self._early_close_triggered else (
                    "Tracking" if (self._next_entry_index >= len(self.entry_times) and len(self.daily_state.active_entries) > 0) else "Waiting"
                ),
                # MKT-033: Long salvage
                "long_salvage_count": sum(
                    (1 if getattr(e, 'call_long_sold', False) else 0) +
                    (1 if getattr(e, 'put_long_sold', False) else 0)
                    for e in self.daily_state.entries
                ),
                "long_salvage_revenue": sum(
                    getattr(e, 'call_long_sold_revenue', 0.0) +
                    getattr(e, 'put_long_sold_revenue', 0.0)
                    for e in self.daily_state.entries
                ),
            }, force=force)
        except Exception as e:
            logger.error(f"Failed to log HYDRA account summary: {e}")

    def log_performance_metrics(self, period: str = "Intraday"):
        """
        Log HYDRA performance metrics to Google Sheets.

        Overrides parent to include HYDRA-specific fields:
        - full_ics / one_sided_entries counts
        - trend_overrides / credit_gate_skips counts

        Fix #69: Parent's log_performance_metrics() builds a NEW dict that
        doesn't include HYDRA-specific keys from get_dashboard_metrics().
        The logger reads metrics.get("full_ics", 0) which defaults to 0.

        AUD5 C-3: ``period`` defaults to "Intraday" (the heartbeat caller),
        which the logger throttles to protect the shared Sheets write quota.
        The post-settlement caller (main.py) passes an EXEMPT label
        ("End of Day") so the authoritative settled-P&L write is never
        throttled/dropped — the throttle exempts periods containing
        End/All/Weekly/Monthly/Final (see logger_service.log_performance_metrics).
        """
        try:
            metrics = self.get_dashboard_metrics()
            cumulative = self.cumulative_metrics or {}

            # Calculate win/breakeven/loss rates
            completed = metrics["entries_completed"]
            if completed > 0:
                win_rate = (metrics["entries_with_no_stops"] / completed) * 100
                breakeven_rate = (metrics["entries_with_one_stop"] / completed) * 100
                loss_rate = (metrics["entries_with_both_stops"] / completed) * 100
            else:
                win_rate = breakeven_rate = loss_rate = 0

            # Risk & return metrics
            capital_deployed = self._calculate_capital_deployed()
            net_pnl = metrics["total_pnl"] - self.daily_state.total_commission

            self.trade_logger.log_performance_metrics(
                period=period,
                metrics={
                    # P&L
                    "total_pnl": metrics["total_pnl"],
                    "realized_pnl": metrics["realized_pnl"],
                    "unrealized_pnl": metrics["unrealized_pnl"],
                    "pnl_percent": metrics["pnl_percent"],
                    # Credit tracking
                    "total_credit": metrics["total_credit"],
                    "avg_credit_per_ic": metrics["total_credit"] / completed if completed > 0 else 0,
                    # Entry stats
                    "total_entries": metrics["entries_scheduled"],
                    "entries_completed": metrics["entries_completed"],
                    "entries_skipped": metrics["entries_skipped"],
                    # HYDRA specific: entry type counts
                    "full_ics": metrics.get("full_ics", 0),
                    "one_sided_entries": metrics.get("one_sided_entries", 0),
                    # Stop stats
                    "call_stops": metrics["call_stops"],
                    "put_stops": metrics["put_stops"],
                    "double_stops": metrics["double_stops"],
                    # Outcome rates
                    "win_rate": win_rate,
                    "breakeven_rate": breakeven_rate,
                    "loss_rate": loss_rate,
                    # HYDRA specific: trend stats
                    "trend_overrides": metrics.get("trend_overrides", 0),
                    "credit_gate_skips": metrics.get("credit_gate_skips", 0),
                    # Risk
                    "max_drawdown": cumulative.get("max_drawdown", 0),
                    "max_drawdown_pct": cumulative.get("max_drawdown_pct", 0),
                    "avg_daily_pnl": cumulative.get("avg_daily_pnl", 0),
                    # Risk & return metrics
                    "max_loss_stops": self._calculate_max_loss_with_stops(),
                    "max_loss_catastrophic": self._calculate_max_loss_catastrophic(),
                    "capital_deployed": capital_deployed,
                    "return_on_capital": (net_pnl / capital_deployed * 100) if capital_deployed > 0 else 0,
                    # MKT-018: Early close tracking
                    "early_close_triggered": self._early_close_triggered,
                    "early_close_time": self._early_close_time.strftime('%H:%M') if self._early_close_time else "",
                    # MKT-033: Long salvage
                    "long_salvage_revenue": sum(
                        getattr(e, 'call_long_sold_revenue', 0.0) +
                        getattr(e, 'put_long_sold_revenue', 0.0)
                        for e in self.daily_state.entries
                    ),
                },
                saxo_client=self.broker
            )
        except Exception as e:
            logger.error(f"Failed to log HYDRA performance metrics: {e}")

    def log_position_snapshot(self, force: bool = False):
        """
        Log current position snapshot to the Positions tab in Google Sheets.

        ``force`` (I-M1): settlement passes True to bypass the intraday write
        throttle so the final post-settlement snapshot is never silently dropped.

        Fix #69: Positions tab was created with correct headers but never populated.
        Writes one row per SIDE (call/put) for each entry, showing:
        - Entry credit, current spread value, P&L
        - Stop level, distance to stop, whether triggered
        - Trend signal and status (ACTIVE/STOPPED/EXPIRED/SKIPPED)
        """
        # Skip the entire build when nothing will consume it (2026-09-24).
        # Google Sheets is the only sink and it is disabled on every variant
        # since the 2026-07-17 DB migration, so every line below — including a
        # live IBKR FX round-trip for a EUR conversion this USD-base account
        # does not even need (see ib_client.get_balance's 2026-09-10 note) —
        # built a value TradeLoggerService discarded immediately. Those FX calls
        # measured 13% of the broker's shared 5 req/s rate gate, which runs
        # 85% saturated and is precisely what stop detection queues behind.
        # Fails OPEN (see TradeLoggerService.position_snapshot_enabled): an
        # unreadable flag keeps the old behaviour rather than silently
        # switching off a live sink.
        if not self.trade_logger.position_snapshot_enabled:
            return

        try:
            today = get_us_market_time().strftime("%Y-%m-%d")
            positions = []

            # Get EUR exchange rate (once per snapshot, not per position).
            # F5.4: broker-agnostic — _read_fx_rate returns None on failure.
            eur_rate = 0
            if self.trade_logger.currency_enabled:
                eur_rate = self._read_fx_rate(
                    self.trade_logger.base_currency,
                    self.trade_logger.account_currency,
                ) or 0

            for entry in self.daily_state.entries:
                is_hydra = isinstance(entry, HydraIronCondorEntry)
                trend_signal = entry.trend_signal.value.upper() if is_hydra and entry.trend_signal else "NEUTRAL"

                # Call side
                call_skipped = getattr(entry, 'call_side_skipped', False)
                if not call_skipped:
                    is_early_closed = getattr(entry, 'early_closed', False)
                    if entry.call_side_stopped:
                        status = "STOPPED"
                        current_value = entry.call_side_stop
                        pnl = -(entry.call_side_stop - entry.call_spread_credit)
                    elif getattr(entry, 'call_side_expired', False):
                        status = "EARLY_CLOSED" if is_early_closed else "EXPIRED"
                        current_value = 0
                        pnl = entry.call_spread_credit
                    else:
                        status = "ACTIVE"
                        current_value = entry.call_spread_value if entry.call_spread_value else 0
                        pnl = entry.call_spread_credit - current_value

                    eff_stop = self._get_effective_stop_level(entry, "call")
                    stop_level = eff_stop if eff_stop else 0
                    distance = stop_level - current_value if status == "ACTIVE" and stop_level > 0 else 0
                    spread_width = abs(entry.long_call_strike - entry.short_call_strike) if entry.long_call_strike else 0

                    positions.append({
                        "entry_number": entry.entry_number,
                        "leg_type": "Call Spread",
                        "strike": entry.short_call_strike,
                        "expiry": today,
                        "entry_credit": entry.call_spread_credit,
                        "current_value": current_value,
                        "pnl": pnl,
                        "pnl_eur": pnl * eur_rate,
                        "stop_level": stop_level,
                        "distance_to_stop": distance,
                        "stop_triggered": "Yes" if entry.call_side_stopped else "No",
                        "side": "Call",
                        "spread_width": spread_width,
                        "position_id": entry.short_call_position_id or "",
                        "trend_signal": trend_signal,
                        "status": status
                    })

                # Put side
                put_skipped = getattr(entry, 'put_side_skipped', False)
                if not put_skipped:
                    is_early_closed = getattr(entry, 'early_closed', False)
                    if entry.put_side_stopped:
                        status = "STOPPED"
                        current_value = entry.put_side_stop
                        pnl = -(entry.put_side_stop - entry.put_spread_credit)
                    elif getattr(entry, 'put_side_expired', False):
                        status = "EARLY_CLOSED" if is_early_closed else "EXPIRED"
                        current_value = 0
                        pnl = entry.put_spread_credit
                    else:
                        status = "ACTIVE"
                        current_value = entry.put_spread_value if entry.put_spread_value else 0
                        pnl = entry.put_spread_credit - current_value

                    eff_stop = self._get_effective_stop_level(entry, "put")
                    stop_level = eff_stop if eff_stop else 0
                    distance = stop_level - current_value if status == "ACTIVE" and stop_level > 0 else 0
                    spread_width = abs(entry.short_put_strike - entry.long_put_strike) if entry.long_put_strike else 0

                    positions.append({
                        "entry_number": entry.entry_number,
                        "leg_type": "Put Spread",
                        "strike": entry.short_put_strike,
                        "expiry": today,
                        "entry_credit": entry.put_spread_credit,
                        "current_value": current_value,
                        "pnl": pnl,
                        "pnl_eur": pnl * eur_rate,
                        "stop_level": stop_level,
                        "distance_to_stop": distance,
                        "stop_triggered": "Yes" if entry.put_side_stopped else "No",
                        "side": "Put",
                        "spread_width": spread_width,
                        "position_id": entry.short_put_position_id or "",
                        "trend_signal": trend_signal,
                        "status": status
                    })

            self.trade_logger.log_position_snapshot(positions, force=force)
        except Exception as e:
            logger.error(f"Failed to log HYDRA position snapshot: {e}")

    def _log_entry(self, entry):
        """
        Log entry to Google Sheets with trend info.

        Overrides parent to:
        - Use "HYDRA" instead of "MEIC"
        - Include trend signal in the action
        - Handle one-sided entries (show only placed side's strikes)

        Fix #49: Use override_reason to determine correct tag:
        - MKT-011: Credit gate triggered override
        - MKT-010: Illiquidity fallback triggered override
        - Trend: EMA trend filter determined one-sided
        """
        try:
            # Determine entry type and format strikes accordingly
            is_hydra_entry = isinstance(entry, HydraIronCondorEntry)

            if is_hydra_entry and entry.call_only:
                # Call spread only
                strike_str = f"C:{entry.short_call_strike}/{entry.long_call_strike}"
                entry_type = "Call Spread"
                # Fix #49: Use override_reason for correct tag
                override_reason = getattr(entry, 'override_reason', None)
                if override_reason == "downday-035":
                    trend_tag = "[DOWNDAY-035]"
                elif override_reason == "mkt-035":
                    trend_tag = "[MKT-035]"
                elif override_reason == "mkt-038":
                    trend_tag = "[MKT-038]"
                elif override_reason == "mkt-011":
                    trend_tag = "[MKT-011]"
                elif override_reason == "mkt-010":
                    trend_tag = "[MKT-010]"
                elif override_reason == "mkt-040":
                    trend_tag = "[MKT-040]"
                elif override_reason == "base-downday":
                    trend_tag = "[BASE-DOWNDAY]"
                else:
                    trend_tag = "[BEARISH]"
            elif is_hydra_entry and entry.put_only:
                # Put spread only
                strike_str = f"P:{entry.short_put_strike}/{entry.long_put_strike}"
                entry_type = "Put Spread"
                # Fix #49: Use override_reason for correct tag
                override_reason = getattr(entry, 'override_reason', None)
                if override_reason == "mkt-011":
                    trend_tag = "[MKT-011]"
                elif override_reason == "mkt-010":
                    trend_tag = "[MKT-010]"
                else:
                    trend_tag = "[BULLISH]"
            elif getattr(entry, "structure", None) == "long_strangle":
                # TWO LONG LEGS, NO SHORTS. The IC branch below would render
                # "C:0.0/767.0 P:0.0/762.0" — the 0.0s are absent short strikes
                # — and store the type as "Iron Condor". That is wrong in a
                # PERSISTED row, not just on screen.
                strike_str = (
                    f"C:{entry.long_call_strike} P:{entry.long_put_strike}"
                )
                entry_type = "Long Strangle"
                trend_tag = "[LONG-GAMMA]"
            else:
                # Full IC (neutral)
                strike_str = (
                    f"C:{entry.short_call_strike}/{entry.long_call_strike} "
                    f"P:{entry.short_put_strike}/{entry.long_put_strike}"
                )
                entry_type = "Iron Condor"
                trend_tag = "[NEUTRAL]"

            # Fix #54: Add expiry_date and dte for 0DTE options
            # Fix #59: Add EMA values to trade_reason instead of Account Summary
            today_str = get_us_market_time().strftime("%Y-%m-%d")
            ema_20 = getattr(entry, 'ema_20_at_entry', None)
            ema_40 = getattr(entry, 'ema_40_at_entry', None)
            ema_info = ""
            if ema_20 is not None and ema_40 is not None:
                ema_info = f" | EMA20: {ema_20:.2f}, EMA40: {ema_40:.2f}"

            # Per-side credits: only include credit for sides that were actually placed
            log_call_credit = entry.call_spread_credit if not getattr(entry, 'call_side_skipped', False) else None
            log_put_credit = entry.put_spread_credit if not getattr(entry, 'put_side_skipped', False) else None

            self.trade_logger.log_trade(
                action=f"HYDRA Entry #{entry.entry_number} {trend_tag}",
                strike=strike_str,
                price=entry.total_credit,
                delta=0.0,
                pnl=0.0,
                saxo_client=self.broker,  # Fix #63: Enable EUR conversion
                underlying_price=self.current_price,
                vix=self.current_vix,
                option_type=entry_type,
                expiry_date=today_str,  # Fix #54: 0DTE expiry is today
                dte=0,  # Fix #54: 0DTE
                premium_received=entry.total_credit,
                trade_reason=f"Entry | Trend: {trend_tag} | Credit: ${entry.total_credit:.2f}{ema_info}",
                call_credit=log_call_credit,
                put_credit=log_put_credit,
            )

            logger.info(
                f"Entry #{entry.entry_number} {trend_tag} recorded: "
                f"SPX={self.current_price:.2f}, Credit=${entry.total_credit:.2f}, "
                f"Type={entry_type}, Strikes: {strike_str}"
            )
        except Exception as e:
            logger.error(f"Failed to log entry: {e}")

    # =========================================================================
    # STATE FILE OVERRIDES (HYDRA uses separate state file from MEIC)
    # =========================================================================
    # CRITICAL: These overrides ensure HYDRA uses its own state file
    # (hydra_state.json) instead of sharing with MEIC (meic_state.json).
    # This is necessary when both bots may run simultaneously.

    def _atomic_write_json(self, path: str, data) -> None:
        """Write ``data`` as JSON to ``path`` atomically and durably.

        Writes to ``path + ".tmp"``, flushes Python buffers + ``fsync``s the
        file data to disk, atomically renames over ``path``, then ``fsync``s
        the parent directory. A power-loss / SIGKILL mid-write therefore
        leaves the prior file intact rather than a truncated or empty one —
        RUNBOOKS RB-5 crash recovery assumes the on-disk state is
        whole-or-absent. The temp file is removed if the write fails.
        Directory fsync is best-effort (not all platforms support it).
        """
        temp_file = path + ".tmp"
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        try:
            with open(temp_file, "w") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temp_file, path)
            try:
                dir_fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass
        except Exception:
            try:
                if os.path.exists(temp_file):
                    os.remove(temp_file)
            except OSError:
                pass
            raise

    def _state_option_feed_reason(self):
        """`option_feed_degraded()` for the state file, guaranteed non-raising.

        The state write happens every heartbeat and must never fail over a
        display field, so this swallows everything. Kept separate from
        `option_feed_degraded` so the trading-path veto keeps its own,
        unswallowed behaviour.
        """
        try:
            return self.option_feed_degraded()
        except Exception:  # noqa: BLE001
            return None

    def _save_state_to_disk(self):
        """
        Save current daily state to disk for crash recovery.

        OVERRIDE: Uses HYDRA_STATE_FILE instead of MEIC's STATE_FILE.
        Also saves trend-following specific fields (call_only, put_only, trend_signal).
        """
        try:
            # Polish Item 2: ARGUS Check 2 reads `last_heartbeat_at` to
            # detect bot-process-alive-but-frozen. Written here so EVERY
            # state-write (status_interval ~10s + every entry/stop/
            # settlement event) refreshes the timestamp. ARGUS threshold
            # is 5 min, so even a slow ~10s cadence stays well under.
            # ISO-8601 UTC for portability across timezones / json parsers.
            from datetime import datetime as _dt, timezone as _tz
            last_heartbeat_at = _dt.now(_tz.utc).isoformat().replace("+00:00", "Z")

            state_data = {
                "bot_type": "hydra",  # Identify this as HYDRA state
                "date": self.daily_state.date,
                "state": self.state.value,
                "last_heartbeat_at": last_heartbeat_at,  # Polish Item 2 (ARGUS)
                # 2026-08-31 forensic: persisted for VISIBILITY only (dashboard,
                # ARGUS) — deliberately NOT restored on process restart (see
                # _load_state_file_history), so "restart clears the halt"
                # stays the operational convention unchanged. Key name matches
                # get_dashboard_metrics()'s existing "critical_intervention" key.
                # getattr-defensive: base_strategy.__init__ always sets both
                # (see MEICStrategy.__init__), but a strategy built via
                # __new__() for testing/partial-construction may not have
                # reached __init__ yet.
                "critical_intervention": getattr(self, "_critical_intervention_required", False),
                # DATA-002 (2026-11-09): why entries are blocked, so the
                # dashboard can SAY so instead of showing a bot that merely
                # never trades — which is how a delayed-feed incident ran for
                # five sessions unnoticed.
                #
                # ⚠️ These MUST live here, in `_save_state_to_disk`'s own dict.
                # They were first added to `get_dashboard_metrics()` — which
                # reads plausibly but is a DIFFERENT dict that never reaches
                # hydra_state.json, so the banner could never have fired. Caught
                # by post-deploy verification, not by the tests, because those
                # asserted the strings appeared somewhere in the file.
                # DATA-002b: the OPTION (OPRA) feed counts too. It blocks new
                # entries through the credit-gate veto, so the banner must say
                # so — the 2026-11-02 incident was invisible for five sessions
                # precisely because a blocked bot and an idle bot looked the
                # same. SPX/VIX take precedence in the message when both are
                # degraded (they are the more fundamental failure); the OPRA
                # reason is reported when it is the only one.
                "market_data_degraded": bool(
                    getattr(self, "_md_degraded_reason", None)
                    or self._state_option_feed_reason()),
                "market_data_reason": (getattr(self, "_md_degraded_reason", None)
                                       or self._state_option_feed_reason()),
                "market_data_degraded_since": getattr(self, "_md_degraded_since", None),
                # QTY-LEDGER: contracts the broker holds that we never booked.
                # Persisted because POS-003 sees them INTRADAY and the figure is
                # unobservable after expiry (every leg reads q=0.0), so a restart
                # between detection and settlement would lose it outright.
                "qty_mismatch_ledger": list(
                    (getattr(self, "_qty_mismatch_ledger", None) or {}).values()),
                # STATE-004 restart-gap backstop (2026-09-06). UNLIKE
                # critical_intervention above, this one IS restored on
                # restart (same-day only, see _load_state_file_history) —
                # it records that the overnight check already ran cleanly
                # today, so a mid-session restart doesn't re-run it.
                "overnight_check_date": getattr(self, "_overnight_check_date", None),
                "critical_intervention_reason": getattr(self, "_critical_intervention_reason", ""),
                "next_entry_index": self._next_entry_index,
                # Phase 2 X-1: top-level contract count for dashboard / agents / HOMER.
                # Individual entries already carry their own `contracts` (written inside
                # the per-entry dict below); this top-level field is a convenience so
                # readers don't need to iterate entries to know today's scale.
                "contracts_per_entry": self.contracts_per_entry,
                "entries_completed": self.daily_state.entries_completed,
                "entries_failed": self.daily_state.entries_failed,
                "entries_skipped": self.daily_state.entries_skipped,
                "total_credit_received": self.daily_state.total_credit_received,
                "total_realized_pnl": self.daily_state.total_realized_pnl,
                # Brandon overlay double-book guard — persisted ATOMICALLY with
                # total_realized_pnl (this same os.replace save) so a restart can never
                # restore the guard WITHOUT the booked total it protects, which would
                # silently lose the overlay (2026-07-18 review). getattr: empty for
                # non-Brandon variants and during pre-super().__init__ base recovery.
                "brandon_overlay_booked": sorted(getattr(self, "_brandon_overlay_booked", set()) or set()),
                # Persisted with the guard it belongs to (2026-09-10): the
                # aggregate-only overlay total must survive the restart that
                # produced it, or the day reads as an unexplained drift.
                "brandon_unattributed_overlay": float(
                    getattr(self, "_brandon_unattributed_overlay", 0.0) or 0.0),
                # Same reasoning, for the failed-entry unwind P&L (2026-09-24):
                # it is a per-day aggregate-only total consumed by that day's
                # RECONCILE. A restart between the ORDER-010 booking and the
                # daily summary would otherwise read the day as unexplained
                # drift — which is precisely the restart that causes it.
                "failed_entry_unattributed_pnl": float(
                    getattr(self.daily_state, "failed_entry_unattributed_pnl", 0.0) or 0.0),
                # The attempt COUNT travels with the amount, for the same
                # reason and in the same save. A restart that preserved the
                # dollars but reset the count would write a summary saying the
                # day lost money on zero failed attempts — the contradiction
                # the column exists to rule out.
                "failed_entry_attempts": int(
                    getattr(self.daily_state, "failed_entry_attempts", 0) or 0),
                "total_commission": self.daily_state.total_commission,
                "call_stops_triggered": self.daily_state.call_stops_triggered,
                "put_stops_triggered": self.daily_state.put_stops_triggered,
                "double_stops": self.daily_state.double_stops,
                "circuit_breaker_opens": self.daily_state.circuit_breaker_opens,
                # Fix #55/#56/#57: HYDRA specific counters
                "one_sided_entries": self.daily_state.one_sided_entries,
                "trend_overrides": self.daily_state.trend_overrides,
                "credit_gate_skips": self.daily_state.credit_gate_skips,
                # MKT-036: Stop confirmation avoided counter
                "stops_avoided_mkt036": self.daily_state.stops_avoided_mkt036,
                # MKT-018: Early close state
                # getattr: these are set post-super().__init__(); state save during
                # base-class recovery may fire before they exist.
                "early_close_triggered": getattr(self, '_early_close_triggered', False),
                "early_close_time": getattr(self, '_early_close_time', None) and self._early_close_time.isoformat() if getattr(self, '_early_close_time', None) else None,
                "early_close_pnl": getattr(self, '_early_close_pnl', None),
                # MKT-021: Pre-entry ROC gate state
                "roc_gate_triggered": getattr(self, '_roc_gate_triggered', False),
                # MKT-034: VIX gate state
                "vix_gate_resolved": getattr(self, '_vix_gate_resolved', False),
                "vix_gate_start_slot": getattr(self, '_vix_gate_start_slot', 0),
                # Dashboard: entry schedule for pending slot display
                "entry_schedule": {
                    "base": [t.strftime('%H:%M') for t in self.entry_times[:self._base_entry_count]],
                    "conditional": [t.strftime('%H:%M') for t in self._conditional_entry_times],
                },
                # Dashboard: config flags for banner display
                # getattr: flags are set post-super(); if state save is
                # triggered during base-class recovery they may not exist yet.
                "fomc_t1_callonly_enabled": getattr(self, 'fomc_t1_callonly_enabled', True),
                "fomc_t1_skip_enabled": getattr(self, 'fomc_t1_skip_enabled', False),
                "fomc_announcement_skip": bool(self.strategy_config.get('fomc_announcement_skip', False)),
                "downday_callonly_enabled": getattr(self, 'downday_callonly_enabled', True),
                # Dashboard: dry-mode override flag — when both dry_run and
                # dry_run_force_normal_day are true, FOMC date-based skips are
                # bypassed at runtime. The banner needs both to render the
                # correct "trading normally" message instead of "ALL ENTRIES
                # SKIPPED" when T+1 + skip_enabled would otherwise show the
                # blackout text but the runtime gate is letting entries through.
                "dry_run": bool(getattr(self, 'dry_run', False)),
                "dry_run_force_normal_day": bool(getattr(self, 'dry_run_force_normal_day', False)),
                "entries": []
            }

            # Serialize each entry with HYDRA-specific fields
            for entry in self.daily_state.entries:
                is_hydra_entry = isinstance(entry, HydraIronCondorEntry)
                entry_data = {
                    "entry_number": entry.entry_number,
                    "entry_time": entry.entry_time.isoformat() if hasattr(entry.entry_time, 'isoformat') else entry.entry_time,
                    "strategy_id": entry.strategy_id,
                    # Strikes
                    "short_call_strike": entry.short_call_strike,
                    "long_call_strike": entry.long_call_strike,
                    "short_put_strike": entry.short_put_strike,
                    "long_put_strike": entry.long_put_strike,
                    # Position IDs
                    "short_call_position_id": entry.short_call_position_id,
                    "long_call_position_id": entry.long_call_position_id,
                    "short_put_position_id": entry.short_put_position_id,
                    "long_put_position_id": entry.long_put_position_id,
                    # UICs
                    "short_call_uic": entry.short_call_uic,
                    "long_call_uic": entry.long_call_uic,
                    "short_put_uic": entry.short_put_uic,
                    "long_put_uic": entry.long_put_uic,
                    # Credits
                    "total_credit": entry.total_credit,
                    "call_spread_credit": entry.call_spread_credit,
                    "put_spread_credit": entry.put_spread_credit,
                    # Stops (base + effective with MKT-042 decay applied)
                    "call_side_stop": entry.call_side_stop,
                    "put_side_stop": entry.put_side_stop,
                    "effective_call_stop": self._get_effective_stop_level(entry, "call"),
                    "effective_put_stop": self._get_effective_stop_level(entry, "put"),
                    # Actual stop debit (for dashboard per-entry P&L accuracy)
                    "actual_call_stop_debit": entry.actual_call_stop_debit,
                    "actual_put_stop_debit": entry.actual_put_stop_debit,
                    # Close reason — set by the close path that fired
                    # (TP / BREACH / STOP / EXPIRED). Empty until a close
                    # happens. Read by the dashboard to label DONE entries
                    # with what actually happened instead of just "DONE".
                    "close_reason": getattr(entry, "close_reason", ""),
                    # Real per-entry realized net P&L (accumulated by
                    # _book_realized_pnl). Persist so a mid-day restart keeps the
                    # per-entry attribution consistent with total_realized_pnl.
                    "realized_pnl": getattr(entry, "realized_pnl", 0.0),
                    # Overlay-hedge P&L booked flag (prevents restart double-book).
                    "overlay_pnl_booked": getattr(entry, "overlay_pnl_booked", False),
                    # Status
                    "is_complete": entry.is_complete,
                    "call_side_stopped": entry.call_side_stopped,
                    "put_side_stopped": entry.put_side_stopped,
                    "call_side_expired": entry.call_side_expired,
                    "put_side_expired": entry.put_side_expired,
                    "call_side_skipped": entry.call_side_skipped,
                    "put_side_skipped": entry.put_side_skipped,
                    # L-H5: persist pivot-closed flags so a mid-day restart does
                    # NOT re-book a directional-pivot-closed side's credit at
                    # settlement (the re-book guard skips pivot-closed sides; the
                    # recovery path already restores these flags).
                    "call_side_pivot_closed": getattr(entry, "call_side_pivot_closed", False),
                    "put_side_pivot_closed": getattr(entry, "put_side_pivot_closed", False),
                    # L-M3 double-book guard (2026-09-10). Every OTHER disposition
                    # flag was already persisted; this one was set via setattr and
                    # never written, so a restart resurrected it as False and the
                    # external-close path could book the SAME side a second time.
                    # It must live in the same atomic os.replace save as
                    # total_realized_pnl, for the same reason brandon_overlay_booked
                    # does: a guard restored without the total it protects is worse
                    # than no guard.
                    "call_side_pnl_booked_external": getattr(entry, "call_side_pnl_booked_external", False),
                    "put_side_pnl_booked_external": getattr(entry, "put_side_pnl_booked_external", False),
                    # Fix #61: Position merge tracking
                    "call_side_merged": entry.call_side_merged,
                    "put_side_merged": entry.put_side_merged,
                    # Commission tracking
                    "open_commission": entry.open_commission,
                    "close_commission": entry.close_commission,
                    # HYDRA specific: trend-following fields
                    # FIX #43: Use getattr to handle both HydraIronCondorEntry and
                    # dynamically-added attributes on IronCondorEntry (from recovery)
                    "call_only": getattr(entry, 'call_only', False),
                    "put_only": getattr(entry, 'put_only', False),
                    "trend_signal": getattr(entry, 'trend_signal', None).value if getattr(entry, 'trend_signal', None) else None,
                    # Fix #49: Track override reason for correct logging after recovery
                    "override_reason": getattr(entry, 'override_reason', None),
                    # Skip tracking: reason when entry is fully skipped
                    "skip_reason": getattr(entry, 'skip_reason', ""),
                    # execution_failed (2026-07-31): distinguishes a genuine order-placement
                    # FAILURE from a deliberate strategic skip — see field docstring on
                    # IronCondorEntry (base_strategy.py).
                    "execution_failed": getattr(entry, 'execution_failed', False),
                    # Fill prices (for /entry display after restart)
                    "short_call_fill_price": entry.short_call_fill_price,
                    "long_call_fill_price": entry.long_call_fill_price,
                    "short_put_fill_price": entry.short_put_fill_price,
                    "long_put_fill_price": entry.long_put_fill_price,
                    # Fix #52: Contract count for multi-contract support
                    "contracts": entry.contracts,
                    # Fix #59: EMA values at entry time for Trades tab logging
                    "ema_20_at_entry": getattr(entry, 'ema_20_at_entry', None),
                    "ema_40_at_entry": getattr(entry, 'ema_40_at_entry', None),
                    # MKT-018: Early close marker
                    "early_closed": getattr(entry, 'early_closed', False),
                    # MKT-033: Long leg salvage tracking
                    "call_long_sold": getattr(entry, 'call_long_sold', False),
                    "put_long_sold": getattr(entry, 'put_long_sold', False),
                    "call_long_sold_revenue": getattr(entry, 'call_long_sold_revenue', 0.0),
                    "put_long_sold_revenue": getattr(entry, 'put_long_sold_revenue', 0.0),
                    # Stop timestamps (for dashboard stop markers)
                    "call_stop_time": entry.call_stop_time,
                    "put_stop_time": entry.put_stop_time,
                    # Unified close_time covers Brandon TP/breach closes
                    # which don't set the side-specific stop_time fields.
                    "close_time": getattr(entry, "close_time", ""),
                    # MKT-036: Stop confirmation timer
                    "call_breach_time": entry.call_breach_time.isoformat() if getattr(entry, 'call_breach_time', None) else None,
                    "put_breach_time": entry.put_breach_time.isoformat() if getattr(entry, 'put_breach_time', None) else None,
                    "call_breach_count": getattr(entry, 'call_breach_count', 0),
                    "put_breach_count": getattr(entry, 'put_breach_count', 0),
                    # MKT-041: Cushion recovery danger flags
                    "call_hit_danger": getattr(entry, 'call_hit_danger', False),
                    "put_hit_danger": getattr(entry, 'put_hit_danger', False),
                    # Dashboard: live spread values for cushion display
                    "call_spread_value": entry.call_spread_value if not entry.call_side_stopped else 0,
                    "put_spread_value": entry.put_spread_value if not entry.put_side_stopped else 0,
                    # Dashboard: surviving long leg value after MKT-025 stop (long stays open)
                    # Value = long_price * 100 * contracts (what we'd get if sold now)
                    # Fix #85: Only populate when short_only_stop=True (MKT-025 mode).
                    # When both legs are closed on stop, long sale proceeds are already
                    # included in actual_stop_debit — showing long_value would double-count.
                    "call_long_value": (entry.long_call_price * 100 * entry.contracts
                                        if self.short_only_stop and entry.call_side_stopped
                                        and not getattr(entry, 'call_long_sold', False) and entry.long_call_uic
                                        else 0),
                    "put_long_value": (entry.long_put_price * 100 * entry.contracts
                                       if self.short_only_stop and entry.put_side_stopped
                                       and not getattr(entry, 'put_long_sold', False) and entry.long_put_uic
                                       else 0),
                }
                state_data["entries"].append(entry_data)

            # Dashboard: accumulate P&L history (one point per minute)
            # Only record when there are placed entries (skip pre-market zeros)
            active_entries = [e for e in self.daily_state.entries if e.entry_time]
            if active_entries or self._pnl_history:
                now = get_us_market_time()
                time_key = now.strftime("%H:%M")
                # Compute net P&L: realized + unrealized (active sides) + surviving longs - commission
                net_pnl = self.daily_state.total_realized_pnl - self.daily_state.total_commission
                for entry in active_entries:
                    if isinstance(entry, CalendarEntry):
                        # Calendars are a debit purchase, not a credit sale — the
                        # credit-vertical math below (call_spread_credit -
                        # call_spread_value) is meaningless for them: their
                        # call_spread_credit/put_spread_credit are always ~0, while
                        # call_spread_value/put_spread_value are OVERRIDDEN to mean
                        # the calendar's own mark value, not IC cost-to-close.
                        # Plugging those into the IC formula silently produced
                        # net_pnl ≈ -calendar_value instead of the correct
                        # calendar_value - net_debit (found 2026-08-03: dashboard
                        # showed -$164 on a position whose real P&L was -$8).
                        # entry.unrealized_pnl is the authoritative, phase-aware
                        # formula already used everywhere else calendar P&L is
                        # surfaced (DB snapshots, sidecar, heartbeat log) — reuse
                        # it instead of hand-rolling calendar math here too.
                        entry_age = (now - entry.entry_time).total_seconds() if entry.entry_time else 999.0
                        is_fresh = entry_age < 60.0
                        if is_fresh and entry.calendar_value == 0:
                            pass  # marks not loaded yet this minute — contribute 0, not -net_debit
                        else:
                            net_pnl += entry.unrealized_pnl
                        continue
                    call_active = (not entry.call_side_stopped and not entry.call_side_skipped
                                   and not entry.call_side_expired)
                    put_active = (not entry.put_side_stopped and not entry.put_side_skipped
                                  and not entry.put_side_expired)
                    # Stale-mark guard: when spread_value is 0 with non-trivial
                    # credit on a JUST-PLACED entry, the bot hasn't refreshed
                    # prices yet (default IronCondorEntry.{call,put}_spread_value
                    # = 0.0), so credit-0 would produce a phantom +credit
                    # unrealized that vanishes on the next tick — visible as a
                    # misleading first-point spike on the dashboard's chart.
                    # (2026-05-05 fix; same pattern as
                    # bots/hydra/brandon/take_profit.py:evaluate.)
                    #
                    # The original guard `credit>0 and value==0` also misfired
                    # at expiration / TP close, when value LEGITIMATELY hits 0
                    # before _process_expired_credits flips the *_side_expired
                    # flags and books the credit into realized. That window
                    # caused a chart cliff down to ~realized-commission (e.g.
                    # 2026-05-28 variant A: chart ended at -$10 while TODAY
                    # tile correctly read +$237.50). Restrict the guard to
                    # entries placed within the last 60s so post-placement zero
                    # is treated as stale, but post-expiration zero contributes
                    # the credit normally.
                    entry_age = (now - entry.entry_time).total_seconds() if entry.entry_time else 999.0
                    is_fresh = entry_age < 60.0
                    if call_active:
                        if entry.call_spread_credit > 0 and (entry.call_spread_value or 0) == 0 and is_fresh:
                            pass  # stale — contribute 0 this minute
                        else:
                            net_pnl += entry.call_spread_credit - (entry.call_spread_value or 0)
                    if put_active:
                        if entry.put_spread_credit > 0 and (entry.put_spread_value or 0) == 0 and is_fresh:
                            pass
                        else:
                            net_pnl += entry.put_spread_credit - (entry.put_spread_value or 0)
                    # Surviving long legs after MKT-025 stop. Only applies in
                    # short-only-stop mode (the long leg stays open after the
                    # short closes). Without the self.short_only_stop guard
                    # this fires on EVERY closed side — including Brandon TP
                    # and breach exits that close BOTH legs — and adds a
                    # phantom long_*_price × 100 × contracts to the dashboard
                    # P&L curve. Live evidence 2026-05-07: B's 3 TP'd entries
                    # had ~$0.50 long_put_price × 100 × 15c = $750 phantom
                    # each, inflating the chart from real ~$562 to ~$2,400.
                    # Per-entry serialization at ~line 8825 already gates on
                    # short_only_stop; this section was missing that guard.
                    if self.short_only_stop:
                        if entry.call_side_stopped and not getattr(entry, 'call_long_sold', False) and entry.long_call_uic:
                            net_pnl += entry.long_call_price * 100 * entry.contracts
                        if entry.put_side_stopped and not getattr(entry, 'put_long_sold', False) and entry.long_put_uic:
                            net_pnl += entry.long_put_price * 100 * entry.contracts

                # Append or update current minute
                if self._pnl_history and self._pnl_history[-1]["time"] == time_key:
                    self._pnl_history[-1]["pnl"] = round(net_pnl, 2)
                else:
                    self._pnl_history.append({"time": time_key, "pnl": round(net_pnl, 2)})

            state_data["pnl_history"] = self._pnl_history

            # Persist intraday OHLC so it survives mid-day restarts
            state_data["market_data_ohlc"] = {
                "spx_open": self.market_data.spx_open,
                "spx_high": self.market_data.spx_high,
                "spx_low": self.market_data.spx_low if self.market_data.spx_low != float('inf') else 0.0,
                "vix_open": self.market_data.vix_open,
                "vix_high": self.market_data.vix_high,
                "vix_low": self.market_data.vix_low if self.market_data.vix_low != float('inf') else 0.0,
            }

            # Persist the last-seen SPX so a POST-CLOSE restart can still verify
            # ITM settlement (IBKR-audit #5b, 2026-06-17). Without it the live
            # index read fails on a fresh restart (snapshot not warmed up) and an
            # ITM-settled short is mis-booked as WORTHLESS = a phantom profit
            # (the 06-17 variant-C +$336.70-vs-actual-(-$3.1k) bug). Consumed by
            # _settlement_spx_level's fallback chain.
            #
            # 2026-08-13 fix: `self.current_price` (refreshed on every live tick,
            # base_strategy.py) must come FIRST — `self.spx_price` is a strategy-
            # level attribute set exactly ONCE, at process __init__/state-recovery
            # (strategy.py's _load_state_file_history), and never touched again by
            # the live feed. The old `spx_price or current_price` order meant this
            # frozen recovery value — always truthy once set — permanently won the
            # `or`, silently overwriting the live price on every save for the rest
            # of that process's life (found via a full-fleet audit: A/B/C were all
            # persisting an SPX level hundreds of points stale). current_price
            # falls back to the recovered spx_price only in the genuine edge case
            # where no live tick has landed yet (e.g. the first instant after a
            # fresh restart).
            state_data["last_spx_price"] = (
                getattr(self, "current_price", 0.0) or getattr(self, "spx_price", 0.0) or 0.0
            )

            state_data["last_saved"] = get_us_market_time().isoformat()

            # Write atomically + durably (temp → fsync → rename → dir fsync).
            self._atomic_write_json(self.state_file, state_data)
            logger.debug(f"HYDRA state saved to {self.state_file}")

        except Exception as e:
            logger.error(f"Failed to save HYDRA state: {e}")

    def _register_position(self, entry: IronCondorEntry, leg_name: str):
        """
        Register a position leg with the Position Registry using HYDRA bot name.

        Override from MEIC to use "HYDRA" instead of "MEIC" for proper isolation
        when both bots run simultaneously.

        Args:
            entry: IronCondorEntry containing the position
            leg_name: Which leg ("short_call", "long_call", "short_put", "long_put")
        """
        position_id = getattr(entry, f"{leg_name}_position_id")
        # CRITICAL: Reject both None and the string "None"
        if not position_id or position_id == "None":
            if position_id == "None":
                logger.error(f"BUG DETECTED: {leg_name} has string 'None' as position_id - not registering")
            return

        strike = getattr(entry, f"{leg_name}_strike")

        try:
            self.registry.register(
                position_id=position_id,
                bot_name="HYDRA",  # Use HYDRA instead of MEIC for isolation
                strategy_id=entry.strategy_id,
                metadata={
                    "entry_number": entry.entry_number,
                    "leg_type": leg_name,
                    "strike": strike
                }
            )
        except Exception as e:
            logger.error(f"Registry error registering {leg_name} position {position_id}: {e}")

    def _check_state_consistency(self) -> Optional[str]:
        """
        STATE-002: Validate that strategy state matches actual positions.

        OVERRIDE: Uses BOT_NAME ("HYDRA") instead of hardcoded "MEIC" in parent class.

        Returns:
            Error message if inconsistent, None if OK
        """
        from bots.hydra.base_strategy import MEICState

        active_entries = len(self.daily_state.active_entries)

        # Check state vs position count
        if self.state == MEICState.MONITORING and active_entries == 0:
            return "State is MONITORING but no active entries"

        if self.state == MEICState.IDLE and active_entries > 0:
            return f"State is IDLE but have {active_entries} active entries"

        if self.state == MEICState.WAITING_FIRST_ENTRY and active_entries > 0:
            # This is OK - waiting for next entry while monitoring existing
            pass

        # Path-B dry-run skip (2026-04-30): mirrors the gate added to the
        # MEIC parent class on 2026-04-27 (commit fe7d0ba). Without this,
        # the HYDRA override fires false STATE-002 mismatches every ~5s in
        # dry mode because _simulate_entry creates DRY_* position IDs that
        # are intentionally not registered (registry has 0, active_entries
        # has 4). Dry positions are tracked in active_entries directly —
        # the registry comparison is meaningless in dry mode.
        if self.dry_run:
            return None

        # Cross-check with Position Registry
        # DEF-4's registry count comparison was DELETED here on 2026-09-18.
        #
        # It compared `sum(len(e.all_position_ids))` against the Position
        # Registry's count. On IBKR BOTH sides are permanently zero:
        # all_position_ids is built from `*_position_id`, which has no IBKR
        # equivalent, and the registry is vestigial (always empty). It compared
        # 0 with 0 and could never report a mismatch.
        #
        # The protection it was meant to give — "the positions I think I hold
        # are not the positions the broker shows" — is provided in the conid
        # model by POS-003 (_check_hourly_reconciliation, hourly during market
        # hours) and POS-004 at settlement. Those are the real checks; this was
        # never the authority on IBKR.
        #
        # The STATE-MACHINE half of STATE-002 above is untouched and still
        # fires: "MONITORING but no active entries", "IDLE but N active
        # entries". That half caught a real transition on B at 09:46 today.

        return None

    def _expected_position_quantities(self) -> Dict[Any, int]:
        """Net contract quantity HYDRA expects open per conid (F4.4).

        Sums every TRACKED entry's still-tracked legs — short legs
        negative, long legs positive. A leg whose ``*_uic`` has been
        cleared (closed / settled / sold) contributes nothing. Two
        entries on the same conid sum naturally, so a merged broker
        position reconciles cleanly instead of looking "missing".
        See ``docs/migration/F4_POSITION_FLOW_DESIGN.md`` §4.

        AUDIT #45: iterate ``daily_state.entries`` (ALL tracked entries),
        NOT ``active_entries``. Under MKT-025 short-only stops, a stop
        closes only the SHORT leg and leaves the LONG leg open until 0DTE
        settlement, but the entry's ``active_entries`` membership flips to
        "done" the moment both sides are stopped. Keying expected on
        active_entries therefore dropped the still-open longs of a fully
        short-only-stopped entry, so settlement declared the day complete
        while those longs were still live on the broker. Driving expected
        off every still-tracked ``*_uic`` keeps each open leg in the set
        until the broker actually shows quantity 0.

        Returns:
            ``{conid: signed_net_quantity}``.
        """
        expected: Dict[Any, int] = {}
        for entry in self.daily_state.entries:
            contracts = getattr(entry, "contracts", 1) or 1
            for leg in LEG_NAMES:
                uic = getattr(entry, f"{leg}_uic", None)
                if not uic:
                    continue
                sign = -1 if leg.startswith("short") else 1
                expected[uic] = expected.get(uic, 0) + sign * contracts
        return expected

    def _record_qty_mismatch(self, discrepant, actual_positions, now) -> None:
        """Log a confirmed POS-003 quantity mismatch into a day-scoped ledger.

        Priced from the broker's own ``avgPrice`` on the surplus contracts, so
        the figure is what was actually paid rather than a mid-based guess. A
        positive ``est_unbooked`` means contracts we hold and never booked; the
        sign is informational only — nothing trades off this.

        Keyed by conid and kept at the FIRST sighting's excess, because POS-003
        re-runs hourly and must not inflate the ledger on every pass. Never
        raises: this is bookkeeping beside a safety check, and must not be able
        to break reconciliation.
        """
        try:
            ledger = getattr(self, "_qty_mismatch_ledger", None)
            if ledger is None:
                ledger = self._qty_mismatch_ledger = {}
            for conid, (exp_qty, act_qty) in (discrepant or {}).items():
                key = str(conid)
                if key in ledger:
                    continue                      # first sighting wins
                excess = int(act_qty) - int(exp_qty)
                avg = None
                for pos in (actual_positions or []):
                    if pos.get("instrument_id") != conid:
                        continue
                    raw = pos.get("raw") or {}
                    for f in ("avgPrice", "avg_price", "baseAvgPrice"):
                        if raw.get(f) not in (None, ""):
                            try:
                                avg = float(raw[f])
                            except (TypeError, ValueError):
                                avg = None
                            break
                    if avg is not None:
                        break
                ledger[key] = {
                    "conid": key,
                    "expected": int(exp_qty),
                    "actual": int(act_qty),
                    "excess": excess,
                    "avg_price": avg,
                    "est_unbooked": (round(abs(excess) * avg * 100.0, 2)
                                     if avg is not None else None),
                    "first_seen": now.strftime("%Y-%m-%d %H:%M:%S"),
                }
                logger.warning(
                    "  QTY-LEDGER conid %s: %+d contract(s) beyond expected "
                    "(%d vs %d) at avg $%s — est $%s of premium is OUTSIDE the "
                    "booked record. Carried to the settlement reconciliation.",
                    key, excess, act_qty, exp_qty,
                    "?" if avg is None else f"{avg:.4f}",
                    "?" if ledger[key]["est_unbooked"] is None
                    else f"{ledger[key]['est_unbooked']:.2f}",
                )
        except Exception as exc:  # noqa: BLE001 — bookkeeping must not break recon
            logger.warning("  QTY-LEDGER: could not record mismatch (%s: %s)",
                           type(exc).__name__, exc)

    @staticmethod
    def _actual_position_quantities(
        positions: List[Dict[str, Any]],
    ) -> Dict[Any, int]:
        """Net contract quantity the broker actually shows per conid (F4.4).

        Sums the signed quantities from :meth:`_read_open_positions`.
        IBKR already returns one row per conid; Saxo may return several
        rows for a merged conid — summing handles both.
        """
        actual: Dict[Any, int] = {}
        for p in positions:
            conid = p.get("instrument_id")
            if conid is None:
                continue
            actual[conid] = actual.get(conid, 0) + (p.get("quantity") or 0)
        return actual

    @staticmethod
    def _resolve_vanished_legs(exp_qty: int, act_qty: int, legs: list) -> tuple:
        """Which of the tracked legs at one conid actually vanished (2026-09-15).

        THE PROBLEM THIS SOLVES. IBKR nets every position at a conid into ONE
        number, and with 5pt-wide spreads placed 30 minutes apart, one entry's
        protective LONG routinely lands on another entry's SHORT — same conid,
        opposite signs. Measured on the live seat 2026-09-11:

            strike 7710: E#1 short_call  +  E#5 long_call
            strike 7715: E#1 long_call   +  E#2 short_call

        Those net to ZERO, so `expected` is 0 and the broker shows 0 — fine. But
        when the short is stopped, the broker jumps to +7 while the bot still
        expects 0, and the old code saw "conid maps to 2 tracked legs" and gave
        up with "ambiguous, leaving for manual review". On 2026-09-11 that left a
        real 7-lot position untracked for six hours, firing CRITICAL alerts
        nobody read, while the bot believed it held nothing. An untracked
        position has no stop on it.

        IT WAS NEVER AMBIGUOUS. Each leg contributes a SIGNED quantity, and the
        broker's net is the sum of whatever survived, so the contribution that
        disappeared is exactly ``expected - actual``. Finding which legs vanished
        is a subset-sum over a handful of legs, and in the real case there is
        exactly one answer: net +7 against {short -7, long +7} can only mean the
        short is gone.

        DELIBERATELY REFUSES TO GUESS. Only a UNIQUE solution is acted on. Two
        legs of the same sign and size (two entries short the same strike) admit
        two equally valid answers, and they are NOT interchangeable — each
        entry's credit differs, so booking the wrong one mis-attributes realized
        P&L. Ties fall through to manual review exactly as before. This also
        preserves the old partial-quantity guard for free: a half-closed leg
        produces a delta no subset can sum to, so it too returns unresolved.

        Args:
            exp_qty: signed net quantity the bot expects at this conid.
            act_qty: signed net quantity the broker actually shows.
            legs: ``[(entry, leg_name, contribution), …]`` for this conid.

        Returns:
            ``(resolved, reason)`` — ``resolved`` is the list of
            ``(entry, leg_name)`` that vanished, or ``None`` when unresolved.
        """
        delta = exp_qty - act_qty
        if delta == 0:
            return None, "expected and actual already agree — nothing vanished"
        if not legs:
            return None, "no tracked leg at this conid"
        # Subset-sum. Leg counts here are tiny (4 legs per entry, and only the
        # ones sharing this conid); the cap is a guard against a pathological
        # state file, not an expected path.
        if len(legs) > 12:
            return None, f"{len(legs)} legs is too many to resolve safely"

        matches = []
        for mask in range(1, 1 << len(legs)):
            subset = [legs[i] for i in range(len(legs)) if mask & (1 << i)]
            if sum(c for (_, _, c) in subset) == delta:
                matches.append(subset)
                if len(matches) > 1:
                    # Two explanations fit; stop early, we will not guess.
                    return None, (
                        f"{len(legs)} legs admit multiple explanations for a "
                        f"change of {delta} — refusing to guess which vanished"
                    )
        if not matches:
            return None, (
                f"no combination of the {len(legs)} tracked leg(s) explains a "
                f"change of {delta} (expected {exp_qty}, broker {act_qty}) — "
                f"likely a partial fill"
            )
        return [(e, leg) for (e, leg, _) in matches[0]], "uniquely determined"

    def _handle_position_discrepancies(
        self, discrepant: Dict[Any, tuple]
    ) -> None:
        """Clean up entry state for conids the broker no longer backs (F4.4).

        For each discrepant conid, :meth:`_resolve_vanished_legs` works out
        WHICH tracked leg(s) disappeared — the vanished contribution is exactly
        ``expected - actual``, so this is subset-sum over the legs' signed
        quantities, not guesswork. Every uniquely-determined leg is then passed
        to :meth:`_dispose_vanished_leg`, which clears its ``*_uic`` and, if it
        was a short, marks that side stopped and books its P&L under the L-M3
        guard.

        UPDATED 2026-09-15 — this used to bail out whenever a conid mapped to
        anything other than exactly ONE tracked leg. That is the common case,
        not the exotic one: with 5pt-wide spreads placed 30 minutes apart, one
        entry's protective LONG routinely lands on another entry's SHORT, and
        when the short is stopped the surviving long looks like an unexplained
        position. On 2026-09-11 that left a live 7-lot untracked for six hours.

        STILL REFUSES TO GUESS. Only a unique solution is acted on: two
        same-sign legs of equal size admit two valid answers and are NOT
        interchangeable (their entries' credits differ, so booking the wrong one
        mis-attributes realized P&L). Ties, and partial quantities that no
        subset can explain, still fall through to manual review.
        """
        for conid, (exp_qty, act_qty) in discrepant.items():
            # AUDIT #45: iterate ALL tracked entries (matches the expected set,
            # which is now keyed off daily_state.entries) so a discrepancy on a
            # surviving long leg of a fully short-only-stopped entry can still
            # be resolved instead of falling through to "ambiguous".
            legs = [
                (
                    entry,
                    leg,
                    (-1 if leg.startswith("short") else 1)
                    * (getattr(entry, "contracts", 1) or 1),
                )
                for entry in self.daily_state.entries
                for leg in LEG_NAMES
                if getattr(entry, f"{leg}_uic", None) == conid
            ]
            # Solve which legs vanished instead of giving up whenever more than
            # one leg shares the conid — see _resolve_vanished_legs. The old
            # `len(legs) != 1` bail-out is what left a live 7-lot untracked for
            # six hours on 2026-09-11.
            resolved, reason = self._resolve_vanished_legs(exp_qty, act_qty, legs)
            if resolved is None:
                logger.warning(
                    f"POS-003: conid {conid} maps to {len(legs)} tracked leg(s); "
                    f"{reason} — leaving for manual review"
                )
                continue
            for entry, leg in resolved:
                self._dispose_vanished_leg(entry, leg, conid, act_qty)

    def _dispose_vanished_leg(self, entry, leg: str, conid, act_qty: int) -> None:
        """Clear one tracked leg the broker no longer backs, and book its P&L.

        Split out of :meth:`_handle_position_discrepancies` unchanged (2026-09-15)
        so the same disposal runs whether ONE leg vanished at a conid or one of
        SEVERAL sharing it. Behaviour for the single-leg case is identical; what
        changed is only which legs get here.
        """
        logger.warning(
            f"POS-003: Entry #{entry.entry_number} {leg} (conid {conid}) "
            f"missing on the broker — clearing it and marking it closed"
        )
        setattr(entry, f"{leg}_uic", None)
        if leg in ("short_call", "short_put"):
            side = "call" if leg == "short_call" else "put"
            # L-M3 DOUBLE-BOOK GUARD (2026-09-10). Read the side's PRIOR
            # disposition BEFORE the setattr below marks it stopped — that
            # write would otherwise destroy the very evidence this guard
            # needs. Order matters here; do not hoist the setattr.
            #
            # The old guard tested ONE flag, `{side}_side_pnl_booked_external`,
            # which no other close path sets and which was not even persisted.
            # Any side already closed and booked by ANOTHER path therefore
            # looked unbooked here and got booked a second time.
            prior_stopped = getattr(entry, f"{side}_side_stopped", False)
            prior_close_reason = getattr(entry, "close_reason", "") or ""
            already_booked = (
                getattr(entry, f"{side}_side_pnl_booked_external", False)
                or getattr(entry, f"{side}_side_expired", False)
                or getattr(entry, f"{side}_side_skipped", False)
                or getattr(entry, f"{side}_side_pivot_closed", False)
                # A GENUINE stop booked its P&L at stop time. A Brandon
                # TP/BREACH that closed 0 legs (the 06-04 orphan) set
                # *_side_stopped but booked NOTHING, so it must still be
                # bookable here. This mirrors settlement's own
                # `*_genuine_stop` predicate exactly, so the two paths agree
                # on what "already booked" means instead of each guessing.
                or (prior_stopped and prior_close_reason not in ("TP", "BREACH"))
            )
            setattr(entry, f"{side}_side_stopped", True)
            # L-M3: a short that vanished from the broker (closed externally
            # or while the bot was down) was marked stopped but its close
            # DEBIT was never booked — settlement then treats it as a genuine
            # stop and SKIPS re-booking, so the loss is silently dropped and
            # realized P&L is OVERSTATED. Book the side's realized P&L now
            # from the actual closing execution (closing a short = a BUY) and
            # tag close_reason so settlement leaves it alone. If the close
            # price can't be read, alert for manual review rather than
            # silently dropping it.
            if not already_booked:
                # Hoisted above the lookup (2026-09-10): the contract count
                # is now also a disambiguation hint for which execution
                # actually CLOSED this leg, so it must be known before the
                # call, not just after it.
                contracts = (
                    getattr(entry, "contracts", None)
                    or getattr(self, "contracts_per_entry", 1)
                    or 1
                )
                closed = self._read_closed_position_price(
                    conid, buy_or_sell="Buy",
                    not_before=getattr(entry, "entry_time", None),
                    expect_quantity=contracts,
                )
                close_px_raw = (closed or {}).get("closing_price")
                try:
                    close_px = float(close_px_raw) if close_px_raw is not None else None
                except (TypeError, ValueError):
                    close_px = None
                side_credit = getattr(entry, f"{side}_spread_credit", 0) or 0
                # `contracts` is computed above, before the lookup.
                if close_px is not None and close_px > 0:
                    close_debit = float(close_px) * 100 * contracts
                    realized = side_credit - close_debit
                    self._book_realized_pnl(realized, entry)
                    setattr(entry, f"{side}_side_pnl_booked_external", True)
                    if not getattr(entry, "close_reason", ""):
                        entry.close_reason = "EXTERNAL"
                    logger.warning(
                        f"L-M3: booked external close of E#{entry.entry_number} "
                        f"{side} short — credit ${side_credit:.2f} − debit "
                        f"${close_debit:.2f} = ${realized:.2f} realized"
                    )
                else:
                    # Close price unreadable → leave P&L unbooked but loud in
                    # the log. We do NOT fire a separate alert here: the
                    # reconciliation path already alerts about the vanished
                    # position, so this would only double-notify.
                    logger.critical(
                        f"L-M3: E#{entry.entry_number} {side} short vanished "
                        f"but its close price is unreadable — P&L for this side "
                        f"is UNBOOKED; manual review recommended."
                    )
            else:
                # The guard fired. Log it: a SILENT skip is exactly how the
                # double-book hid for so long — the day still reconciled
                # because the in-process check compares two numbers that
                # descend from the same accumulator. Name which flag stopped
                # it so the next reader does not have to re-derive this.
                logger.info(
                    f"L-M3: E#{entry.entry_number} {side} short already "
                    f"disposed (expired={getattr(entry, f'{side}_side_expired', False)}, "
                    f"skipped={getattr(entry, f'{side}_side_skipped', False)}, "
                    f"pivot={getattr(entry, f'{side}_side_pivot_closed', False)}, "
                    f"booked_external={getattr(entry, f'{side}_side_pnl_booked_external', False)}, "
                    f"prior_stopped={prior_stopped}, close_reason='{prior_close_reason}') "
                    f"— NOT re-booking its P&L."
                )

    @staticmethod
    def _recon_diff_quantities(expected: Dict[Any, int], actual: Dict[Any, int]) -> Dict[Any, tuple]:
        """Conids whose broker net quantity != the SUMMED expected quantity.

        `expected` already sums each entry's contribution per conid (see
        _expected_position_quantities), so a same-conid cross-entry merge
        (e.g. two entries both short the same strike) nets correctly and is
        NOT flagged — only a true mismatch is.
        """
        return {
            conid: (exp_qty, actual.get(conid, 0))
            for conid, exp_qty in expected.items()
            if actual.get(conid, 0) != exp_qty
        }

    @staticmethod
    def _recon_detect_orphans(expected: Dict[Any, int], actual: Dict[Any, int]) -> Dict[Any, int]:
        """Broker positions at conids HYDRA does not track (untracked legs)."""
        return {conid: qty for conid, qty in actual.items() if qty and conid not in expected}

    def _recon_suppress_recent_closes(
        self, orphans: Dict[Any, int], now
    ) -> Dict[Any, int]:
        """Drop orphan conids the bot ITSELF closed within RECON_CLOSE_SETTLE_GRACE_S.

        Those are the bot's own close still lagging out of IBKR's positions feed,
        not an external/crash orphan (2026-06-23: a TP-closed leg lingered 83s,
        outlasting the 30s confirm window → a false CRITICAL on live C). An orphan
        at a conid the bot NEVER closed — or one that PERSISTS past the grace (the
        close didn't actually take) — is kept and still alerts.
        """
        recent = getattr(self, "_recent_close_conids", None) or {}
        if not recent or not orphans:
            return orphans
        kept: Dict[Any, int] = {}
        suppressed = []
        for conid, qty in orphans.items():
            ts = recent.get(conid)
            if ts is not None and (now - ts).total_seconds() <= RECON_CLOSE_SETTLE_GRACE_S:
                suppressed.append(conid)
            else:
                kept[conid] = qty
        if suppressed:
            logger.info(
                "POS-003: suppressed %d orphan(s) at recently-closed conid(s) %s "
                "(the bot's own close still lagging IBKR's positions feed, within "
                "the %ds settle grace)",
                len(suppressed), suppressed, RECON_CLOSE_SETTLE_GRACE_S,
            )
        return kept

    @staticmethod
    def _recon_should_defer(has_findings: bool, is_confirm_pass: bool) -> bool:
        """Confirm-before-alarm gate: defer the FIRST time a discrepancy is seen
        (it is often IBKR's positions endpoint lagging a just-executed close /
        assignment / expiry by ~20-40s); commit only on the confirmation pass."""
        return has_findings and not is_confirm_pass

    def _check_hourly_reconciliation(self):
        """
        POS-003: hourly position reconciliation during market hours.

        OVERRIDE: uses BOT_NAME ("HYDRA") instead of the parent's hardcoded "MEIC".

        IBKR-native conid→quantity model (F4.4): compare the net contract
        quantity HYDRA expects open at each conid (SUMMED across entries, so a
        same-conid cross-entry merge is not a discrepancy) against the broker's
        actual net quantity. See ``docs/migration/F4_POSITION_FLOW_DESIGN.md``.

        Confirm-before-alarm (2026-06-15): IBKR's positions endpoint lags fills
        by ~20-40s, so a reconciliation that races a just-executed close reads
        STALE quantities — and would both fire a false CRITICAL "orphan" / HIGH
        "mismatch" AND let _handle_position_discrepancies mark a still-live leg
        stopped off a stale qty=0. So the FIRST detection only schedules a
        re-check one settle window later (non-blocking, on a later monitoring
        tick); we alert/act ONLY on what still persists — same philosophy as
        MKT-046's stop-confirmation.
        """
        # Path-B dry-run skip (2026-04-27): DRY_* IDs never exist at the broker
        # by design — reconciliation would mark every dry leg as missing.
        if self.dry_run:
            return

        from bots.hydra.base_strategy import is_market_open, RECONCILIATION_INTERVAL_MINUTES

        if not is_market_open():
            return

        RECON_CONFIRM_DELAY_S = 60  # settle window before alerting on a discrepancy
        # (bumped 30→60 on 2026-06-23: IBKR's positions feed lagged a close ~83s;
        # the recent-close suppression below is the targeted fix, this is margin
        # for any OTHER feed lag on the mismatch path).

        now = get_us_market_time()

        # Two triggers: the normal hourly cadence, OR a pending settle-delay
        # confirmation re-check scheduled by a prior discrepancy.
        recheck_at = getattr(self, "_recon_recheck_at", None)
        is_confirm_pass = recheck_at is not None and now >= recheck_at
        if not is_confirm_pass:
            if self._last_reconciliation_time:
                elapsed_minutes = (now - self._last_reconciliation_time).total_seconds() / 60
                if elapsed_minutes < RECONCILIATION_INTERVAL_MINUTES:
                    return
            logger.info("POS-003: Performing hourly position reconciliation")
            self._last_reconciliation_time = now
        else:
            logger.info(
                "POS-003: Settle-delay confirmation re-check (a prior cycle saw a "
                "discrepancy; verifying it isn't IBKR position-feed lag)"
            )
            self._recon_recheck_at = None

        try:
            expected = self._expected_position_quantities()

            actual_positions = self._read_open_positions()
            if not actual_positions:
                # Empty during market hours while we expect open legs is a fetch
                # failure, not a mass close — never alert/act on it (would
                # false-flag every leg as vanished).
                if expected:
                    logger.warning(
                        "POS-003: broker returned no positions but HYDRA "
                        "expects open legs — treating as a fetch failure, "
                        "skipping this cycle"
                    )
                return

            actual = self._actual_position_quantities(actual_positions)
            discrepant = self._recon_diff_quantities(expected, actual)
            orphans = self._recon_suppress_recent_closes(
                self._recon_detect_orphans(expected, actual), now
            )

            # Confirm-before-alarm: defer the first detection one settle window.
            if self._recon_should_defer(bool(discrepant or orphans), is_confirm_pass):
                self._recon_recheck_at = now + timedelta(seconds=RECON_CONFIRM_DELAY_S)
                logger.warning(
                    f"POS-003: {len(discrepant)} mismatch(es) + {len(orphans)} "
                    f"orphan(s) detected — confirming after a {RECON_CONFIRM_DELAY_S}s "
                    f"settle window before alerting (IBKR position-feed lag guard)"
                )
                self._save_state_to_disk()
                return

            if not discrepant:
                # Re-arm: a mismatch that CLEARS and later returns is new.
                self._mismatch_alert_latch = None

            if is_confirm_pass and not discrepant and not orphans:
                logger.info(
                    "POS-003: prior discrepancy self-resolved after the settle "
                    "delay (IBKR position-feed lag) — no alert"
                )

            if discrepant:
                logger.warning(
                    f"POS-003: {len(discrepant)} conid(s) mismatch the broker's quantity"
                )
                for conid, (exp_qty, act_qty) in discrepant.items():
                    logger.warning(
                        f"  conid {conid}: expected {exp_qty}, broker shows {act_qty}"
                    )
                    # RAW ROWS (2026-10-13). `_actual_position_quantities` SUMS
                    # signed quantities per conid on the stated assumption that
                    # "IBKR already returns one row per conid". If that is ever
                    # false, a duplicate row reads as a doubled position and
                    # this alert is a false alarm — and the aggregate number
                    # alone cannot tell the two apart.
                    #
                    # That ambiguity blocked a real investigation: on 2026-10-12
                    # the live seat logged "expected 7, broker shows 14" after a
                    # transport-failure orphan, and it could not be settled
                    # afterwards, because IBKR's own realized figure for that
                    # conid (+$6.51) matched SEVEN contracts' round-trip while
                    # the position read said fourteen. One row of 14 means the
                    # position was real; two rows of 7 mean we double-counted.
                    # `/iserver/account/trades` returns zero rows on this paper
                    # account, so the raw rows are the only evidence available
                    # and they exist only at this moment.
                    try:
                        raw = [p for p in actual_positions
                               if p.get("instrument_id") == conid]
                        logger.warning(
                            "    POS-003-RAW conid %s: %d row(s) from the broker "
                            "-> %s", conid, len(raw),
                            [{"quantity": p.get("quantity"),
                              "side": p.get("side"),
                              "right": p.get("right"),
                              "strike": p.get("strike"),
                              "raw": p.get("raw")} for p in raw])
                    except Exception as _raw_exc:
                        logger.warning(
                            "    POS-003-RAW conid %s: could not dump rows "
                            "(%s: %s)", conid, type(_raw_exc).__name__, _raw_exc)
                # QTY-LEDGER (2026-11-14): carry the mismatch into the P&L
                # record, costed.
                #
                # POS-003 already DETECTS an over-fill reliably — on 2026-11-13
                # it read conid 935332834 at 9 against an expected 7 at 14:32,
                # the only check that ever saw the truth. But detection stopped
                # at "manual review": nothing priced the surplus, so the 2 extra
                # long calls (~$127 of premium, paid and expired worthless) sat
                # outside the books and the day still reported +$866.90.
                #
                # Why not compare quantities at settlement instead: by then every
                # leg reads q=0.0 (post-expiry), so the surplus is unobservable
                # there. The intraday reading is the ONLY place the number exists,
                # which is why it has to be captured when seen.
                # Defensive at the CALL SITE, not only inside the method.
                # `_record_qty_mismatch` guards its own body, but resolving
                # `self._record_qty_mismatch` can itself raise AttributeError on
                # a partially-built object — and that fires OUTSIDE the method's
                # try, taking the POS-003 alert and the discrepancy resolution
                # down with it. Four existing dedup tests caught exactly that:
                # send_alert.call_count went 1 -> 0. Bookkeeping beside a safety
                # check must not be able to break it, which is what this method
                # claims; this makes the claim true.
                try:
                    self._record_qty_mismatch(discrepant, actual_positions, now)
                except Exception as _ql_exc:  # noqa: BLE001
                    logger.warning("  QTY-LEDGER: recorder unavailable (%s: %s)",
                                   type(_ql_exc).__name__, _ql_exc)
                # De-dup the ALERT only — see _recon_latch_key. A mismatch that
                # `_handle_position_discrepancies` cannot resolve ("STILL REFUSES
                # TO GUESS" — ties and unexplainable quantities go to manual
                # review) persists, and would otherwise re-alert every hour.
                mismatch_key = self._recon_latch_key(
                    ((str(c), int(e), int(a)) for c, (e, a) in discrepant.items()), now
                )
                if getattr(self, "_mismatch_alert_latch", None) == mismatch_key:
                    logger.info(
                        "POS-003: mismatch set unchanged since today's alert — "
                        "suppressing a duplicate (de-dup; every detection is "
                        "still logged above, and resolution is still attempted)."
                    )
                else:
                    try:
                        self.alert_service.send_alert(
                            alert_type=AlertType.CRITICAL_INTERVENTION,
                            title="Position Mismatch Detected",
                            message=(
                                f"{len(discrepant)} {self.BOT_NAME} conid(s) mismatch the "
                                f"broker's position quantity. Manual intervention suspected."
                            ),
                            priority=AlertPriority.HIGH,
                            details={
                                "discrepancies": {
                                    str(c): {"expected": e, "actual": a}
                                    for c, (e, a) in discrepant.items()
                                }
                            },
                            contracts=self.contracts_per_entry,
                        )
                        # Latch only a DELIVERED alert.
                        self._mismatch_alert_latch = mismatch_key
                    except Exception as exc:
                        logger.error(
                            f"POS-003 mismatch alert send failed: {describe_exception(exc)}")
                # UNCONDITIONAL: resolution must be attempted every cycle. The
                # latch suppresses the notification, never the recovery.
                self._handle_position_discrepancies(discrepant)

            # I-M4 orphan sweep (alerts on untracked broker positions).
            n_orphans = self._reconcile_orphan_sweep(expected, actual)

            # Persist state after reconciliation
            self._save_state_to_disk()

            logger.info(
                f"POS-003: Reconciliation complete — {len(expected)} conid(s) "
                f"expected, {len(discrepant)} mismatched, {n_orphans} orphan(s)"
            )

        except Exception as e:
            logger.error(f"POS-003: Reconciliation failed: {e}")

    # ── POS-003 persisting-condition alert de-dup (2026-10-20) ──────────────
    # BOTH reconciliation alerts describe a condition that persists until a
    # HUMAN acts: `_handle_position_discrepancies` "still refuses to guess" and
    # falls ties / unexplainable quantities through to manual review, and an
    # orphan is deliberately never auto-closed. The sweep re-evaluates hourly,
    # so without a latch an unresolved condition re-alerts every hour forever.
    # On 2026-10-19 one orphan sent four identical CRITICALs (12:32-15:32 ET).
    #
    # ⚠️ The shared anti-spam gate CANNOT catch this shape. Its CRITICAL
    # content-dedup window is 300s against a RECONCILIATION_INTERVAL_MINUTES of
    # 60 — hourly repeats always land outside the window. De-dup for anything
    # on a slow loop therefore has to happen HERE, at the source.
    #
    # Contrast `_NEVER_RATE_LIMIT`'s principle, which this deliberately mirrors:
    # a DISCRETE COMPLETED ACTION with money attached (a stop, a failed order)
    # must never be collapsed, because each occurrence is a different real event.
    # A PERSISTING CONDITION may be, because the next alert carries the same
    # news. These two are persisting conditions.
    def _recon_latch_key(self, signature, now) -> tuple:
        """Build the (trading-day, signature) key for a persisting-condition latch.

        Keyed on the day so a condition still unresolved tomorrow resurfaces
        once tomorrow, rather than never. Keyed on the signature so a genuinely
        changed condition (new conid, changed quantity) alerts immediately.
        """
        return (now.strftime("%Y-%m-%d"), frozenset(signature))

    def _reconcile_orphan_sweep(self, expected: Dict[Any, int], actual: Dict[Any, int]) -> int:
        """I-M4: detect + alert on ORPHAN broker positions (untracked conids).

        The hourly discrepancy check iterates only EXPECTED conids, so a broker
        position at a conid HYDRA does NOT track — an orphan from a hard crash
        after a leg filled but before the post-loop state save — is invisible to
        it ("reconciled by nothing"). An untracked live short can ride to max
        loss. We raise a CRITICAL alert but do NOT auto-flatten: a conid we don't
        recognize could be a legitimate manual position, so manual review is the
        safe action (same philosophy as the ambiguous-discrepancy path). Called
        from the hourly reconciliation, which also runs on the FIRST tick after
        startup (the hourly gate is skipped when _last_reconciliation_time was
        None) — so this doubles as a post-crash startup sweep. Returns the count.
        """
        now = get_us_market_time()
        orphans = self._recon_suppress_recent_closes(
            self._recon_detect_orphans(expected, actual), now
        )
        if not orphans:
            # Re-arm: an orphan that CLEARS and later returns is new information.
            self._orphan_alert_latch = None
            return 0
        detail = ", ".join(
            f"conid {c} qty {q} ({'SHORT' if q < 0 else 'LONG'})"
            for c, q in orphans.items()
        )
        # The LOG is unconditional — it is the forensic trail that reconstructed
        # the 2026-10-19 incident, and it must not get thinner. Only the ALERT
        # is de-duplicated below.
        logger.critical(
            f"POS-003/I-M4: {len(orphans)} ORPHAN broker position(s) at "
            f"untracked conid(s) — {detail}. Possible crash-orphaned leg; "
            f"NOT auto-closing (could be a manual position). MANUAL REVIEW."
        )
        # I-M4 alert de-dup — see _recon_latch_key. The 2026-10-19 orphan
        # (conid 929372783, +1 LONG, from the A2 over-close fixed in 460ae3f3)
        # sent four identical CRITICALs; CRITICAL is the ONLY tier that emails.
        latch_key = self._recon_latch_key(
            ((str(c), int(q)) for c, q in orphans.items()), now
        )
        if getattr(self, "_orphan_alert_latch", None) == latch_key:
            logger.info(
                "POS-003/I-M4: orphan set unchanged since today's alert — "
                "suppressing a duplicate CRITICAL (de-dup; the log line above "
                "still records every detection)."
            )
            return len(orphans)
        try:
            self.alert_service.send_alert(
                alert_type=AlertType.CRITICAL_INTERVENTION,
                title="Orphan position — untracked broker leg",
                message=(
                    f"{len(orphans)} {self.BOT_NAME} broker position(s) at conid(s) "
                    f"HYDRA does not track ({detail}). Likely a crash-orphaned leg; "
                    f"manual review / flatten recommended."
                ),
                priority=AlertPriority.CRITICAL,
                details={"orphans": {str(c): q for c, q in orphans.items()}},
                contracts=getattr(self, "contracts_per_entry", 1),
            )
            # Latch only AFTER a successful send, so a failed delivery re-alerts
            # on the next sweep instead of being silently swallowed by the latch.
            self._orphan_alert_latch = latch_key
        except Exception as exc:
            logger.error(f"orphan-sweep alert send failed: {describe_exception(exc)}")
        return len(orphans)

    def _read_open_positions_for_new_day_reset(self) -> List[Dict[str, Any]]:
        """STATE-004: bounded retry around the overnight-position broker read.

        A single failed read here used to halt the bot PERMANENTLY (see
        STATE004_MAX_ATTEMPTS's module-level comment) — including on a
        routine, self-healing broker reconnect blip. Retry up to
        STATE004_MAX_ATTEMPTS times, STATE004_RETRY_DELAY_S apart, logging
        each intermediate failure at WARNING. On final exhaustion, let the
        exception propagate to the caller's except block unchanged (still
        logs CRITICAL, alerts, and latches the halt — that part is correct
        and stays; only the missing retry budget was the bug).
        """
        last_exc: Optional[Exception] = None
        for attempt in range(1, STATE004_MAX_ATTEMPTS + 1):
            try:
                return self._read_open_positions(strict=True)
            except Exception as e:
                last_exc = e
                if attempt < STATE004_MAX_ATTEMPTS:
                    logger.warning(
                        f"STATE-004: overnight-position read failed (attempt "
                        f"{attempt}/{STATE004_MAX_ATTEMPTS}): {e} — retrying "
                        f"in {STATE004_RETRY_DELAY_S}s"
                    )
                    time.sleep(STATE004_RETRY_DELAY_S)
        raise last_exc

    def _run_overnight_position_check(self) -> str:
        """
        STATE-004 core: ask the broker whether any option position survived
        overnight, and act on the answer.

        Returns one of the three ``OVERNIGHT_CHECK_*`` outcome constants:

        * ``OVERNIGHT_CHECK_CLEAN`` — the broker confirms nothing is open.
          Stale registry entries are swept, ``_overnight_check_date`` is
          stamped with today's ET date and persisted, so the check is not
          repeated for the rest of the ET day.
        * ``OVERNIGHT_CHECK_POSITIONS`` — a genuine overnight position was
          confirmed TWICE (confirm-before-alarm). The CRITICAL alert is sent
          and ``_critical_intervention_required`` is latched HERE, exactly as
          the historical in-line code did.
        * ``OVERNIGHT_CHECK_READ_FAILED`` — the broker read exhausted
          ``STATE004_MAX_ATTEMPTS``. Nothing is alerted and nothing is latched
          here; the exception is stashed on ``_overnight_check_read_error`` and
          the CALLER decides what it means. The date is deliberately NOT
          stamped, so the check stays owed and can be retried.

        Extracted from ``_reset_for_new_day`` (2026-09-06) so the identical
        check can also run from the pre-market hook — see
        ``run_overnight_check_if_owed``. The two callers differ ONLY in how
        they treat READ_FAILED:

        * the midnight reset keeps its historical "halt conservatively"
          behaviour, because the statements right after it WIPE ``daily_state``
          — a failed read there must never be mistaken for "all settled";
        * the pre-market hook must NOT halt over a transient portfolio-family
          outage. A green broker ``/health`` only proves the *session* family is
          up; ``get_positions`` runs on the independent *portfolio* family with
          its own circuit breaker, and that breaker is shared by all 7 strategy
          processes through the one broker. Halting the live seat there would
          stop entries AND stop monitoring for the session, on a flat account,
          clearable only by another restart.
        """
        # P7-audit M7: the prior Saxo design gated this on
        # `self.registry.get_positions(self.BOT_NAME)` as a fast cache hit
        # before round-tripping to the broker. On IBKR the Position
        # Registry is vestigial — IBKR has no per-leg position IDs, so
        # F4 reconciliation keys on `(conid, quantity)` and the registry
        # is always empty. That meant the entire STATE-004 trigger never
        # fired on IBKR.
        #
        # Fix: ask the broker directly. ``_read_open_positions(strict=True)``
        # raises on a fetch failure so a broker outage is never silently
        # mistaken for "all settled".
        #
        # Any stale registry entries (left over from a prior write that
        # didn't unregister cleanly) get cleaned up too — harmless on
        # IBKR but keeps the registry tidy if a multi-bot future
        # resurrects it.
        self._overnight_check_read_error = None
        try:
            open_positions = self._read_open_positions_for_new_day_reset()
        except Exception as e:
            # Report-only. The caller owns the alert/halt decision because the
            # right answer differs by call site (see the class docstring above).
            self._overnight_check_read_error = e
            return OVERNIGHT_CHECK_READ_FAILED

        if open_positions:
            # Confirm-before-alarm (same pattern as _recon_recheck_at):
            # a non-empty read can itself be a transitional/misleading
            # snapshot during a reconnect blip rather than a genuine
            # overnight position. Re-check once before declaring an
            # emergency — only latch if the SECOND read still shows it.
            logger.warning(
                f"STATE-004: {len(open_positions)} position(s) found open — "
                f"re-checking once in {STATE004_RETRY_DELAY_S}s before "
                f"declaring an overnight-position emergency"
            )
            time.sleep(STATE004_RETRY_DELAY_S)
            try:
                open_positions = self._read_open_positions(strict=True)
            except Exception as recheck_exc:
                # Treat a failed re-check itself as the broker-outage path,
                # not a confirmed overnight position — fall through with
                # the ORIGINAL (possibly stale) open_positions so a genuine
                # emergency still isn't silently dropped, but don't compound
                # a transient failure into two different alert types.
                # Audit finding (2026-08-31): this used to be a bare `pass`
                # with zero log trace — an operator seeing the CRITICAL
                # alert below had no way to tell "confirmed twice" from
                # "confirmed once, then the re-check itself broke."
                logger.warning(
                    f"STATE-004: confirm-before-alarm re-check itself failed "
                    f"({recheck_exc}) — proceeding on the ORIGINAL read, not "
                    f"re-confirmed"
                )

        if open_positions:
            # Genuine overnight 0DTE — 0DTE options always settle same day,
            # so anything still open at the new-day reset is a real
            # problem requiring manual intervention.
            open_conids = sorted(
                {p.get("instrument_id") for p in open_positions},
                key=lambda c: (c is None, c),
            )
            error_msg = (
                f"CRITICAL: {len(open_positions)} {self.BOT_NAME} option "
                f"position(s) still open on the broker overnight! "
                f"0DTE should expire same day. Conids: {open_conids}"
            )
            logger.critical(error_msg)
            self.alert_service.send_alert(
                alert_type=AlertType.CRITICAL_INTERVENTION,
                title=f"{self.BOT_NAME} Overnight Position Detected!",
                message=error_msg,
                priority=AlertPriority.CRITICAL,
                details={"conids": open_conids},
                contracts=self.contracts_per_entry,
            )
            self._critical_intervention_required = True
            self._critical_intervention_reason = (
                "Overnight 0DTE positions detected - investigate immediately"
            )
            self._save_state_to_disk()
            return OVERNIGHT_CHECK_POSITIONS

        # Broker shows nothing open — clean up any stale registry entries
        # (vestigial on IBKR; defensive for the multi-bot legacy code path).
        try:
            stale_position_ids = self.registry.get_positions(self.BOT_NAME)
        except Exception as e:
            logger.error(
                f"Registry error reading positions at new-day reset: {e}"
            )
            stale_position_ids = set()
        if stale_position_ids:
            logger.info(
                f"Cleaning {len(stale_position_ids)} stale registry "
                f"id(s) at new-day reset (broker confirms 0 open)"
            )
            for pos_id in stale_position_ids:
                try:
                    self.registry.unregister(pos_id)
                except Exception as e:
                    logger.error(
                        f"Registry error unregistering stale {pos_id}: {e}"
                    )

        # Clean: stamp the date so the pre-market hook knows the check is
        # satisfied for today, and PERSIST it immediately. The stamp is only
        # written on this path — a halt or a read failure deliberately leaves
        # the check owed so it is re-derived rather than assumed done.
        self._overnight_check_date = get_us_market_time().strftime("%Y-%m-%d")
        try:
            self._save_state_to_disk()
        except Exception as e:
            # Memory-only stamp is still correct for this process; it just
            # won't survive a restart, which re-runs the (clean) check.
            logger.warning(
                f"STATE-004: could not persist overnight_check_date ({e}) — "
                f"stamp is in-memory only for this process"
            )
        return OVERNIGHT_CHECK_CLEAN

    def run_overnight_check_if_owed(self) -> str:
        """
        Pre-market entry point for the STATE-004 overnight-position check.

        Closes the "restart gap": ``_reset_for_new_day`` — which is where
        STATE-004 historically lived — only fires when a process observes the
        ET date CHANGE under it. On a day where no process survived across ET
        midnight (VM reboot, crash storm, a deploy straddling midnight), every
        process starts with ``last_day``/``daily_state.date`` already stamped to
        today, the reset never runs, and the overnight check is silently
        skipped for that day.

        Called from ``main.py``'s market-closed branch under a hard
        ``now_et < 09:30 ET`` guard. That window matters: this check reads the
        WHOLE account (``_read_open_positions`` has no symbol or variant
        filter), so it must only ever run at a moment when NO variant can
        legitimately be holding a position. Pre-market satisfies that by
        construction — the earliest configured entry across the whole fleet is
        09:45 (variant B). The same market-closed branch also runs at 16:30
        while 0DTE legs are still legitimately open, which is exactly why the
        caller's guard is "before the open", not merely "market closed".

        **Invariant for future variants:** if any variant is ever configured to
        enter before 09:30 ET, this hook must move earlier (or gain a
        per-variant scope) — otherwise it would read that variant's legitimate
        position as an overnight emergency.

        Returns an ``OVERNIGHT_CHECK_*`` constant (including
        ``OVERNIGHT_CHECK_ALREADY_DONE`` / ``OVERNIGHT_CHECK_SKIPPED_HALTED``
        for the two no-op paths) so the caller and the tests can assert on what
        actually happened.
        """
        today = get_us_market_time().strftime("%Y-%m-%d")
        if getattr(self, "_overnight_check_date", None) == today:
            return OVERNIGHT_CHECK_ALREADY_DONE

        if getattr(self, "_critical_intervention_required", False):
            # Already halted for some other reason — running the check would
            # only stack a second alert on an operator who is already paged.
            return OVERNIGHT_CHECK_SKIPPED_HALTED

        outcome = self._run_overnight_position_check()

        if outcome == OVERNIGHT_CHECK_READ_FAILED:
            err = getattr(self, "_overnight_check_read_error", None)
            msg = (
                f"{self.BOT_NAME} pre-market overnight-position check could "
                f"not reach the broker after {STATE004_MAX_ATTEMPTS} attempts "
                f"({err}). The check is left OWED and retries on the next "
                f"loop while still pre-market. NOT halting: this is a read "
                f"failure on a pre-market (flat) account, not a confirmed "
                f"position."
            )
            logger.warning(msg)
            try:
                self.alert_service.send_alert(
                    alert_type=AlertType.DATA_QUALITY,
                    title=f"{self.BOT_NAME} Pre-Market Overnight Check Deferred",
                    message=msg,
                    priority=AlertPriority.MEDIUM,
                    details={
                        "error": str(err),
                        "attempts": STATE004_MAX_ATTEMPTS,
                    },
                )
            except Exception as alert_exc:
                logger.warning(
                    f"STATE-004: deferred-check alert failed to send "
                    f"({alert_exc}) — the WARNING above is the record"
                )
        elif outcome == OVERNIGHT_CHECK_CLEAN:
            logger.info(
                f"STATE-004 pre-market check: broker confirms 0 open "
                f"position(s) for {self.BOT_NAME} — overnight check satisfied "
                f"for {today} (restart-gap backstop)."
            )

        return outcome

    def _reset_for_new_day(self):
        """
        Reset state for a new trading day.

        OVERRIDE: Uses BOT_NAME ("HYDRA") instead of hardcoded "MEIC" in parent class.
        """
        from bots.hydra.base_strategy import MEICDailyState

        logger.info("Resetting for new trading day")

        # v20: start the day's swallowed-exception tallies clean. Reset HERE and
        # not after the settlement flush, because settlement can run more than
        # once (a post-close restart re-runs the sweep) — INSERT OR REPLACE then
        # rewrites the same larger counts correctly, whereas resetting at flush
        # time would make the second write silently shrink them.
        try:
            _swallow.reset()
        except Exception:  # noqa: BLE001
            pass

        # Per-day alert dedup: clear the emergency-close once-per-conid set so a
        # fresh day starts clean (conids differ day-to-day, so this is hygiene
        # against unbounded growth, not correctness). See
        # base_strategy._emergency_close_alert_once.
        if hasattr(self, "_emergency_close_alerted"):
            self._emergency_close_alerted.clear()

        # `cascade_gap_seconds` measures how closely stops CASCADE — one stop
        # triggering the next within seconds. Carrying `_last_stop_time` across
        # the daily rollover made the first stop of each day report the gap to
        # YESTERDAY's last stop, which is overnight time, not a cascade.
        #
        # Measured 2026-11-02 on the live seat: of 9 recorded gaps, the max was
        # 86,433s — 24h 0m 33s — and 2 of 9 exceeded an hour. A column whose
        # largest value is "one day" is not measuring what it is named after,
        # and it nearly supported a wrong conclusion about stop-close slippage
        # during the 2026-11-02 exit-path investigation.
        self._last_stop_time = None

        # DATA-002: a new session starts with a clean feed-health verdict.
        # Kept OUT of `_refresh_market_data_health` deliberately — that one
        # does not clear outside the session, so after the close an operator
        # can still see that the day ran degraded.
        # QTY-LEDGER is day-scoped: a surplus is attributed to the session
        # that created it, and carrying it over would double-count it against
        # tomorrow's reconciliation.
        self._qty_mismatch_ledger = {}
        self._md_degraded_reason = None
        self._md_degraded_since = None
        self._md_alert_episode = None

        # POS-003: a fresh day starts with no recently-closed conids (conids differ
        # day-to-day; this also bounds the dict's growth).
        self._recent_close_conids = {}

        # STATE-004: Check for overnight 0DTE positions (should NEVER happen).
        #
        # The check body now lives in _run_overnight_position_check() so the
        # pre-market hook in main.py can run the IDENTICAL logic on a day where
        # no process survived across ET midnight (the "restart gap" — see
        # run_overnight_check_if_owed). Behaviour on THIS path is unchanged
        # from the historical in-line version, including halting on a failed
        # broker read.
        outcome = self._run_overnight_position_check()

        if outcome == OVERNIGHT_CHECK_READ_FAILED:
            # Historical behaviour, deliberately preserved: at the new-day
            # reset a failed read must NOT be mistaken for "all settled",
            # because the statements below WIPE daily_state. Halt for safety.
            # (The pre-market hook treats the same outcome differently — there
            # the account is flat and halting would be a pure false positive.)
            err = getattr(self, "_overnight_check_read_error", None)
            error_msg = (
                f"CRITICAL: broker overnight-position check failed at "
                f"new-day reset after {STATE004_MAX_ATTEMPTS} attempts "
                f"({err}) — halting for safety"
            )
            logger.critical(error_msg)
            self.alert_service.send_alert(
                alert_type=AlertType.CRITICAL_INTERVENTION,
                title=f"{self.BOT_NAME} Overnight Position Check Failed!",
                message=error_msg,
                priority=AlertPriority.CRITICAL,
                details={"error": str(err), "attempts": STATE004_MAX_ATTEMPTS},
                contracts=self.contracts_per_entry,
            )
            self._critical_intervention_required = True
            self._critical_intervention_reason = (
                f"Overnight position verification failed: {err}"
            )
            self._save_state_to_disk()
            return

        if outcome == OVERNIGHT_CHECK_POSITIONS:
            # The CRITICAL alert and the intervention latch already fired
            # inside the check itself.
            return  # Don't reset state, need to handle existing positions

        self.daily_state = MEICDailyState()
        self.daily_state.date = get_us_market_time().strftime("%Y-%m-%d")

        self._next_entry_index = 0
        self._daily_summary_sent = False
        self._circuit_breaker_open = False
        self._consecutive_failures = 0
        self._api_results_window.clear()
        self._early_close_triggered = False  # MKT-018: Reset early close
        self._eod_flatten_done = False  # MKT-047: Reset EOD safety-flatten latch
        self._eod_recheck_failed_at = {}  # MKT-047-RECHECK: reset failed-close cooldowns
        self._eod_recheck_next_start_idx = 0  # MKT-047-RECHECK: reset round-robin pointer
        self._roc_gate_triggered = False  # MKT-021: Reset ROC gate
        self._vix_gate_resolved = False  # MKT-034: Reset VIX gate
        self._vix_gate_start_slot = 0
        if self.vix_gate_enabled:
            self.entry_times = list(ALL_ENTRY_SLOTS[:5])  # MKT-034: Reset to default schedule
        else:
            # Non-MKT-034: Re-parse entry times from config for new day
            self._parse_entry_times()
        # Re-apply early close filter for new day (both paths)
        if is_early_close_day():
            early_cutoff = dt_time(12, 30)
            first_entry = self.entry_times[0] if self.entry_times else dt_time(10, 15)
            self.entry_times = [t for t in self.entry_times if t < early_cutoff]
            if not self.entry_times:
                self.entry_times = [first_entry]
            logger.info(f"HYDRA early close day schedule: {[t.strftime('%H:%M:%S') for t in self.entry_times]}")
        self._early_close_time = None
        self._early_close_pnl = None
        self._pnl_history = []  # Reset dashboard P&L curve for new day

        # P3: Reset intraday market data tracking
        self.market_data.reset_daily_tracking()

        # P2: Clear WebSocket price cache
        self._ws_price_cache.clear()

        # Reset reconciliation timer
        self._last_reconciliation_time = None
        # I-M4: re-arm the orphan alert so a persistent orphan is surfaced once
        # per day rather than once ever (the latch key also carries the date, so
        # this is a second, explicit mechanism — not the only one).
        self._orphan_alert_latch = None
        self._mismatch_alert_latch = None
        # Confirm-before-alarm: when set, a settle-delay reconciliation re-check
        # is pending (a prior cycle saw a discrepancy that may be IBKR feed lag).
        self._recon_recheck_at = None

        # POS-004: Reset settlement reconciliation flag for new day
        self._settlement_reconciliation_complete = False
        # Reset the strict-read failure tracking so a prior day's blocked
        # settlement doesn't suppress today's CRITICAL alert (fix #6).
        self._settlement_strict_read_failures = 0
        self._settlement_halt_alerted = False

        # Skip weekdays: if today is a skip day, go straight to DAILY_COMPLETE
        today_dow = get_us_market_time().weekday()
        if today_dow in self.skip_weekdays:
            day_names = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri"}
            logger.info(f"Skip weekday: {day_names.get(today_dow, str(today_dow))} — no trading today")
            self.state = MEICState.DAILY_COMPLETE
        else:
            self.state = MEICState.IDLE

        # VIX regime: reset applied flag so it re-applies with today's VIX
        self._vix_regime_applied = False

        # Save clean state to disk
        self._save_state_to_disk()

    def _effective_total_entry_count(self) -> int:
        """Return the effective number of entry slots for today.

        Use this in USER-FACING displays (logs, heartbeats, Telegram responses)
        instead of raw `len(self.entry_times)`, which returns the CANONICAL
        schedule (4 slots including E#1 @ 10:15 which is always dropped by
        the VIX regime max_entries cap).

        Semantics:
        - AFTER VIX regime is applied (_vix_regime_applied == True):
          self.entry_times is already truncated → return its length.
        - BEFORE VIX regime is applied (pre-market, VIX unknown):
          estimate by taking max(vix_regime.max_entries) as the most common
          base cap, plus the conditional slot count. For the current live
          config [2, 2, 2, 1] + 1 conditional = 3 effective entries.
          This matches the user's mental model: "the bot fires up to 3
          entries today" (not 4, which includes the always-dropped E#1).

        Rationale: users don't care about the pre-VIX-regime canonical
        schedule — they see 3 entries fire (or attempt) each day. The
        worst case (VIX >= 28, regime 3 with cap=1) is 1 base + 1
        conditional = 2, but max is the conservative display default.
        """
        if getattr(self, "_vix_regime_applied", False):
            return len(self.entry_times)
        # Pre-regime: estimate using max cap across all configured regimes
        caps = getattr(self, "vix_regime_max_entries", None) or []
        valid_caps = [c for c in caps if isinstance(c, int) and c > 0]
        if valid_caps:
            base_effective = max(valid_caps)
        else:
            base_effective = getattr(self, "_base_entry_count", 0) or len(self.entry_times)
        conditional_count = len(getattr(self, "_conditional_entry_times", []) or [])
        return base_effective + conditional_count

    def _apply_vix_regime_overrides(self):
        """Apply VIX regime parameter overrides based on current VIX level."""
        if not self.vix_regime_enabled or self._vix_regime_applied:
            return
        if self.current_vix <= 0:
            return  # VIX not available yet

        vix = self.current_vix
        # Determine regime bin
        regime = len(self.vix_regime_breakpoints)  # default: above all breakpoints
        for i, bp in enumerate(self.vix_regime_breakpoints):
            if vix < bp:
                regime = i
                break

        # Apply max_entries cap — keeps LATEST entries (drops earliest)
        # Data (Feb-Apr 2026): E#1 (10:15) has worst performance at 22% WR,
        # E#3 (11:15) has best at 42% WR. Dropping from front preserves best slot.
        max_entries = self.vix_regime_max_entries
        if regime < len(max_entries) and max_entries[regime] is not None:
            cap = max_entries[regime]
            if self._base_entry_count > cap:
                # Truncate base entries, keep conditional entries
                # Keep LAST `cap` base times (drops earlier entries which underperform)
                old_base_count = self._base_entry_count
                base_times = self.entry_times[:self._base_entry_count]
                cond_times = self.entry_times[self._base_entry_count:]
                self.entry_times = base_times[-cap:] + cond_times
                self._base_entry_count = cap
                # FIX 2026-04-21: Mid-day restart bug — if TIME-002 already
                # advanced `_next_entry_index` past a dropped slot (e.g., the
                # 10:15 canonical slot when the bot restarts at 10:31 ET),
                # the index now over-counts by `dropped_count` after truncation
                # and would skip the remaining base entries. Decrement to
                # re-point at the correct slot in the new (shorter) entry_times.
                # Before fix: bot restarted at 10:31 with next_entry_index=1,
                # TIME-002 leaves it at 1 (10:45 not yet past), VIX regime truncates
                # [10:15, 10:45, 11:15, 14:00] → [10:45, 11:15, 14:00], index=1
                # now points to 11:15 → misses 10:45 entry entirely.
                dropped_count = old_base_count - cap
                if dropped_count > 0 and self._next_entry_index > 0:
                    new_idx = max(0, self._next_entry_index - dropped_count)
                    if new_idx != self._next_entry_index:
                        logger.info(
                            f"VIX regime: adjusted _next_entry_index "
                            f"{self._next_entry_index} → {new_idx} "
                            f"(dropped {dropped_count} base entries from front)"
                        )
                        # AUDIT #70: TIME-002 (_skip_missed_entries) runs on the
                        # FULL pre-truncation schedule before the VIX regime
                        # applies, so on a mid-day restart it counted each slot
                        # it advanced past as a "skipped" entry. The slots it
                        # advanced through are the same `dropped`-front slots the
                        # truncation removes here — they were not real skips (the
                        # restart re-points at the correct, still-pending slot, and
                        # in the filled-slot case the entry was already placed).
                        # Roll back exactly the over-count so entries_skipped is
                        # not inflated for an already-filled / re-pointed slot.
                        spurious_skips = self._next_entry_index - new_idx
                        if spurious_skips > 0 and self.daily_state.entries_skipped > 0:
                            rollback = min(spurious_skips, self.daily_state.entries_skipped)
                            self.daily_state.entries_skipped -= rollback
                            logger.info(
                                f"VIX regime: rolled back {rollback} spurious "
                                f"entries_skipped over-counted by TIME-002 on the "
                                f"pre-truncation schedule"
                            )
                        self._next_entry_index = new_idx
                logger.info(f"VIX regime: VIX={vix:.1f}, regime={regime}, capped to {cap} base entries (dropped earliest)")

        # Apply stop buffer overrides (config values are per-contract dollars, multiply by 100)
        psb = self.vix_regime_put_stop_buffer
        if regime < len(psb) and psb[regime] is not None:
            old = self.put_stop_buffer
            self.put_stop_buffer = psb[regime] * 100
            logger.info(f"VIX regime: put_stop_buffer ${old/100:.2f} → ${self.put_stop_buffer/100:.2f}")
        csb = self.vix_regime_call_stop_buffer
        if regime < len(csb) and csb[regime] is not None:
            old = self.call_stop_buffer
            self.call_stop_buffer = csb[regime] * 100
            logger.info(f"VIX regime: call_stop_buffer ${old/100:.2f} → ${self.call_stop_buffer/100:.2f}")

        # Apply credit gate overrides (config values are per-contract dollars, multiply by 100)
        mcc = self.vix_regime_min_call_credit
        if regime < len(mcc) and mcc[regime] is not None:
            old = self.min_viable_credit_per_side
            self.min_viable_credit_per_side = mcc[regime] * 100
            # AUDIT #62: clamp to a positive credit (1 cent). For a sub-$0.10
            # regime min credit, "min - $0.10" goes 0/negative and the credit
            # gate would then accept a net-DEBIT spread as a "viable credit".
            self.call_credit_floor = max(1, self.min_viable_credit_per_side - 10)
            logger.info(f"VIX regime: min_call_credit ${old/100:.2f} → ${self.min_viable_credit_per_side/100:.2f} (floor ${self.call_credit_floor/100:.2f})")
        mpc = self.vix_regime_min_put_credit
        if regime < len(mpc) and mpc[regime] is not None:
            old = self.min_viable_credit_put_side
            self.min_viable_credit_put_side = mpc[regime] * 100
            # AUDIT #62: clamp to a positive credit (see call side above).
            self.put_credit_floor = max(1, self.min_viable_credit_put_side - 10)
            logger.info(f"VIX regime: min_put_credit ${old/100:.2f} → ${self.min_viable_credit_put_side/100:.2f} (floor ${self.put_credit_floor/100:.2f})")

        self._vix_regime_applied = True
        logger.info(f"VIX regime applied: VIX={vix:.1f}, regime={regime}/{len(self.vix_regime_breakpoints)}")

    def _side_positions_gone(
        self, entry, side: str,
        open_positions: Optional[List[Dict[str, Any]]] = None,
    ) -> bool:
        """True when BOTH legs of ``side`` ("call"/"put") are settled /
        gone from the broker (DEF-5).

        - Dry-run: True — Path-B synthetic positions settle at EOD.
        - Live: a leg is gone when its ``*_uic`` is already cleared OR
          the broker shows no open position at that conid
          (``_position_is_open``, F4.2). Robust whether or not POS-004
          has cleared ``*_uic`` yet, and IBKR has no per-leg position
          id to key on.

        Replaces the old ``_position_is_settled(*_position_id)`` pair,
        which on IBKR was always True (``*_position_id`` is never set) —
        it would have marked a still-open leg expired the moment POS-004
        ran. See ``docs/migration/DEFERRED_WORK.md`` DEF-5.
        """
        if self.dry_run:
            return True

        def _leg_gone(uic) -> bool:
            if not uic:
                return True  # already cleared on settlement
            return not self._position_is_open(uic, positions=open_positions)

        return (
            _leg_gone(getattr(entry, f"short_{side}_uic", None))
            and _leg_gone(getattr(entry, f"long_{side}_uic", None))
        )

    def _settlement_spx_level(self) -> Optional[float]:
        """Best-effort SPX level at settlement, used to detect ITM-settled
        shorts (IBKR-audit #5). Returns None if no usable read.

        SPXW is PM-CASH-settled against the SPX close, so the index level at
        settlement time is the right reference. Freshness is intentionally
        IGNORED here: at/after the close the 6509 flag is 'Z' (Frozen) — that
        frozen value IS the settlement reference we want, so a non-'R' flag
        must NOT suppress it (unlike intraday reads, where cluster A rejects
        stale data). Any exception or missing price → None (caller falls back
        to the legacy worthless assumption rather than crashing settlement).
        """
        price = None
        try:
            price, _avail = self._read_index_price(self.underlying_symbol)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"  Settlement SPX live read failed ({exc}); trying fallback")

        # CORROBORATION GUARD (2026-10-15). The docstring above says freshness is
        # ignored on purpose, because a 'Z' (Frozen) flag just after 16:00 IS the
        # settlement reference. That reasoning holds for a read taken minutes
        # after the close. It does NOT hold hours later: 0DTE settlement can
        # complete at 21:45+, and by then IBKR's frozen value may have rolled to
        # a DIFFERENT SESSION entirely.
        #
        # Live seat `bl`, 2026-10-14: this returned **7805.45** at 21:45 when the
        # day's real close was **7720.97** (7805.45 sits beside 10-13's 7804.40 —
        # a day-stale value). Four call sides with shorts at 7745/7765/7770/7780
        # were 25-75pt OTM and expired worthless; each was booked as a ~$3,400
        # ITM loss instead. The day booked **-$12,710.40** against IBKR's own
        # independent realized figure of **-$1,324.87**, and a true outcome of
        # roughly +$1,500. Nothing suppressed it, because turning the freshness
        # gate off is the documented intent.
        #
        # ⚠️ This bug fires on GOOD days: the ITM check only matters when
        # positions reach expiry, which is the outcome a credit strategy wants.
        # A stale HIGH price converts a maximum-credit day into a near-maximum
        # loss in the record.
        #
        # So the live read is kept but must now be CORROBORATED against the
        # day's last recorded intraday tick, exactly as `_resolve_spx_close`
        # already does for the daily summary (its 1% threshold is measured: a
        # legitimate settlement price sits within ~0.05% of the recorded close,
        # and the 10-14 divergence was 1.094%). On disagreement the recorded
        # close wins — it is on disk, it cannot roll to another session, and it
        # survives a mid-evening restart.
        disk_close = 0.0
        rec = getattr(self, "_data_recorder", None)
        if rec is not None:
            try:
                _today = get_us_market_time().strftime("%Y-%m-%d")
                _last = rec.get_last_spx_for_date(_today)
                if _last and float(_last) > 0:
                    disk_close = float(_last)
            except Exception:
                pass

        if price is not None and price > 0:
            if disk_close > 0 and abs(float(price) - disk_close) / disk_close > 0.01:
                logger.warning(
                    "  SETTLEMENT-SPX GUARD: live read $%.2f diverges %.2f%% from "
                    "the recorded intraday close $%.2f — using the RECORDED close. "
                    "An after-hours frozen quote can belong to a prior session "
                    "(2026-10-14 variant bl: $7805.45 vs a real $7720.97 close "
                    "booked a phantom -$12,710 on a day that expired worthless).",
                    float(price), abs(float(price) - disk_close) / disk_close * 100,
                    disk_close,
                )
                return disk_close
            return float(price)

        # No live read: the recorded close is strictly better than current_price,
        # which the fallback below uses and which can itself be stale by days.
        if disk_close > 0:
            logger.info(
                "  Settlement SPX live read unavailable; using the recorded "
                "intraday close $%.2f.", disk_close)
            return disk_close
        # IBKR-audit #5b (2026-06-17): the live read FAILS on a fresh post-close
        # restart (snapshot not warmed up). Fall back to the last-known SPX
        # (persisted as last_spx_price, restored into self.spx_price on recovery)
        # BEFORE assuming worthless — otherwise an ITM-settled short is mis-booked
        # as a full-credit profit (the variant-C +$336.70-vs-actual-(-$3.1k) bug).
        # Only assume worthless when we have NO reference at all.
        #
        # 2026-08-13 fix: `self.current_price` (the last LIVE tick this process
        # actually saw — at/after the close that's the real settlement price)
        # must come first, mirroring the same fix in _save_state_to_disk.
        # `self.spx_price` is a strategy-level attribute set exactly ONCE, at
        # process __init__/state-recovery, and can be stale by days if this
        # process hasn't restarted since — this is the highest-stakes reader
        # of that field (it directly gates ITM-vs-worthless settlement
        # booking), so getting the priority right here matters more than in
        # any other consumer.
        fallback = getattr(self, "current_price", 0.0) or getattr(self, "spx_price", 0.0) or 0.0
        if fallback and fallback > 0:
            logger.warning(
                f"  Settlement SPX live read unavailable; using last-known SPX "
                f"${fallback:.2f} to verify ITM settlement (post-close fallback)"
            )
            return float(fallback)
        logger.warning("  Settlement SPX unavailable AND no last-known fallback; "
                       "cannot verify ITM settlement, assuming worthless")
        return None

    def _settlement_booked_pnl(
        self, entry, side: str, settlement_level: Optional[float],
    ) -> tuple[float, bool]:
        """Dollar P&L to book for a side whose positions are gone at settlement.

        IBKR-audit #5: the bot assumed every 'gone' short expired WORTHLESS
        (full credit kept = profit). But an ITM short at PM settlement is
        cash-settled and disappears from the book in exactly the same way — the
        ONLY signal it was a LOSS is settlement-vs-strike. On Saxo, Fix #87
        cross-checked actual settlement P&L; on IBKR that cross-check is a
        no-op (no real-time closed-positions report), so without this an
        ITM-settled short is mis-booked as a full-credit profit.

        Returns ``(booked_pnl, worthless)``. ``worthless`` is True when the side
        finished OTM or the settlement level is unavailable — then ``booked_pnl``
        is the full credit kept. Otherwise (ITM) ``booked_pnl`` is
        ``credit - cash_settled_intrinsic``, which can be NEGATIVE, and the ITM
        detail is logged here. Credits and the returned value are total dollars
        (points × 100 × contracts), matching how credits are stored.
        """
        if side == "call":
            credit = entry.call_spread_credit
            short_k = entry.short_call_strike
            long_k = entry.long_call_strike
            itm_points = (settlement_level - short_k) if settlement_level else 0.0
        else:
            credit = entry.put_spread_credit
            short_k = entry.short_put_strike
            long_k = entry.long_put_strike
            itm_points = (short_k - settlement_level) if settlement_level else 0.0

        # Can't verify, no short leg, or finished OTM → legacy worthless credit.
        if settlement_level is None or short_k <= 0 or itm_points <= 0:
            return credit, True

        # Item 7: a NAKED side (no long wing) has UNBOUNDED intrinsic — do NOT
        # cap it at the (nonexistent) spread width. long_k=0 would otherwise make
        # width=short_k and silently cap an extreme ITM naked call. Only
        # defined-risk verticals cap intrinsic at their width.
        if not getattr(self, "requires_protective_wings", True):
            intrinsic_pts = itm_points
        else:
            width = abs(long_k - short_k)
            intrinsic_pts = min(itm_points, width) if width > 0 else itm_points
        settle_value = intrinsic_pts * 100 * max(int(getattr(entry, "contracts", 1)), 1)
        booked = credit - settle_value
        logger.warning(
            f"  Entry #{entry.entry_number} {side} side settled ITM "
            f"(SPX={settlement_level:.2f} vs short {short_k:.0f}, "
            f"{intrinsic_pts:.2f}pt intrinsic): booking ${booked:.2f} "
            f"(credit ${credit:.2f} - settlement ${settle_value:.2f}) — NOT a "
            f"worthless expiry"
        )
        return booked, False

    def _process_expired_credits(self) -> float:
        """
        FIX #77: Process entries with un-finalized sides as expired.

        Iterates through daily_state.entries and marks any side that:
        - Had positions (strike > 0)
        - Has no position IDs (positions gone from Saxo, or DRY_* in dry mode)
        - Is NOT already stopped, expired, or skipped

        ...as EXPIRED, adding its credit to total_realized_pnl.

        DRY_* synthetic IDs from Path-B _simulate_entry() are treated as
        settled here (via MEICStrategy._position_is_settled). See comment
        on the helper for the full rationale.

        Returns:
            float: Total expired credit added to realized P&L
        """
        expired_call_credit = 0.0
        expired_put_credit = 0.0

        # DEF-5: one broker snapshot for the whole sweep — _side_positions_gone
        # consults it via _position_is_open. None in dry-run / Saxo mode
        # (those paths don't query the broker).
        open_positions = (
            self._read_open_positions()
            if (self.broker is not None and not self.dry_run)
            else None
        )

        # IBKR-audit #5: SPX settlement level, to detect ITM-settled shorts that
        # would otherwise be mis-booked as worthless profit. Only read on the
        # real IBKR path — None in dry-run / Saxo, where the booked-PnL helper
        # falls back to the legacy full-credit assumption.
        # S-HIGH-2: for a NAKED strategy (requires_protective_wings=False, e.g.
        # the strangle) we MUST compute the settlement level even in dry-run —
        # otherwise an ITM-finishing naked short is booked as full-credit PROFIT,
        # poisoning the very dry-run dataset the strangle exists to produce.
        # _settlement_spx_level only READS the index (no order), so it is safe in
        # dry-run. Defined-risk IC dry-run behavior is unchanged.
        _naked = not getattr(self, "requires_protective_wings", True)
        _should_read_settlement = self.broker is not None and (not self.dry_run or _naked)
        settlement_level = (
            self._settlement_spx_level() if _should_read_settlement else None
        )
        # S-HIGH-3 (2026-06-10): on a path where we SHOULD have a settlement level
        # but the read FAILED, do NOT book this pass — an ITM-settled short would be
        # mis-booked as a full-credit worthless PROFIT (the IBKR analog of the Saxo
        # settlement_pnl_bug; today's '8 conids awaiting settlement' + the +885.6
        # pre-settlement artifact). DEFER: leave every side un-expired so the next
        # heartbeat retries once SPX is readable, signal the caller via
        # self._settlement_deferred so it does NOT mark reconciliation complete, and
        # alert once. The SPX index almost always prints its close value after 4pm,
        # so this clears within a heartbeat or two; a persistent failure escalates.
        self._settlement_deferred = False
        if _should_read_settlement and settlement_level is None:
            self._settlement_deferred = True
            logger.critical(
                "POS-004: settlement SPX unreadable — DEFERRING credit booking to "
                "avoid mis-booking an ITM-settled short as worthless profit; will "
                "retry next heartbeat."
            )
            self._alert_settlement_deferred()
            return 0.0

        for entry in self.daily_state.entries:
            # Check call side
            call_had_positions = entry.short_call_strike > 0 or entry.long_call_strike > 0
            call_positions_gone = self._side_positions_gone(
                entry, "call", open_positions,
            )

            if call_had_positions and call_positions_gone:
                # 06-04 audit (fix #5): a Brandon TP/BREACH that closed 0 legs
                # (the pre-fix orphan bug) set *_side_stopped + close_reason but
                # never realized any P&L, and the position then expires here.
                # Still book it. A GENUINE HYDRA stop books at stop time
                # (close_reason != TP/BREACH) and a genuine TP/BREACH close sets
                # *_side_expired (skipped just below), so this re-books ONLY the
                # spurious never-booked case — no double-count.
                call_genuine_stop = entry.call_side_stopped and getattr(entry, "close_reason", "") not in ("TP", "BREACH")
                # L-H5: a directional-pivot-closed side already booked its P&L in
                # _execute_pivot_side_close; re-booking the full credit here would
                # double-count it. Skip pivot-closed sides.
                if (not call_genuine_stop and not entry.call_side_expired
                        and not entry.call_side_skipped
                        and not getattr(entry, "call_side_pivot_closed", False)
                        # L-M3 (2026-09-10): the external-close path books the
                        # side's ACTUAL close debit. Settlement would re-book the
                        # full credit on top whenever close_reason was already
                        # TP/BREACH (so call_genuine_stop is False) — the mirror
                        # image of the bug fixed in the reconcile path.
                        and not getattr(entry, "call_side_pnl_booked_external", False)):
                    entry.call_side_expired = True
                    # IBKR-audit #5: book actual settlement P&L (full credit if
                    # OTM/unverifiable; credit - intrinsic if ITM-settled).
                    booked, worthless = self._settlement_booked_pnl(
                        entry, "call", settlement_level,
                    )
                    if booked != 0:
                        expired_call_credit += booked
                        # Per-entry mirror of this settlement booking. The AGGREGATE
                        # daily total is booked once below (+= total_expired_credit),
                        # so mirror per-entry ONLY here (do not route through
                        # _book_realized_pnl, which would double-book the aggregate).
                        entry.realized_pnl = getattr(entry, "realized_pnl", 0.0) + booked
                    if worthless and booked > 0:
                        logger.info(
                            f"  Entry #{entry.entry_number} call side EXPIRED worthless: "
                            f"+${booked:.2f} profit (credit kept)"
                        )
                    # Capital-deployed sweep needs a close_time on every closed
                    # entry to free margin in its interval calculation. Without
                    # this, settlement-expired entries look "still open through
                    # EOD" and the sweep collapses back to sum-of-margins. The
                    # close_reason="EXPIRED" tag also makes the disposition
                    # explicit on the dashboard.
                    if not getattr(entry, "close_time", ""):
                        entry.close_time = get_us_market_time().isoformat()
                    if not getattr(entry, "close_reason", ""):
                        entry.close_reason = "EXPIRED"

            # Check put side
            put_had_positions = entry.short_put_strike > 0 or entry.long_put_strike > 0
            put_positions_gone = self._side_positions_gone(
                entry, "put", open_positions,
            )

            if put_had_positions and put_positions_gone:
                # 06-04 audit (fix #5): see the call-side rationale above — re-book
                # a side spuriously flagged stopped by a 0-leg Brandon TP/BREACH.
                put_genuine_stop = entry.put_side_stopped and getattr(entry, "close_reason", "") not in ("TP", "BREACH")
                # L-H5: skip pivot-closed sides (P&L already booked in
                # _execute_pivot_side_close) to avoid double-counting the credit.
                if (not put_genuine_stop and not entry.put_side_expired
                        and not entry.put_side_skipped
                        and not getattr(entry, "put_side_pivot_closed", False)
                        # L-M3 (2026-09-10) — see the call-side rationale above.
                        and not getattr(entry, "put_side_pnl_booked_external", False)):
                    entry.put_side_expired = True
                    # IBKR-audit #5: book actual settlement P&L (full credit if
                    # OTM/unverifiable; credit - intrinsic if ITM-settled).
                    booked, worthless = self._settlement_booked_pnl(
                        entry, "put", settlement_level,
                    )
                    if booked != 0:
                        expired_put_credit += booked
                        # Per-entry mirror (aggregate booked once below) — see call side.
                        entry.realized_pnl = getattr(entry, "realized_pnl", 0.0) + booked
                    if worthless and booked > 0:
                        logger.info(
                            f"  Entry #{entry.entry_number} put side EXPIRED worthless: "
                            f"+${booked:.2f} profit (credit kept)"
                        )
                    # Same rationale as the call-side block above.
                    if not getattr(entry, "close_time", ""):
                        entry.close_time = get_us_market_time().isoformat()
                    if not getattr(entry, "close_reason", ""):
                        entry.close_reason = "EXPIRED"

            # Mark complete if both sides done
            if entry.call_only:
                if entry.call_side_stopped or entry.call_side_expired:
                    entry.is_complete = True
            elif entry.put_only:
                if entry.put_side_stopped or entry.put_side_expired:
                    entry.is_complete = True
            else:
                call_done = entry.call_side_stopped or entry.call_side_expired or entry.call_side_skipped or not call_had_positions
                put_done = entry.put_side_stopped or entry.put_side_expired or entry.put_side_skipped or not put_had_positions
                if call_done and put_done:
                    entry.is_complete = True

        total_expired_credit = expired_call_credit + expired_put_credit
        # IBKR-audit #5: book ANY nonzero net, not just positive — an ITM-settled
        # side contributes a LOSS, and the net (or an individually-negative side)
        # must still be applied. The old `> 0` guard silently dropped a
        # net-negative settlement, overstating realized P&L.
        if total_expired_credit != 0:
            self.daily_state.total_realized_pnl += total_expired_credit
            logger.info(
                f"POS-004: Booked ${total_expired_credit:.2f} from settled positions to realized P&L "
                f"(Calls: ${expired_call_credit:.2f}, Puts: ${expired_put_credit:.2f})"
            )
            logger.info(
                f"POS-004: Updated total_realized_pnl: ${self.daily_state.total_realized_pnl:.2f}"
            )

        # Fix #87: Verify expired P&L against Saxo's actual settlement values.
        # _process_expired_credits assumes full credit kept (ClosePrice=$0), but
        # options near ATM can settle at non-zero values. Query Saxo's historical
        # closedpositions report for actual P&L and correct if different.
        if not self.dry_run:
            self._verify_settlement_pnl_from_saxo()

        return total_expired_credit

    def _verify_settlement_pnl_from_saxo(self):
        """
        Fix #87 / DEF-6: Settlement-P&L value cross-check — no-op on IBKR.

        The bot calculates P&L from stop close costs + assumed expired
        credits. An expired option can settle at non-zero (ITM / near-ATM
        at settlement). The original Fix #87 cross-checked total P&L
        against Saxo's `/cs/v1/reports/closedPositions` report.

        IBKR's Client Portal Web API has no real-time per-day
        closed-positions P&L report — per-position realized P&L lives
        only in Portfolio Analyst / Flex queries, which are not
        real-time. So this value-level cross-check is unavailable and
        the method is a no-op. The position-LEVEL settlement check
        (POS-004 / `check_after_hours_settlement`) still verifies every
        tracked leg actually settled. Tracked as DEF-6.

        Kept (rather than removed) so the single caller in
        `_process_expired_credits` stays intact.
        """
        return

    def _reconcile_positions(self):
        """Override: After base reconciliation, detect manually closed longs.

        When a long leg disappears from the broker (manually sold by the
        user), the base class clears position_id and UIC. This override
        checks the broker's closedpositions endpoint to capture the
        actual sale revenue, replicating what MKT-033 would have recorded.

        P7-audit M8: trigger keys on ``*_uic`` (conid) alone — not
        ``and pos_id`` — because IBKR has no per-leg position id
        (``*_position_id`` is always None on the IBKR path). Gating on
        ``pos_id`` would dead-code the external-sale capture on IBKR
        even though the closedpositions lookup keys on conid only.
        """
        # Path-B dry-run skip (2026-04-27): the base class skip (MEIC) already
        # returns early in dry mode so this override never sees cleared longs
        # to investigate. But to be defensive (and avoid the MKT-033 AUTO call
        # to client.get_closed_position_price for DRY_* UICs that fired today
        # at 10:45:23), exit explicitly before any broker API call.
        if self.dry_run:
            return

        # Snapshot which long legs have UICs (conids) BEFORE base reconciliation
        # clears them. P7-audit M8: gating on `uic` only, not also `pos_id`,
        # because on IBKR `pos_id` is always None.
        pre_longs = {}
        for entry in self.daily_state.entries:
            if not entry.entry_time:
                continue
            for side in ("call", "put"):
                sold = getattr(entry, f"{side}_long_sold", False)
                uic = getattr(entry, f"long_{side}_uic", None)
                if uic and not sold:
                    pre_longs[(entry.entry_number, side)] = {
                        "uic": uic,
                    }

        # Run base reconciliation (clears position_id + UIC for missing legs)
        super()._reconcile_positions()

        # Check which long legs just disappeared
        for (entry_num, side), info in pre_longs.items():
            entry = next(
                (e for e in self.daily_state.entries if e.entry_number == entry_num),
                None,
            )
            if entry is None:
                continue

            uic_now = getattr(entry, f"long_{side}_uic", None)
            if uic_now is not None:
                continue  # Still present, not missing

            # Long leg was just cleared by base reconciliation — look up close price
            already_sold = getattr(entry, f"{side}_long_sold", False)
            if already_sold:
                continue  # Already accounted for

            logger.info(
                f"MKT-033 AUTO: Entry #{entry_num} long {side} (UIC {info['uic']}) "
                f"missing from Saxo — checking closedpositions for sale revenue"
            )

            try:
                # Long positions are "Buy" direction; selling them is
                # recorded as "Sell". F5.4 — broker-agnostic.
                closed = self._read_closed_position_price(
                    info["uic"], buy_or_sell="Sell"
                )
                if closed and closed.get("closing_price", 0) > 0:
                    fill_price = closed["closing_price"]
                    # v8: scale revenue AND commission by entry.contracts, not current
                    # config — preserves accuracy across config flips.
                    revenue = fill_price * 100 * entry.contracts
                    close_commission = self.commission_per_leg * entry.contracts

                    # Record exactly as MKT-033 does
                    self._book_realized_pnl(revenue, entry)
                    self.daily_state.total_commission += close_commission
                    entry.close_commission += close_commission

                    setattr(entry, f"{side}_long_sold", True)
                    setattr(entry, f"{side}_long_sold_revenue", revenue)

                    net_profit = revenue - close_commission
                    logger.info(
                        f"MKT-033 AUTO: Entry #{entry_num} long {side} sold externally "
                        f"@ ${fill_price:.2f} (revenue=${revenue:.2f}, "
                        f"commission=${close_commission:.2f}, net=+${net_profit:.2f})"
                    )
                    self._log_safety_event(
                        "LONG_SOLD_EXTERNAL",
                        f"Entry #{entry_num} long {side} sold externally @ ${fill_price:.2f}, "
                        f"revenue=${revenue:.2f}"
                    )
                else:
                    logger.warning(
                        f"MKT-033 AUTO: Entry #{entry_num} long {side} missing but "
                        f"no closing price found — may have expired worthless"
                    )
                    # Mark as sold with $0 revenue to prevent repeated lookups
                    setattr(entry, f"{side}_long_sold", True)
                    setattr(entry, f"{side}_long_sold_revenue", 0.0)
            except Exception as e:
                logger.error(
                    f"MKT-033 AUTO: Error looking up close price for Entry #{entry_num} "
                    f"long {side}: {e}"
                )

        # Save state with any new salvage data
        self._save_state_to_disk()

    @staticmethod
    def _classify_settlement_conids(expected, actual):
        """POS-004 (AUD5 fix): classify tracked conids at settlement time.

        IBKR exposes only the NET quantity per conid, so a conid is normally
        "settled" when we expected a non-zero net there and the broker now
        reports net 0 (the 0DTE legs expired). The blind spot the original
        code had: it keyed solely off the broker's ACTUAL net == 0, so a conid
        whose EXPECTED net is *itself* 0 — one entry's short and another
        entry's long merged onto the SAME conid (e.g. short_call -1 on E#2 +
        long_call +1 on E#3) — also reads actual net 0 while BOTH legs are
        still open, and got marked "settled", clearing both live legs and
        dropping monitoring of a genuinely-open 0DTE short (a safety risk).

        Returns ``(settled, still_open, merged_net_zero)``:
        - ``settled``: EXPECTED net != 0 AND broker net == 0 → unambiguously
          expired; safe to clear these legs.
        - ``still_open``: broker net != 0 → not settled; keep monitoring.
        - ``merged_net_zero``: EXPECTED net == 0 AND broker net == 0 →
          AMBIGUOUS (could be both-open-and-netting OR both-expired). These
          are NEVER bulk-cleared off the net signal; their legs stay tracked
          and are booked by the expiry-gated, idempotent
          ``_process_expired_credits()`` instead. MKT-013/015 deconfliction
          normally prevents the same-conid opposing-leg merge in the first
          place; this is defense-in-depth for a deconfliction miss.
        """
        settled = {
            c for c in expected
            if expected.get(c, 0) != 0 and actual.get(c, 0) == 0
        }
        still_open = {c for c in expected if actual.get(c, 0) != 0}
        merged_net_zero = {
            c for c in expected
            if expected.get(c, 0) == 0 and actual.get(c, 0) == 0
        }
        return settled, still_open, merged_net_zero

    def check_after_hours_settlement(self) -> bool:
        """
        POS-004: Check if 0DTE positions have been settled after market close.

        OVERRIDE: Uses BOT_NAME ("HYDRA") instead of hardcoded "MEIC" in parent class.

        Called on every heartbeat after market close until all positions
        are confirmed settled. This handles the fact that Saxo settles 0DTE
        options sometime between 4:00 PM and 7:00 PM EST.

        Returns:
            True if all positions are settled (or were already confirmed settled)
            False if positions still exist on Saxo (settlement pending)
        """
        # P7-audit H2: gate on the conid→quantity model, NOT the Position
        # Registry. On IBKR the registry is never populated (no per-leg
        # position id, so _register_position early-returns), so the
        # registry path was dead code — settlement always took the
        # empty-registry branch and unconditionally set
        # `_settlement_reconciliation_complete=True`, dropping the
        # expired credit of any side still actually open.
        expected = self._expected_position_quantities()

        # Already confirmed settled today — but if tracked conids
        # reappeared (next-day reset, new entry mid-day after a
        # completion), reset and re-reconcile (former FIX #82 path).
        if self._settlement_reconciliation_complete:
            if expected:
                logger.info(
                    f"Settlement was marked complete but {len(expected)} "
                    f"tracked conid(s) reappeared — resetting flag."
                )
                self._settlement_reconciliation_complete = False
            else:
                return True

        if not expected:
            # No tracked conids — but a state-file restore can leave
            # entries with un-finalized surviving sides (FIX #77). Run
            # the expired-credit processor so those get booked, then
            # mark complete.
            expired_credit = self._process_expired_credits()
            if getattr(self, "_settlement_deferred", False):
                logger.warning(
                    "POS-004: settlement booking deferred (SPX unreadable) — not "
                    "finalizing reconciliation; will retry next heartbeat."
                )
                return False
            if expired_credit > 0:
                logger.info(
                    f"FIX #77: Processed ${expired_credit:.2f} expired credits "
                    f"from surviving sides (no tracked conids)."
                )
                # Fix #84's final-pnl_history-point write used to live here, but
                # main.py calls log_daily_summary() right after this method
                # returns True — and for a Brandon variant (B/C), that call
                # settles the defensive-overlay hedges BEFORE folding their P&L
                # into total_realized_pnl. Reading total_realized_pnl at THIS
                # point could grab a pre-hedge-settlement snapshot that never
                # gets corrected (2026-08-17: dashboard showed +$78.40 all
                # evening after the true settled total was -$76.60 — exactly
                # the two hedges' -$155.00). Moved to base_strategy.py's
                # log_daily_summary(), which runs after ALL settlement work
                # (subclass-specific included) using the same net_pnl the
                # real alert/DB row report — see the comment there.
                self._save_state_to_disk()
            logger.info(
                f"POS-004: No tracked conids — settlement reconciliation complete."
            )
            self._settlement_reconciliation_complete = True
            return True

        # Tracked conids exist — check whether they're still open on the broker.
        logger.info(f"POS-004: Checking settlement for {len(expected)} tracked conid(s)…")

        try:
            # POS-004 in the IBKR-native conid→quantity model (F4.6):
            # a tracked leg is "settled" when the broker no longer shows
            # an open position at its conid. strict=True so a fetch
            # failure is a genuine error (return False, retry next
            # heartbeat) — never mistaken for "all settled". At 0DTE
            # settlement the whole conid expires at once, so a merged
            # position settles cleanly (net quantity → 0).
            open_positions = self._read_open_positions(strict=True)
            # Strict read succeeded — broker is responding. Clear any prior
            # failure streak + re-arm the halt alert (fix #6).
            if getattr(self, "_settlement_strict_read_failures", 0):
                logger.info(
                    "POS-004: broker read recovered after "
                    f"{self._settlement_strict_read_failures} failed attempt(s)"
                )
            self._settlement_strict_read_failures = 0
            self._settlement_halt_alerted = False
            actual = self._actual_position_quantities(open_positions)
            expected = self._expected_position_quantities()

            # POS-004 (AUD5): classify by EXPECTED vs ACTUAL net. A conid whose
            # expected net is itself 0 (opposing legs merged on one conid) is
            # ambiguous on a net-0 reading and must NOT be bulk-cleared.
            settled_conids, still_open_conids, merged_net_zero_conids = \
                self._classify_settlement_conids(expected, actual)

            if merged_net_zero_conids:
                logger.warning(
                    "POS-004: %d conid(s) have EXPECTED net 0 (opposing legs "
                    "merged on one conid) and broker net 0 — NOT auto-clearing "
                    "(ambiguous: both-open-and-netting vs both-expired). Legs "
                    "stay tracked; expiry booking handles them. Check "
                    "MKT-013/015 deconfliction. conids=%s",
                    len(merged_net_zero_conids), sorted(merged_net_zero_conids),
                )

            if settled_conids:
                logger.info(
                    f"POS-004: {len(settled_conids)} conid(s) settled/expired "
                    f"— clearing tracked legs"
                )
                # Clear BOTH the uic and (legacy) position_id of every
                # leg sitting on a settled conid.
                for entry in self.daily_state.entries:
                    for leg_name in LEG_NAMES:
                        uic = getattr(entry, f"{leg_name}_uic", None)
                        if uic and uic in settled_conids:
                            setattr(entry, f"{leg_name}_uic", None)
                            setattr(entry, f"{leg_name}_position_id", None)
                            logger.debug(
                                f"  Cleared {leg_name} from entry "
                                f"#{entry.entry_number}"
                            )

            # FIX #43 / FIX #77: process expired positions into realized
            # P&L. Idempotent (guards on *_side_expired) — safe to call
            # every heartbeat.
            self._process_expired_credits()
            if getattr(self, "_settlement_deferred", False):
                logger.warning(
                    "POS-004: settlement booking deferred (SPX unreadable) — not "
                    "finalizing reconciliation; will retry next heartbeat."
                )
                if settled_conids:
                    self._save_state_to_disk()
                return False
            if settled_conids:
                self._save_state_to_disk()

            if still_open_conids:
                logger.info(
                    f"POS-004: {len(still_open_conids)} conid(s) still open "
                    f"on the broker — awaiting settlement"
                )
                return False

            # All tracked legs settled
            logger.info(f"POS-004: All {self.BOT_NAME} positions confirmed settled - reconciliation complete")
            self._settlement_reconciliation_complete = True

            # Fix #84's final-pnl_history-point write used to live here — see
            # the comment at the sibling call site above (~line 13070) for why
            # it moved to base_strategy.py's log_daily_summary(). Still save
            # the settlement-flag/leg-clearing changes made above.
            self._save_state_to_disk()

            # Log safety event
            self._log_safety_event(
                "SETTLEMENT_COMPLETE",
                # Was `len(my_position_ids)` in the else branch — a Saxo-era
                # name undefined in this scope, so an empty settled_conids
                # raised NameError and the try/except logged a spurious
                # "settlement failed" (audit: latent NameError). settled_conids
                # is 0 when nothing needed settling, which reads correctly.
                f"All {len(settled_conids)} positions settled after market close",
                "Complete"
            )

            return True

        except Exception as e:
            # Fix #6 (2026-06-08 forensic): a strict-read failure here returns
            # False so the heartbeat retries next pass (correct — never mistake
            # a broker outage for "all settled"). But if the broker stays
            # unreadable, that loops "settlement pending" forever: the daily
            # summary is never recorded AND no one is told. Count the streak and
            # PAGE the operator (CRITICAL) once past the threshold. We do NOT
            # clear UICs / auto-complete — that would falsely book unconfirmed
            # settlement P&L (the naive "fix" the forensic flagged as unsafe);
            # the positions stay tracked for manual reconciliation, and a later
            # successful read still completes settlement normally.
            self._settlement_strict_read_failures = (
                getattr(self, "_settlement_strict_read_failures", 0) + 1
            )
            logger.error(
                f"POS-004: Settlement check failed "
                f"(attempt {self._settlement_strict_read_failures}): {e}"
            )
            if (self._settlement_strict_read_failures
                    >= SETTLEMENT_MAX_STRICT_READ_FAILURES
                    and not getattr(self, "_settlement_halt_alerted", False)):
                self._settlement_halt_alerted = True
                n_tracked = sum(
                    1 for entry in self.daily_state.entries
                    for leg_name in LEG_NAMES
                    if getattr(entry, f"{leg_name}_uic", None)
                )
                logger.critical(
                    "POS-004: settlement BLOCKED — "
                    f"{self._settlement_strict_read_failures} consecutive broker "
                    f"reads failed; {n_tracked} leg(s) still tracked. Daily "
                    "summary is held until a read succeeds. MANUAL reconciliation "
                    "may be required (positions left tracked — NOT auto-cleared)."
                )
                try:
                    self.alert_service.send_alert(
                        alert_type=AlertType.CRITICAL_INTERVENTION,
                        title="Settlement reconciliation BLOCKED",
                        message=(
                            f"{self._settlement_strict_read_failures} consecutive "
                            "broker reads failed during after-hours settlement. "
                            f"{n_tracked} leg(s) remain tracked and were NOT "
                            "auto-cleared (avoids falsely booking unconfirmed "
                            "P&L). The daily summary is held until a read "
                            "succeeds; check the broker session / restart "
                            "calypso-broker if the outage persists."
                        ),
                        priority=AlertPriority.CRITICAL,
                        details={
                            "consecutive_failures": self._settlement_strict_read_failures,
                            "tracked_legs": n_tracked,
                            "last_error": str(e),
                        },
                    )
                except Exception as alert_exc:
                    logger.error(
                        f"POS-004: failed to send settlement-blocked alert: {alert_exc}"
                    )
            return False

    def _log_safety_event(self, event_type: str, details: str, result: str = "Acknowledged"):
        """
        Log safety events to Google Sheets for audit trail.

        OVERRIDE: Uses BOT_NAME ("HYDRA") instead of hardcoded "MEIC" in parent class.

        Args:
            event_type: Type of safety event (e.g., "CIRCUIT_BREAKER_OPEN", "NAKED_SHORT_DETECTED")
            details: Human-readable description of the event
            result: Outcome of the event (default: "Acknowledged")
        """
        try:
            self.trade_logger.log_safety_event({
                "timestamp": get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                "event_type": event_type,
                "bot": self.BOT_NAME,  # Use HYDRA, not MEIC
                "state": self.state.value,
                "spy_price": self.current_price,  # Logger expects 'spy_price' not 'spx_price'
                "vix": self.current_vix,
                "active_entries": len(self.daily_state.active_entries),
                "description": details,  # Logger expects 'description' not 'details'
                "result": result
            })
            logger.info(f"Safety event logged: {event_type} - {details}")
        except Exception as e:
            # Don't let logging failure affect trading
            logger.error(f"Failed to log safety event: {e}")

    def _restore_market_ohlc_from_state_file_unconditional(self) -> None:
        """Always-on OHLC restoration at HYDRA startup.

        Reads the state file ONCE during __init__ and restores
        market_data.{spx,vix}_{open,high,low} when the saved state is for
        today. This is independent of position recovery — the existing
        `_load_state_file_history` path is only reached when there are no
        live positions in Saxo, AND in dry-run mode `_recover_positions_from_saxo`
        short-circuits before that path even runs. The result was that
        mid-day restarts captured the *current* SPX as "open" instead of the
        actual 9:30 ET open already recorded earlier in the day.

        Safe-by-default: any exception is logged and swallowed (returns
        without raising). Skips silently if the state file is missing,
        unreadable, for a different date, or has no `market_data_ohlc` block.
        Logs a single INFO line on successful restoration so journalctl shows
        the anchor value the bot will use for breach calculations.
        """
        try:
            if not os.path.exists(self.state_file):
                return
            with open(self.state_file, "r") as f:
                saved = json.load(f)
            today = get_us_market_time().strftime("%Y-%m-%d")
            if saved.get("date") != today:
                return  # stale state file (yesterday or earlier) — leave OHLC as defaults
            ohlc = saved.get("market_data_ohlc") or {}
            if not ohlc:
                return
            spx_open = ohlc.get("spx_open")
            if spx_open and spx_open > 0:
                self.market_data.spx_open = spx_open
            spx_high = ohlc.get("spx_high")
            if spx_high and spx_high > 0:
                self.market_data.spx_high = spx_high
            spx_low = ohlc.get("spx_low")
            if spx_low and spx_low > 0:
                self.market_data.spx_low = spx_low
            vix_open = ohlc.get("vix_open")
            if vix_open and vix_open > 0:
                self.market_data.vix_open = vix_open
            vix_high = ohlc.get("vix_high")
            if vix_high and vix_high > 0:
                self.market_data.vix_high = vix_high
            vix_low = ohlc.get("vix_low")
            if vix_low and vix_low > 0:
                self.market_data.vix_low = vix_low
            if self.market_data.spx_open > 0:
                logger.info(
                    f"OHLC restored from state file: spx_open={self.market_data.spx_open:.2f}, "
                    f"vix_open={self.market_data.vix_open:.2f} (date={today})"
                )
        except Exception as e:
            logger.warning(f"OHLC state-file restore failed (non-fatal): {e}")

    def _load_state_file_history(self) -> bool:
        """
        FIX #41 (2026-02-06): Load historical data from state file when no active positions.

        When all positions have been stopped out, we still need to preserve:
        - Completed entries (for tracking which entries are done)
        - Realized P&L from stopped entries
        - Stop counters (put_stops, call_stops, double_stops)
        - Commission totals
        - Next entry index

        This method loads the state file and restores this historical data
        to daily_state, even when there are no active positions to monitor.

        Returns:
            bool: True if historical data was loaded, False if no valid state file
        """
        today = get_us_market_time().strftime("%Y-%m-%d")

        try:
            if not os.path.exists(self.state_file):
                logger.info("No state file found - truly starting fresh")
                return False

            # AUD2-M7: explicit JSONDecodeError handling.
            #
            # The state-file write goes through `_save_state_to_disk`'s
            # atomic temp+rename path, so a torn file should be impossible
            # under normal POSIX semantics. But if the disk fills up
            # between the temp-write and the rename (or a SIGKILL hits
            # mid-`json.dump` BEFORE the rename), the on-disk state could
            # in theory be partial / invalid JSON. Without this explicit
            # handler, recovery would crash with an unhandled
            # JSONDecodeError and the operator would have to figure out
            # the next step from a backtrace.
            #
            # With the handler: log explicitly what happened, point at
            # the Polish #5 snapshot dir for manual recovery, and fall
            # through to "no history loaded" (existing graceful path).
            try:
                with open(self.state_file, 'r') as f:
                    saved_state = json.load(f)
            except json.JSONDecodeError as decode_err:
                logger.error(
                    "AUD2-M7: state file %s is corrupt JSON (%s). "
                    "Check data/state_snapshots/ for the most recent "
                    "pre-restart snapshot — see RUNBOOKS.md RB-5 for "
                    "the manual restore procedure. Starting cold "
                    "without historical state.",
                    self.state_file, decode_err,
                )
                return False

            # Only use saved state if it's from today
            if saved_state.get("date") != today:
                logger.info(f"State file is from {saved_state.get('date')}, not today ({today}) - starting fresh")
                return False

            # STATE-004 restart-gap backstop (2026-09-06). Restored at the SAME
            # indent as the daily_state.* restores below — deliberately NOT
            # nested inside the Brandon `hasattr` guard, which would restore it
            # on B/C only and leave A/D/E/F/G re-running the check (and
            # re-alerting) on every single restart.
            #
            # Safe to restore because we only get here when the state file is
            # from TODAY (the date check above returns False otherwise), and
            # because the stamp is only ever written on the CLEAN path — a halt
            # or a failed broker read leaves it unset, so those are re-derived.
            # This is not in tension with the "restart clears the halt"
            # convention: the halt flag itself is still deliberately not
            # restored (see _save_state_to_disk).
            self._overnight_check_date = saved_state.get("overnight_check_date")

            # Restore historical data
            self.daily_state.date = today
            self.daily_state.total_realized_pnl = saved_state.get("total_realized_pnl", 0.0)
            # Restore ATOMICALLY with the total it explains (same-day-gated by
            # the date check above), or the RECONCILE guard reports the
            # restored total as drift.
            self.daily_state.failed_entry_unattributed_pnl = float(
                saved_state.get("failed_entry_unattributed_pnl", 0.0) or 0.0)
            self.daily_state.failed_entry_attempts = int(
                saved_state.get("failed_entry_attempts", 0) or 0)
            # Restore the Brandon overlay double-book guard ATOMICALLY with the total
            # it protects (same-day-gated by the date check above). Only on Brandon
            # instances that carry the attr (set in __init__ before recovery runs).
            if hasattr(self, "_brandon_overlay_booked"):
                self._brandon_overlay_booked = set(saved_state.get("brandon_overlay_booked", []))
                self._brandon_unattributed_overlay = float(
                    saved_state.get("brandon_unattributed_overlay", 0.0) or 0.0)
            self.daily_state.put_stops_triggered = saved_state.get("put_stops_triggered", 0)
            self.daily_state.call_stops_triggered = saved_state.get("call_stops_triggered", 0)
            self.daily_state.double_stops = saved_state.get("double_stops", 0)
            self.daily_state.total_commission = saved_state.get("total_commission", 0.0)
            self.daily_state.entries_completed = saved_state.get("entries_completed", 0)
            self.daily_state.entries_failed = saved_state.get("entries_failed", 0)
            self.daily_state.entries_skipped = saved_state.get("entries_skipped", 0)
            self.daily_state.total_credit_received = saved_state.get("total_credit_received", 0.0)
            # Fix #55/#56/#57: Restore HYDRA specific counters
            self.daily_state.one_sided_entries = saved_state.get("one_sided_entries", 0)
            self.daily_state.trend_overrides = saved_state.get("trend_overrides", 0)
            self.daily_state.credit_gate_skips = saved_state.get("credit_gate_skips", 0)
            # MKT-036: Restore stop confirmation avoided counter
            self.daily_state.stops_avoided_mkt036 = saved_state.get("stops_avoided_mkt036", 0)

            # Directional-pivot state (directional_pivot, introduced 2026-05-01).
            # All fields default to a "not fired" state for backwards compat
            # with state files written before the pivot strategy was added.
            self.daily_state.directional_pivot_fired = saved_state.get("directional_pivot_fired", False)
            self.daily_state.directional_pivot_direction = saved_state.get("directional_pivot_direction")
            self.daily_state.directional_pivot_fired_at = saved_state.get("directional_pivot_fired_at", "")
            self.daily_state.deferred_entries = saved_state.get("deferred_entries", {}) or {}

            # MKT-018: Restore early close state
            self._early_close_triggered = saved_state.get("early_close_triggered", False)
            ec_time_str = saved_state.get("early_close_time")
            if ec_time_str:
                try:
                    from datetime import datetime as dt_cls
                    self._early_close_time = dt_cls.fromisoformat(ec_time_str)
                except (ValueError, TypeError):
                    self._early_close_time = None
            self._early_close_pnl = saved_state.get("early_close_pnl")
            # MKT-021: Restore ROC gate state
            self._roc_gate_triggered = saved_state.get("roc_gate_triggered", False)
            # MKT-034: Restore VIX gate state
            vix_gate_resolved = saved_state.get("vix_gate_resolved", False)
            if vix_gate_resolved and self.vix_gate_enabled:
                saved_slot = saved_state.get("vix_gate_start_slot", 0)
                self._resolve_vix_gate(saved_slot)
                logger.info(f"MKT-034: Restored VIX gate state (slot {saved_slot})")

            # Restore P&L history for dashboard persistence
            self._pnl_history = saved_state.get("pnl_history", [])
            logger.info(f"Restored {len(self._pnl_history)} P&L history points from state file")

            # Restore intraday OHLC so mid-day restart doesn't lose open/high/low
            ohlc = saved_state.get("market_data_ohlc", {})
            if ohlc:
                self.market_data.spx_open = ohlc.get("spx_open", 0.0)
                self.market_data.spx_high = ohlc.get("spx_high", 0.0)
                spx_low = ohlc.get("spx_low", 0.0)
                if spx_low > 0:
                    self.market_data.spx_low = spx_low
                self.market_data.vix_open = ohlc.get("vix_open", 0.0)
                self.market_data.vix_high = ohlc.get("vix_high", 0.0)
                vix_low = ohlc.get("vix_low", 0.0)
                if vix_low > 0:
                    self.market_data.vix_low = vix_low

            # Restore the last-seen SPX (IBKR-audit #5b) so post-close settlement
            # can verify ITM even before the first live index read warms up — the
            # fix for the 06-17 mis-booking of variant C's ITM put as worthless.
            _last_spx = saved_state.get("last_spx_price", 0.0) or 0.0
            if _last_spx > 0:
                self.spx_price = _last_spx
                if not getattr(self, "current_price", 0.0):
                    self.current_price = _last_spx

            # FIX #77: Restore ALL entries from state file, not just "fully done" ones.
            # Previously, entries with surviving sides (e.g., IC with call stopped but put
            # still live) were silently dropped. This caused post-restart settlement to miss
            # $660 in expired credits on Feb 17, logging -$1400 net instead of -$740 net.
            # Now we restore all entries; settlement will process un-finalized sides as expired.
            stopped_entries_restored = 0
            surviving_entries_restored = 0
            for entry_data in saved_state.get("entries", []):
                call_stopped = entry_data.get("call_side_stopped", False)
                put_stopped = entry_data.get("put_side_stopped", False)
                call_expired = entry_data.get("call_side_expired", False)
                put_expired = entry_data.get("put_side_expired", False)
                call_skipped = entry_data.get("call_side_skipped", False)
                put_skipped = entry_data.get("put_side_skipped", False)
                call_only = entry_data.get("call_only", False)
                put_only = entry_data.get("put_only", False)

                # A side is "done" if stopped, expired, or skipped
                call_done = call_stopped or call_expired or call_skipped
                put_done = put_stopped or put_expired or put_skipped

                # Check if this entry is fully done (no live positions)
                is_fully_done = False
                if call_only and call_done:
                    is_fully_done = True
                elif put_only and put_done:
                    is_fully_done = True
                elif not call_only and not put_only and call_done and put_done:
                    is_fully_done = True

                # Reconstruct the entry from saved state (ALL entries, not just done ones)
                entry_num = entry_data.get("entry_number")
                restored_entry = HydraIronCondorEntry(entry_number=entry_num)

                # Parse entry_time if it's a string
                entry_time_str = entry_data.get("entry_time")
                if entry_time_str:
                    if isinstance(entry_time_str, str):
                        try:
                            restored_entry.entry_time = datetime.fromisoformat(entry_time_str)
                        except ValueError:
                            restored_entry.entry_time = None
                    else:
                        restored_entry.entry_time = entry_time_str

                restored_entry.strategy_id = entry_data.get("strategy_id", f"hydra_{today.replace('-', '')}_{entry_num:03d}")
                restored_entry.short_call_strike = entry_data.get("short_call_strike", 0)
                restored_entry.long_call_strike = entry_data.get("long_call_strike", 0)
                restored_entry.short_put_strike = entry_data.get("short_put_strike", 0)
                restored_entry.long_put_strike = entry_data.get("long_put_strike", 0)
                restored_entry.call_spread_credit = entry_data.get("call_spread_credit", 0)
                restored_entry.put_spread_credit = entry_data.get("put_spread_credit", 0)
                restored_entry.call_side_stop = entry_data.get("call_side_stop", 0)
                restored_entry.put_side_stop = entry_data.get("put_side_stop", 0)
                # FIX #47: Restore all status flags (stopped/expired/skipped)
                restored_entry.call_side_stopped = call_stopped
                restored_entry.put_side_stopped = put_stopped
                restored_entry.call_side_expired = call_expired
                restored_entry.put_side_expired = put_expired
                restored_entry.call_side_skipped = call_skipped
                restored_entry.put_side_skipped = put_skipped
                # Directional-pivot close flags (directional_pivot, introduced 2026-05-01)
                restored_entry.call_side_pivot_closed = entry_data.get("call_side_pivot_closed", False)
                restored_entry.put_side_pivot_closed = entry_data.get("put_side_pivot_closed", False)
                # L-M3 double-book guard (2026-09-10) — see _save_state_to_disk.
                # Defaults False for a state file written before this field
                # existed, which is the pre-fix behaviour and therefore safe.
                restored_entry.call_side_pnl_booked_external = entry_data.get(
                    "call_side_pnl_booked_external", False)
                restored_entry.put_side_pnl_booked_external = entry_data.get(
                    "put_side_pnl_booked_external", False)
                # Fix #61: Restore merge flags
                restored_entry.call_side_merged = entry_data.get("call_side_merged", False)
                restored_entry.put_side_merged = entry_data.get("put_side_merged", False)
                restored_entry.open_commission = entry_data.get("open_commission", 0)
                restored_entry.close_commission = entry_data.get("close_commission", 0)
                restored_entry.call_only = call_only
                restored_entry.put_only = put_only
                # Fix #52: Restore contract count (default to current config if not saved)
                # v8 null-safe: dict.get returns None (not default) when key is present
                # with a null JSON value. `or` treats None, 0, and missing identically
                # and falls back to current config — contracts must be a positive int.
                restored_entry.contracts = entry_data.get("contracts") or self.contracts_per_entry

                if entry_data.get("trend_signal"):
                    try:
                        restored_entry.trend_signal = TrendSignal(entry_data["trend_signal"])
                    except ValueError:
                        pass

                # Fix #49: Restore override_reason for correct logging
                restored_entry.override_reason = entry_data.get("override_reason", None)
                # Restore per-entry realized P&L so post-restart bookings keep
                # summing to total_realized_pnl (which is itself restored).
                restored_entry.realized_pnl = entry_data.get("realized_pnl", 0.0)
                restored_entry.overlay_pnl_booked = entry_data.get("overlay_pnl_booked", False)
                # Fix #59: Restore EMA values for Trades tab logging
                restored_entry.ema_20_at_entry = entry_data.get("ema_20_at_entry", None)
                restored_entry.ema_40_at_entry = entry_data.get("ema_40_at_entry", None)
                # MKT-018: Restore early_closed marker
                restored_entry.early_closed = entry_data.get("early_closed", False)
                # MKT-033: Restore long salvage flags
                restored_entry.call_long_sold = entry_data.get("call_long_sold", False)
                restored_entry.put_long_sold = entry_data.get("put_long_sold", False)
                restored_entry.call_long_sold_revenue = entry_data.get("call_long_sold_revenue", 0.0)
                restored_entry.put_long_sold_revenue = entry_data.get("put_long_sold_revenue", 0.0)
                # MKT-036: Restore breach counts (NOT breach_time — conservative reset on restart)
                restored_entry.call_breach_count = entry_data.get("call_breach_count", 0)
                restored_entry.put_breach_count = entry_data.get("put_breach_count", 0)
                # MKT-041: Restore cushion recovery danger flags
                restored_entry.call_hit_danger = entry_data.get("call_hit_danger", False)
                restored_entry.put_hit_danger = entry_data.get("put_hit_danger", False)
                # Restore stop timestamps (for dashboard stop markers)
                restored_entry.call_stop_time = entry_data.get("call_stop_time", "")
                restored_entry.put_stop_time = entry_data.get("put_stop_time", "")
                restored_entry.close_time = entry_data.get("close_time", "")
                # Fill prices (for /entry display after restart)
                restored_entry.short_call_fill_price = entry_data.get("short_call_fill_price", 0)
                restored_entry.long_call_fill_price = entry_data.get("long_call_fill_price", 0)
                restored_entry.short_put_fill_price = entry_data.get("short_put_fill_price", 0)
                restored_entry.long_put_fill_price = entry_data.get("long_put_fill_price", 0)
                # Actual stop debit (for dashboard per-entry P&L accuracy)
                restored_entry.actual_call_stop_debit = entry_data.get("actual_call_stop_debit", 0.0)
                restored_entry.actual_put_stop_debit = entry_data.get("actual_put_stop_debit", 0.0)
                # v1.16.0: Restore skip reason for dashboard display
                restored_entry.skip_reason = entry_data.get("skip_reason", "")
                # 2026-07-31: restore the skip-vs-failure discriminator too, else a
                # mid-day restart would silently downgrade a FAILED card back to a
                # generic SKIPPED one.
                restored_entry.execution_failed = entry_data.get("execution_failed", False)
                # 2026-05-05: position IDs + UICs were silently dropped on
                # restore. In live mode the Saxo recovery path (the other
                # branch in _recover_positions_from_saxo) repopulates these
                # from the API; in dry mode the synthetic DRY_* IDs and the
                # option UICs are only persisted in this state file, so a
                # restart without restoring them left active_entries with no
                # position IDs and no UICs — the bot couldn't refresh
                # option prices, and the heartbeat counted Active=0 because
                # has_any_position fell through to all-None.
                restored_entry.short_call_position_id = entry_data.get("short_call_position_id")
                restored_entry.long_call_position_id = entry_data.get("long_call_position_id")
                restored_entry.short_put_position_id = entry_data.get("short_put_position_id")
                restored_entry.long_put_position_id = entry_data.get("long_put_position_id")
                restored_entry.short_call_uic = entry_data.get("short_call_uic")
                restored_entry.long_call_uic = entry_data.get("long_call_uic")
                restored_entry.short_put_uic = entry_data.get("short_put_uic")
                restored_entry.long_put_uic = entry_data.get("long_put_uic")
                # spread_value and total_credit are read-only @properties
                # derived from short/long prices and call/put credits — both
                # of those underlying fields ARE restored above (or
                # repopulated by the next price tick), so spread_value and
                # total_credit recover automatically. Don't try to set them
                # directly.
                # close_reason — set at close time (TP/BREACH/STOP/EXPIRED).
                # Without restoring it, the next state-save would write back
                # an empty string and the dashboard would lose the close-type
                # tag for entries that closed before the last bot restart.
                if "close_reason" in entry_data:
                    setattr(restored_entry, "close_reason", entry_data.get("close_reason") or "")

                # 06-04 audit: restore the persisted is_complete (saved at
                # close-tracking time) so a recovered entry with a side still
                # OPEN keeps is_complete=True and stays in active_entries. The
                # is_fully_done block below only UPGRADES it, never clobbers — a
                # live entry's is_complete was lost on restart, dropping the open
                # position from monitoring (belt-and-braces with the uic-aware
                # active_entries fix).
                restored_entry.is_complete = entry_data.get("is_complete", False)

                if is_fully_done:
                    restored_entry.is_complete = True
                    stopped_entries_restored += 1
                else:
                    # FIX #77: Entry has surviving sides — restore but don't mark complete.
                    # Settlement will process these sides as expired after market close.
                    surviving_entries_restored += 1

                self.daily_state.entries.append(restored_entry)

            # Update next_entry_index: use saved value if higher than entry-based calc
            # (MKT-021 ROC gate or MKT-011 skips may advance it beyond completed entries)
            saved_next_idx = saved_state.get("next_entry_index", 0)
            entry_based_idx = 0
            if self.daily_state.entries:
                max_entry_num = max(e.entry_number for e in self.daily_state.entries)
                entry_based_idx = max_entry_num  # Next entry is the one after max
            self._next_entry_index = max(entry_based_idx, saved_next_idx)

            logger.info(f"FIX #41: Loaded state file history - P&L: ${self.daily_state.total_realized_pnl:.2f}, "
                       f"entries_completed: {self.daily_state.entries_completed}, "
                       f"stopped_entries_restored: {stopped_entries_restored}, "
                       f"surviving_entries_restored: {surviving_entries_restored}, "
                       f"next_entry_index: {self._next_entry_index}")

            return True

        except Exception as e:
            logger.warning(f"Could not load state file history: {e}")
            return False

    def _reconcile_recovered_entries_with_broker(self) -> None:
        """F4.8 — cross-check state-file-recovered entries against the broker.

        After :meth:`_load_state_file_history` reconstructs today's
        entries, this verifies each still-tracked leg against the
        broker's actual open positions using the F4.4 conid→quantity
        machinery. Any leg the broker no longer shows open settled / was
        closed while the bot was down — :meth:`_handle_position_discrepancies`
        clears it and marks a vanished short side stopped.

        Uses ``_read_open_positions(strict=True)``: a fetch failure must
        NOT look like "everything closed" (that would wrongly wipe live
        legs), so on failure the cross-check is skipped and the
        state-file entries stand as-is.
        """
        try:
            open_positions = self._read_open_positions(strict=True)
        except Exception as e:
            logger.warning(
                f"POSITION RECOVERY: broker cross-check skipped — position "
                f"fetch failed ({type(e).__name__}: {e}). Entries restored "
                f"from the state file as-is."
            )
            return

        expected = self._expected_position_quantities()
        if not expected:
            return
        actual = self._actual_position_quantities(open_positions)
        discrepant = {
            conid: (exp_qty, actual.get(conid, 0))
            for conid, exp_qty in expected.items()
            if actual.get(conid, 0) != exp_qty
        }
        if discrepant:
            logger.warning(
                f"POSITION RECOVERY: {len(discrepant)} conid(s) differ from "
                f"the broker — reconciling tracked legs"
            )
            self._handle_position_discrepancies(discrepant)
            self._save_state_to_disk()

    def _recover_positions_from_saxo(self) -> bool:
        """Recover today's trading session after a bot restart.

        F4.8 — rewritten state-file-authoritative. HYDRA's own state
        file is the authoritative reconstruction of today's entries: it
        carries every field (strikes, credits, stop levels, status
        flags, instrument ids, contract counts, fill prices).
        :meth:`_load_state_file_history` rebuilds them directly. The
        broker is then the *reconciliation cross-check* — any leg the
        broker no longer shows open is marked closed.

        This replaces the former Saxo design that rebuilt entries by
        guessing their structure from whatever legs were live (the root
        cause of the Fix #65 / #67 recovery-bug history) and depended on
        the Position Registry. The method keeps its ``_from_saxo`` name
        only so the inherited MEIC ``__init__`` dispatches to this
        override; it no longer talks to Saxo. See
        ``docs/migration/F4_POSITION_FLOW_DESIGN.md`` §4b.

        Returns:
            True if at least one still-active entry was recovered,
            False if there is nothing to recover (a fresh session).
        """
        logger.info("=" * 60)
        logger.info("POSITION RECOVERY: reconstructing today's session from the state file...")
        logger.info("=" * 60)

        today = get_us_market_time().strftime("%Y-%m-%d")

        try:
            # Step 1 — authoritative entry reconstruction from the state
            # file. _load_state_file_history restores entries, realized
            # P&L, commission, counters, OHLC and pivot state, and only
            # accepts a file dated today.
            loaded = self._load_state_file_history()
            self.daily_state.date = today

            if not loaded or not self.daily_state.entries:
                logger.info("POSITION RECOVERY: no prior session for today — starting fresh")
                return False

            # Step 2 — (live only) cross-check the recovered legs against
            # the broker. In dry-run there is no broker truth to
            # reconcile against; the state file IS the truth.
            if not self.dry_run:
                self._reconcile_recovered_entries_with_broker()

            active = len(self.daily_state.active_entries)

            # Restore the state-machine state from the recovered entries.
            # CRITICAL: without this the bot stays at the __init__ default
            # (IDLE) after a mid-day restart — the main loop would never
            # enter _handle_monitoring and a challenged short would run
            # UNMONITORED. The pre-F4.8 recovery set this; the rewrite
            # must too.
            if active > 0:
                self.state = MEICState.MONITORING
            elif self._next_entry_index < len(self.entry_times):
                self.state = MEICState.WAITING_FIRST_ENTRY
            else:
                self.state = MEICState.DAILY_COMPLETE

            logger.info("=" * 60)
            logger.info(
                f"RECOVERY COMPLETE: {len(self.daily_state.entries)} entr(ies) "
                f"restored from the state file, {active} still active"
            )
            logger.info(f"  State: {self.state.value}")
            logger.info(f"  Realized P&L: ${self.daily_state.total_realized_pnl:.2f}")
            logger.info(f"  Next entry index: {self._next_entry_index}")
            logger.info("=" * 60)

            # Recovery alert (live only — dry-run restarts stay silent,
            # matching pre-F4.8 behavior).
            if active > 0 and not self.dry_run:
                _recovered_contracts = max(
                    (getattr(e, "contracts", 1)
                     for e in self.daily_state.active_entries),
                    default=self.contracts_per_entry,
                )
                self.alert_service.send_alert(
                    alert_type=AlertType.POSITION_OPENED,
                    title=f"{self.BOT_NAME} Position Recovery",
                    message=f"Recovered {active} active iron condor(s) from the state file",
                    priority=AlertPriority.MEDIUM,
                    details={
                        "entries_restored": len(self.daily_state.entries),
                        "active_entries": active,
                    },
                    contracts=_recovered_contracts,
                )

            self._save_state_to_disk()
            return active > 0

        except Exception as e:
            logger.error(f"Position recovery failed: {e}")
            import traceback
            logger.error(traceback.format_exc())
            self._log_safety_event("RECOVERY_ERROR", str(e), "Error")
            self.daily_state.date = get_us_market_time().strftime("%Y-%m-%d")
            return False
