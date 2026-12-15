"""StrangleStrategy — a 0DTE SPX short strangle (modularity-audit driver).

This is the concrete second strategy that proves the modularity work: it reuses
the base machinery (scheduling, monitoring loop, state, instrument params, the
market-data kernels) and only supplies what is genuinely strategy-specific via
the item-4b extension hooks.

What makes it different from the iron-condor family:
  - **2 naked legs, no protective wings** — a short call + a short put, both ~Nδ
    OTM. ``requires_protective_wings = False`` (item-6a) so the base never treats
    its intended shorts as a naked-short emergency.
  - **Undefined risk** — sized by broker margin, not the defined-risk floor
    (wired in a later step, S2).

Build status: registered, dry-run-RUNNABLE, and HARDENED in code. Live arming
is **gated on TWO independent keys** (G-UNLOCK, 2026-12-07): ``dry_run=false``
is deliberately NOT sufficient on its own — the operator must also set
``strategy.undefined_risk_live_ack`` to an exact sentinel naming the adopted
halt criteria, and sizing is capped at ``MAX_LIVE_CONTRACTS``. Any other
combination raises ``ConfigError`` before the base init touches the broker.
The §3 hardening is in place:
  - **S-CRIT-1**: ``_validate_pnl_sanity`` is overridden to validate the SHORT
    legs only, so the stop now fires (the base full-IC guard rejected every
    tick at long=0). Pinned by a stop-FIRES test.
  - **S-HIGH-2**: dry-run settlement now applies ITM intrinsic for a naked
    short (no more full-credit-profit mis-booking). Pinned by an ITM test.
  - **S2**: margin sizing uses a conservative naked floor
    (``min_buying_power_per_strangle``), not the defined-risk IC floor.
  - strikes are snapped to the chain; dry-run prices simulate shorts only;
    entries are labelled ``strangle`` (not Iron Condor).
A broker-authoritative ``what_if_naked_margin`` gate is also wired into
``_execute_entry`` as a precise secondary check on top of the conservative
floor. Remaining LIVE-enable gate (operator-owned): paper verification of the
naked path end-to-end and the deliberate dry_run→false flip.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional, Tuple

from bots.hydra.base_strategy import ConfigError, MEICState
from bots.hydra.order_types import BuySell
from bots.hydra.strategy import HydraIronCondorEntry, HydraStrategy
from shared.event_calendar import is_fomc_t_plus_one
from shared.market_hours import get_us_market_time

logger = logging.getLogger(__name__)


class StrangleStrategy(HydraStrategy):
    """0DTE SPX short strangle: two naked short legs at a symmetric OTM distance.

    Inherits HYDRA's scheduling / monitoring / state machinery and overrides only
    the strategy-defining hooks. ``requires_protective_wings = False`` is the
    crux — it tells the shared safety path (item-6a) that unhedged shorts are the
    position here, not an emergency to be auto-closed.
    """

    BOT_NAME = "STRANGLE"
    requires_protective_wings = False  # undefined-risk: naked shorts by design
    # A strangle has no long wings, so the base class's "E1-EN: full IC"
    # heartbeat line (written for a 4-leg iron condor) would misdescribe this
    # 2-leg naked structure. Cosmetic/log-only — mirrors GhauriMeanReversion's
    # identical override.
    _show_ic_schedule_in_heartbeat = False

    # ------------------------------------------------------------------
    # G-UNLOCK (2026-12-07): live arming requires TWO independent keys
    # ------------------------------------------------------------------
    # Replaces the unconditional dry-run lock. ``dry_run=false`` alone is
    # deliberately NOT sufficient to arm an undefined-risk seat: the operator
    # must ALSO set the acknowledgement below. Two reasons, both load-bearing:
    #
    #   1. ``config_variant_*.json`` is tracked in git and a fast-forward pull
    #      CAN overwrite it in place despite skip-worktree (CLAUDE.md § Config
    #      Files, verified 2026-08-19). A single-key arm is therefore one bad
    #      merge away from arming naked shorts. Two keys, one of which is an
    #      exact prose sentinel, cannot be set by accident or by copy-paste
    #      from a defined-risk variant's config.
    #   2. It makes the halt criteria a precondition in the artifact itself:
    #      the sentinel names the document the operator must have adopted.
    LIVE_ACK_KEY = "undefined_risk_live_ack"
    LIVE_ACK_SENTINEL = "G-3 halt criteria adopted; uncapped loss accepted"
    # Sizing is the ONLY real control on a structure with no loss cap
    # (G_HALT_CRITERIA.md §7). Arming above this requires a deliberate edit here,
    # not a config change.
    MAX_LIVE_CONTRACTS = 1

    def __init__(self, *args, **kwargs):
        """Construct, enforcing the undefined-risk live-arming gate.

        Item 10: all checks run BEFORE ``super().__init__`` so an illegal live
        construction never performs the base init's broker I/O.
        ``build_strategy`` calls ``cls(broker, config, trade_logger,
        dry_run=dry_run)``, so the config dict is ``args[1]``.
        """
        dry_run = bool(kwargs.get("dry_run", False))
        if not dry_run:
            cfg = args[1] if len(args) > 1 else kwargs.get("config")
            self._assert_live_arming_allowed(cfg)
        super().__init__(*args, **kwargs)
        # A detector that has never fired is indistinguishable from a broken one,
        # so say it is armed — in dry-run too — rather than relying on silence.
        logger.info(
            "GH3 detector armed: alert-only, threshold $%.0f unrealized LOSS per "
            "contract per naked side (it never closes anything).",
            self.GH3_LOSS_PER_CONTRACT,
        )
        # Defense-in-depth: dry_run could in principle be derived differently
        # downstream. If it resolved to live, re-run the identical gate against
        # the config the instance actually ended up with.
        if not getattr(self, "dry_run", False):
            self._assert_live_arming_allowed(getattr(self, "config", None))
            logger.warning(
                "STRANGLE ARMED LIVE — undefined risk, no protective wings. "
                "contracts_per_entry=%s. Halt criteria: docs/migration/"
                "G_HALT_CRITERIA.md (GH1-GH11). Sizing is the only cap.",
                self._configured_contracts(getattr(self, "config", None)),
            )

    @classmethod
    def _configured_contracts(cls, config) -> int:
        """Contracts per entry as configured, defaulting to 1 when unset."""
        if not isinstance(config, dict):
            return 1
        strategy_cfg = config.get("strategy")
        if not isinstance(strategy_cfg, dict):
            strategy_cfg = {}
        raw = strategy_cfg.get("contracts_per_entry", config.get("contracts_per_entry"))
        if raw is None:
            return 1
        try:
            return int(raw)
        except (TypeError, ValueError):
            # Unparseable sizing must not read as "1" and sail through the cap.
            raise ConfigError(
                f"StrangleStrategy: contracts_per_entry={raw!r} is not an integer; "
                "refusing to arm an undefined-risk seat on unreadable sizing."
            )

    @classmethod
    def _assert_live_arming_allowed(cls, config) -> None:
        """Raise ``ConfigError`` unless live arming is explicitly authorised.

        Checked in order so the error names the FIRST thing to fix.
        """
        if not isinstance(config, dict):
            raise ConfigError(
                "StrangleStrategy: cannot arm live without a config to verify "
                "the undefined-risk acknowledgement against."
            )
        strategy_cfg = config.get("strategy")
        if not isinstance(strategy_cfg, dict):
            strategy_cfg = {}
        ack = strategy_cfg.get(cls.LIVE_ACK_KEY, config.get(cls.LIVE_ACK_KEY))
        if ack != cls.LIVE_ACK_SENTINEL:
            raise ConfigError(
                "StrangleStrategy is an UNDEFINED-RISK strategy (naked shorts, no "
                "protective wings) and dry_run=false is NOT sufficient to arm it. "
                f"Set strategy.{cls.LIVE_ACK_KEY} to exactly "
                f"{cls.LIVE_ACK_SENTINEL!r} after adopting "
                "docs/migration/G_HALT_CRITERIA.md, or set dry_run=true. "
                f"(got {ack!r})"
            )
        contracts = cls._configured_contracts(config)
        if contracts > cls.MAX_LIVE_CONTRACTS:
            raise ConfigError(
                f"StrangleStrategy: contracts_per_entry={contracts} exceeds the "
                f"live cap of {cls.MAX_LIVE_CONTRACTS}. A naked strangle has no "
                "loss cap, so sizing is the only control (G_HALT_CRITERIA.md §7). "
                "Raising this is a deliberate code change, not a config change."
            )

    # ------------------------------------------------------------------
    # S-CRIT-1: naked-short stop — validate ONLY the shorts
    # ------------------------------------------------------------------

    def _validate_pnl_sanity(self, entry) -> Tuple[bool, str]:
        """A strangle has NO long wings, so the base full-IC sanity guard
        (which demands both legs of a side be non-zero) returns False every tick
        (``long_*_price`` is permanently 0.0) — and ``_check_stop_losses`` then
        ``continue``s, so the stop NEVER fires (undefined risk, no working stop).

        S-CRIT-1 fix: validate only the SHORT legs. A side is data-valid iff its
        short price is > 0 (the long is intentionally absent, not a data error).
        We deliberately keep NO min-loss-floor suppression here (mirrors L-H3): a
        large naked loss must stop FASTER, never be suppressed.
        """
        if not getattr(entry, "call_side_stopped", False) and entry.short_call_strike:
            if not entry.short_call_price:
                return False, "Strangle call short price is zero (skip stop this tick)"
        if not getattr(entry, "put_side_stopped", False) and entry.short_put_strike:
            if not entry.short_put_price:
                return False, "Strangle put short price is zero (skip stop this tick)"
        return True, "ok (strangle short-only sanity)"

    def _calculate_strikes(self, entry: HydraIronCondorEntry) -> bool:
        """Select the two short strikes — a short call and a short put at a
        symmetric ~target_delta OTM distance. No long wings (strikes left 0).

        Reuses the base 8δ-anchored OTM math and the instrument strike grid
        (``_snap_to_grid`` → ``self.strike_increment``), so it is instrument-
        and grid-agnostic for free. Returns True if both strikes were set.
        """
        spx = self.current_price
        if spx <= 0:
            logger.error("Strangle: cannot calculate strikes — no SPX price")
            return False

        vix = self.current_vix if self.current_vix > 0 else 15.0
        rounded_spx = self._snap_to_grid(spx)

        # Same 8-delta-anchored OTM distance as the iron-condor base, snapped to
        # the configured strike grid. Symmetric: a classic strangle places the
        # call and put the same distance OTM.
        base_distance_at_vix15 = 40  # ~8δ at VIX 15
        delta_adjustment = 8.0 / self.target_delta
        vix_factor = max(0.7, min(2.5, vix / 15.0))
        otm_distance = self._snap_to_grid(base_distance_at_vix15 * vix_factor * delta_adjustment)
        otm_distance = max(25, min(180, otm_distance))

        # Two naked shorts; no protective long wings.
        entry.short_call_strike = rounded_spx + otm_distance
        entry.short_put_strike = rounded_spx - otm_distance
        entry.long_call_strike = 0.0
        entry.long_put_strike = 0.0

        # MKT-045 (item 4): snap the two SHORTS to actual chain strikes so they
        # resolve to real conids. Off-grid strikes (the wider-spacing far-OTM
        # zone) resolve to conid=None → $0 dry credit / a live unwind. We snap
        # ONLY the shorts via the shared _snap_to_chain_strike primitive — the
        # full IC _snap_entry_strikes_to_chain re-derives a long from the spread
        # width, which would corrupt a naked strangle.
        self._snap_strangle_shorts_to_chain(entry)

        logger.info(
            f"STRANGLE strikes: SC {entry.short_call_strike:.0f} / "
            f"SP {entry.short_put_strike:.0f} (±{otm_distance:.0f}pt OTM, VIX {vix:.1f})"
        )
        return True

    def _snap_strangle_shorts_to_chain(self, entry: HydraIronCondorEntry) -> None:
        """Snap the two naked short strikes to the nearest actual chain strike
        (≤25pt). Shorts only — no long wings exist on a strangle."""
        expiry = self._get_todays_expiry()
        if not expiry:
            return
        candidates = []
        for base in (entry.short_call_strike, entry.short_put_strike):
            if base and base > 0:
                candidates.extend(float(base + d) for d in range(-15, 20, 5))
        try:
            call_map, put_map = self._read_option_chain(expiry, candidates)
        except Exception as exc:
            logger.warning(f"STRANGLE: chain snap read failed (non-fatal): {exc}")
            return
        if call_map and entry.short_call_strike:
            snap, _ = self._snap_to_chain_strike(entry.short_call_strike, call_map, max_snap=25)
            if snap and snap != entry.short_call_strike:
                logger.info(f"STRANGLE: snapped short call {entry.short_call_strike:.0f} → {snap:.0f}")
                entry.short_call_strike = snap
        if put_map and entry.short_put_strike:
            snap, _ = self._snap_to_chain_strike(entry.short_put_strike, put_map, max_snap=25)
            if snap and snap != entry.short_put_strike:
                logger.info(f"STRANGLE: snapped short put {entry.short_put_strike:.0f} → {snap:.0f}")
                entry.short_put_strike = snap

    def _estimate_short_premium(self, uic) -> float:
        """Per-contract premium (option points) of a short leg. 0.0 if the leg
        has no uic or no usable quote. Item 9: route through `_quote_mid`, which
        carries the L-M7 crossed-quote guard (never averages a bid>ask book) and
        the mid → last → mark fallback — so a crossed naked-short quote can't
        book a nonsense credit."""
        if not uic:
            return 0.0
        quote = self._read_option_quote(uic) or {}
        return float(self._quote_mid(quote) or 0.0)

    def _simulate_hydra_entry_prices(self, entry):
        """Item 8: dry-run price simulation for the two NAKED shorts ONLY. The
        base sim stamps a phantom non-zero ``long_*_price`` (×0.3) for the
        strangle's nonexistent long wings, understating the buy-back cost ~30%
        and corrupting the dry-run dataset. Simulate each short from its OWN
        credit; leave ``long_*_price`` at 0.0."""
        if not entry.entry_time:
            return
        try:
            hold_minutes = (get_us_market_time() - entry.entry_time).total_seconds() / 60
        except (TypeError, AttributeError):
            return
        decay_factor = max(0.1, 1 - (hold_minutes / 360))
        n = max(1, int(getattr(entry, "contracts", self.contracts_per_entry) or 1))
        if entry.short_call_strike:
            entry.short_call_price = (entry.call_spread_credit / (100 * n)) * decay_factor
            entry.long_call_price = 0.0
        if entry.short_put_strike:
            entry.short_put_price = (entry.put_spread_credit / (100 * n)) * decay_factor
            entry.long_put_price = 0.0

    def _simulate_entry(self, entry: HydraIronCondorEntry) -> bool:
        """Dry-run entry: resolve the two short conids, book the premium collected,
        and assign synthetic DRY ids — the strangle analogue of the base IC
        simulation (which requires long wings the strangle doesn't have).

        Credit is the sum of the two short premiums (no long debit — naked). The
        entry's spread-value / unrealized-pnl math collapses correctly because the
        unused long legs price at 0 (long_*_price stays 0.0).
        """
        expiry = self._get_todays_expiry()
        if not expiry:
            logger.error(f"[DRY RUN] Strangle: no expiry for entry #{entry.entry_number}")
            return False

        # Resolve the two short conids so heartbeat monitoring fetches real quotes.
        if entry.short_call_strike:
            entry.short_call_uic = self._get_option_uic(entry.short_call_strike, "Call", expiry) or 0
        if entry.short_put_strike:
            entry.short_put_uic = self._get_option_uic(entry.short_put_strike, "Put", expiry) or 0

        # Credit = premium collected on each naked short (per-contract × 100 × contracts).
        call_premium = self._estimate_short_premium(entry.short_call_uic)
        put_premium = self._estimate_short_premium(entry.short_put_uic)
        entry.call_spread_credit = call_premium * 100 * self.contracts_per_entry
        entry.put_spread_credit = put_premium * 100 * self.contracts_per_entry
        entry.short_call_fill_price = call_premium
        entry.short_put_fill_price = put_premium

        # Synthetic DRY ids for the two shorts (longs are unused).
        base_id = int(datetime.now().timestamp() * 1000)
        entry.short_call_position_id = f"DRY_{base_id}_SC"
        entry.short_put_position_id = f"DRY_{base_id}_SP"
        entry.is_complete = True

        logger.info(
            f"[DRY RUN] Simulated STRANGLE entry #{entry.entry_number}: "
            f"SC {entry.short_call_strike:.0f} (${entry.call_spread_credit:.2f}) / "
            f"SP {entry.short_put_strike:.0f} (${entry.put_spread_credit:.2f}), "
            f"total ${entry.total_credit:.2f}"
        )
        return True

    def _min_buying_power_per_unit(self) -> float:
        """S2: an SPX 0DTE naked strangle's SPAN/Reg-T margin is FAR larger than
        the defined-risk IC floor (~$5k/contract). Use a conservative naked
        floor (config ``min_buying_power_per_strangle``, default $30,000/contract)
        so the gate errs HIGH and never opens a strangle the account can't
        margin. (A precise per-order ``what_if_order`` gate is the remaining
        live-enable refinement — it needs the resolved conids, which aren't
        known at this pre-strike gate; tracked on the pre-enable checklist.)
        """
        cfg = getattr(self, "strategy_config", {}) or {}
        return float(cfg.get("min_buying_power_per_strangle", 30000.0))

    def _entry_margin(self, entry) -> float:
        """Capital a naked strangle ties up — BROKER MARGIN, not spread width.

        Taxonomy ``capital_basis="broker_margin"``. The base implementation
        computes ``spread_width x 100 x contracts`` and returns 0 when there is
        no width; a strangle's legs are permanently wingless, so the base would
        skip every entry and report capital 0. That is exactly what happened:
        G had ZERO ``daily_returns`` rows against 26 entries, so return-on-capital
        and average-capital-per-day could never be computed for it (D2).

        Preference order, most authoritative first:

        1. ``entry.margin_requirement`` — a real broker ``what_if_naked_margin``
           figure, when the S2 gate managed to obtain one for this entry.
        2. ``_min_buying_power_per_unit() x contracts`` — the conservative naked
           floor the strategy ALREADY sizes itself with
           (``min_buying_power_per_strangle``, default $30,000/contract).

        Using the same number the entry gate used means the reported
        return-on-capital is a return on the capital the strategy actually
        required, not a second, invented definition.
        """
        contracts = getattr(entry, "contracts", 1) or 1
        broker_margin = getattr(entry, "margin_requirement", None)
        try:
            if broker_margin is not None and float(broker_margin) > 0:
                return float(broker_margin)
        except (TypeError, ValueError):
            pass
        return float(self._min_buying_power_per_unit()) * contracts

    def _calculate_max_loss_catastrophic(self) -> float:
        """A naked strangle's loss if the stops fail is UNBOUNDED — return inf.

        Third instance of the same defect class as ``_entry_margin`` above: the
        base derives the figure from ``spread_width x 100 x contracts``, and a
        permanently wingless structure has no width. There the consequence was a
        capital of 0; here it is worse, because the arithmetic does not merely
        drop out, it produces a confident WRONG answer. With ``sw = 0`` the base
        computes ``0 - total_credit``, which is negative, and the closing
        ``max(0.0, ...)`` clamps it to **0.0** — so the live heartbeat printed
        ``Max Loss: $250 (stops) / $0 (no stops)`` against variant G's first real
        position on 2026-12-15. The ``$250`` is right (both stops firing costs
        $1,005 of stops against $755 of credit). The ``$0`` states that an
        undefined-risk naked short strangle cannot lose anything if its stops
        fail, which is the exact opposite of this strategy's defining risk, on
        the one seat in the fleet that places real orders.

        ``float("inf")`` is deliberate rather than some large sentinel: it is the
        true answer, it cannot be mistaken for a dollar figure, and it forces
        every consumer to handle it explicitly instead of silently rendering a
        number a reader would trust. Callers render it as ``UNBOUNDED``.

        ⚠️ Do NOT gate this on ``requires_protective_wings``. Variant H sets the
        same flag for the OPPOSITE reason (a LONG strangle: both legs bought, max
        loss is the debit and is bounded and known before entry), and the
        calendars set it too while overriding this method with their own debit.
        The flag means "no wings", not "unbounded"; only a wingless SHORT is
        unbounded. That is why this override lives on this class alone.

        Display-only: no persistence path reaches a database or the state file.
        ``_build_daily_summary`` computes its own ``max_loss_catastrophic`` from
        ``capital_deployed - total_credit`` and never calls this method, so the
        settlement row and every DB column are untouched.
        """
        if not self.daily_state.entries:
            return 0.0
        # A side that stopped, expired or was never placed carries no open naked
        # risk. Only a LIVE naked short is unbounded.
        for entry in self.daily_state.entries:
            for side in ("call", "put"):
                if getattr(entry, f"{side}_side_skipped", False):
                    continue
                if getattr(entry, f"{side}_side_stopped", False):
                    continue
                if getattr(entry, f"{side}_side_expired", False):
                    continue
                if getattr(entry, f"short_{side}_uic", None):
                    return float("inf")
        return 0.0

    def _calculate_stop_levels_hydra(self, entry: HydraIronCondorEntry) -> None:
        """Strangle stop policy: each naked short stops on ITS OWN credit + buffer.

        This is the key exit difference from the iron-condor base, which stops
        both sides on the *total* credit (the IC is managed as one unit). A
        strangle's two legs are independent naked positions, so the call stops
        when buying it back costs more than the call premium + buffer, and the
        put likewise on its own premium. Reuses the base buffer convention
        (`call_stop_buffer`/`put_stop_buffer` × contracts, regime-adjusted
        upstream) and the per-side MIN_STOP_LEVEL floor — only the credit basis
        differs (per-side, not total).
        """
        n = self.contracts_per_entry
        min_stop_level = 50.0 * n
        call_buf = self.call_stop_buffer * n
        put_buf = self.put_stop_buffer * n

        call_credit = max(entry.call_spread_credit, min_stop_level)
        put_credit = max(entry.put_spread_credit, min_stop_level)
        entry.call_side_stop = call_credit + call_buf
        entry.put_side_stop = put_credit + put_buf

        logger.info(
            f"STRANGLE stops (per-side): call ${entry.call_side_stop:.2f} "
            f"(credit ${call_credit:.2f} + buf ${call_buf:.2f}), put "
            f"${entry.put_side_stop:.2f} (credit ${put_credit:.2f} + buf ${put_buf:.2f})"
        )

    # ------------------------------------------------------------------
    # GH3: the stop-FAILURE backstop — ALERT ONLY, never acts
    # ------------------------------------------------------------------
    # docs/migration/G_HALT_CRITERIA.md GH3. Operator decision 2026-12-07:
    # alert-only, no automatic flatten. Rationale: automating a risk control at
    # the same moment the seat swaps is two changes at once, and B's §2-bis
    # measured that automating a halt there would have COST money. But a purely
    # manual tripwire is close to useless when RTH ends at 21:00 the operator's
    # local time, so the detector exists and speaks.
    #
    # ⚠️ THE QUANTITY IS A LOSS, NOT A COST-TO-CLOSE. On a credit structure the
    # two differ by the whole credit. Measured on G's 131 entries: the LOSS form
    # fires 0 times (peak ever $302.50) while the cost-to-close form would fire
    # on 6 put sides, every one a healthy high-credit day. See G_HALT_CRITERIA
    # §3.3 — and note that ``entry_mae_mfe.mae_value`` IS the cost-to-close
    # form, so it must never be read as a loss.
    GH3_LOSS_PER_CONTRACT = 1000.0

    def _check_stop_losses(self):
        """Inherited per-side stop logic, then the GH3 observation.

        Order is deliberate: ``super()`` refreshes prices via
        ``_batch_update_entry_prices()`` and may fire a stop, so GH3 reads the
        SAME tick's values and automatically skips a side that just stopped.
        """
        result = super()._check_stop_losses()
        try:
            self._check_gh3_naked_exposure()
        except Exception:
            # A monitoring detector must NEVER break the stop path. Logged, not
            # swallowed: a silent detector is indistinguishable from a safe market.
            logger.exception(
                "GH3 detector raised — stop monitoring itself is unaffected"
            )
        return result

    def _check_gh3_naked_exposure(self) -> None:
        """Warn when an OPEN naked side's unrealized loss crosses GH3.

        Never closes anything. Fires at most once per (date, entry, side).
        """
        state = getattr(self, "daily_state", None)
        entries = getattr(state, "active_entries", None)
        if not entries:
            return
        today = str(getattr(state, "date", "") or "")
        if getattr(self, "_gh3_fired_date", None) != today:
            self._gh3_fired = set()
            self._gh3_fired_date = today
        seen = self._gh3_fired

        for entry in entries:
            n = max(int(getattr(entry, "contracts", 1) or 1), 1)
            threshold = self.GH3_LOSS_PER_CONTRACT * n
            for side in ("call", "put"):
                if getattr(entry, side + "_side_stopped", False):
                    continue
                if not getattr(entry, "short_" + side + "_strike", 0):
                    continue
                value = getattr(entry, side + "_spread_value", 0.0) or 0.0
                if value <= 0:
                    # No usable quote this tick; the stop path's own DATA-003
                    # guard already reports the blindness.
                    # ⚠️ DEFENSIVE, NOT DECISIVE — verified by mutation
                    # 2026-12-07: removing this line changes no outcome, because
                    # with value <= 0 the loss is -credit, and a short premium's
                    # credit is never negative, so the threshold is unreachable.
                    # Kept so that a future refactor comparing ``value`` alone
                    # against the threshold cannot slip through; do NOT cite it
                    # as the thing that stops a missing quote from alerting.
                    continue
                credit = getattr(entry, side + "_spread_credit", 0.0) or 0.0
                loss = value - credit
                if loss < threshold:
                    continue
                key = (today, getattr(entry, "entry_number", 0), side)
                if key in seen:
                    continue
                seen.add(key)
                self._emit_gh3(entry, side, loss, threshold, value, credit, n)

    def _emit_gh3(self, entry, side, loss, threshold, value, credit, contracts) -> None:
        """One GH3 notification. CRITICAL when live; log-only in dry-run."""
        stop_at = getattr(entry, side + "_side_stop", 0.0) or 0.0
        detail = (
            "GH3 {s} side of E#{e}: unrealized loss ${loss:,.2f} >= "
            "${thr:,.2f} ({n}c x ${per:,.0f}) — cost-to-close ${v:,.2f} less "
            "credit ${c:,.2f}. The per-side stop triggers at ${stop:,.2f}, so "
            "reaching this means the STOP DID NOT EXECUTE."
        ).format(
            s=side.upper(),
            e=getattr(entry, "entry_number", "?"),
            loss=loss,
            thr=threshold,
            n=contracts,
            per=self.GH3_LOSS_PER_CONTRACT,
            v=value,
            c=credit,
            stop=stop_at,
        )
        if not getattr(self, "dry_run", True):
            logger.warning("%s FLATTEN THIS SIDE THROUGH THE BROKER.", detail)
            try:
                from shared.alert_service import AlertPriority, AlertType

                self.alert_service.send_alert(
                    alert_type=AlertType.CRITICAL_INTERVENTION,
                    title="GH3 NAKED {s} SIDE ${loss:,.0f} UNDER — FLATTEN NOW".format(
                        s=side.upper(), loss=loss
                    ),
                    message=(
                        detail
                        + "\n\nUndefined risk: there is no protective wing on this side."
                        + "\nACTION (GH3, docs/migration/G_HALT_CRITERIA.md): flatten "
                        + "this side through the broker NOW. Do not wait for the stop "
                        + "— the stop is what failed."
                        + "\nThis alert does NOT act. Nothing has been closed."
                    ),
                    priority=AlertPriority.CRITICAL,
                    contracts=contracts,
                )
            except Exception:
                logger.exception("GH3 alert failed to send — the WARNING above stands")
        else:
            # Dry-run: observable, but no alert noise about a simulated position.
            logger.warning("GH3-DRYRUN (no alert, simulated position) %s", detail)

    def _execute_entry(self, entry: HydraIronCondorEntry) -> bool:
        """Real-order entry: SELL the two naked shorts. No protective longs and
        no hedge-pairing — the strangle is undefined-risk by design (S1 keeps an
        unhedged short off the emergency path). On a partial fill the base
        unwinder closes whatever filled, aborting the entry cleanly.

        Credit on each side is the full short premium (no long debit). Mirrors
        the base IC placement primitives (`_place_option_order`,
        `_register_position`, `_unwind_partial_entry`) — only the leg set differs.
        """
        expiry = self._get_todays_expiry()
        if not expiry:
            logger.error("Strangle: could not determine expiry")
            return False
        if not (entry.short_call_strike and entry.short_put_strike):
            logger.error(
                f"Strangle entry #{entry.entry_number}: both short strikes "
                f"required (SC {entry.short_call_strike} / SP {entry.short_put_strike})"
            )
            return False

        # S2 precise margin gate: a broker-authoritative what_if on the two naked
        # shorts. This is a SECONDARY check on top of the conservative naked floor
        # (_min_buying_power_per_unit) that already passed in _check_buying_power —
        # it can ONLY add a rejection, so any what_if failure (None) falls back
        # safely to that floor. Resolve the short conids first (placement resolves
        # them too; this pre-resolve is cheap and chain-cached).
        try:
            if hasattr(self.broker, "what_if_naked_margin"):
                call_conid = self._get_option_uic(entry.short_call_strike, "Call", expiry)
                put_conid = self._get_option_uic(entry.short_put_strike, "Put", expiry)
                if call_conid and put_conid:
                    req_margin = self.broker.what_if_naked_margin([
                        {"conid": call_conid, "side": "SELL", "quantity": self.contracts_per_entry},
                        {"conid": put_conid, "side": "SELL", "quantity": self.contracts_per_entry},
                    ])
                    if req_margin is not None:
                        bal = self._read_account_balance() or {}
                        avail = bal.get("MarginAvailableForTrading")
                        if avail is not None and req_margin > float(avail):
                            logger.error(
                                "STRANGLE S2: broker what_if initial margin $%.2f > "
                                "available $%.2f — aborting entry #%s (precise naked-"
                                "margin gate)",
                                req_margin, float(avail), entry.entry_number,
                            )
                            return False
                        logger.info(
                            "STRANGLE S2: what_if initial margin $%.2f within available "
                            "— OK", req_margin,
                        )
        except Exception as exc:
            logger.warning("STRANGLE S2 what_if gate skipped (non-fatal): %s", exc)

        filled_legs = []
        try:
            logger.info(f"STRANGLE: selling Short Call at {entry.short_call_strike}")
            sc = self._place_option_order(
                strike=entry.short_call_strike, put_call="Call",
                buy_sell=BuySell.SELL, expiry=expiry,
                external_ref=f"{entry.strategy_id}_SC",
            )
            if not sc:
                raise Exception("Short Call order failed")
            entry.short_call_position_id = sc.get("position_id")
            entry.short_call_uic = sc.get("uic")
            entry.short_call_fill_price = sc.get("fill_price", 0)
            entry.short_call_mid_at_fill = sc.get("mid_at_fill", 0)
            entry.call_spread_credit = sc.get("credit", 0)  # naked: full premium, no long debit
            filled_legs.append(("short_call", entry.short_call_position_id, entry.short_call_uic))
            self._register_position(entry, "short_call")

            logger.info(f"STRANGLE: selling Short Put at {entry.short_put_strike}")
            sp = self._place_option_order(
                strike=entry.short_put_strike, put_call="Put",
                buy_sell=BuySell.SELL, expiry=expiry,
                external_ref=f"{entry.strategy_id}_SP",
            )
            if not sp:
                raise Exception("Short Put order failed")
            entry.short_put_position_id = sp.get("position_id")
            entry.short_put_uic = sp.get("uic")
            entry.short_put_fill_price = sp.get("fill_price", 0)
            entry.short_put_mid_at_fill = sp.get("mid_at_fill", 0)
            entry.put_spread_credit = sp.get("credit", 0)
            filled_legs.append(("short_put", entry.short_put_position_id, entry.short_put_uic))
            self._register_position(entry, "short_put")

            # Seed monitoring prices with the fills (overwritten each heartbeat).
            entry.short_call_price = entry.short_call_fill_price
            entry.short_put_price = entry.short_put_fill_price
            entry.is_complete = True
            logger.info(
                f"STRANGLE entry #{entry.entry_number} complete: "
                f"call ${entry.call_spread_credit:.2f}, put ${entry.put_spread_credit:.2f}"
            )
            return True

        except Exception as e:
            logger.error(f"Strangle entry failed at leg {len(filled_legs) + 1}: {e}")
            # No naked-short emergency: requires_protective_wings=False means an
            # unhedged short is expected here; just unwind whatever filled.
            self._unwind_partial_entry(filled_legs, entry)
            return False

    def _strangle_pre_entry_gates(self, entry_num: int) -> Optional[str]:
        """Run the shared pre-entry gates (reusing the base check helpers) and
        return a skip/delay string if any blocks, else None. Mirrors HYDRA's gate
        sequence + side effects, minus the IC-specific conditional/credit logic.

        (The base `_initiate_entry` keeps these gates inline; deduplicating them
        into a shared helper on MEICStrategy is a later, paper-verified refactor.
        Reusing the *helpers* here keeps the gate LOGIC single-sourced.)
        """
        if self._has_orphaned_orders():
            logger.error(f"Strangle entry #{entry_num} blocked by orphaned orders")
            self._next_entry_index += 1
            return f"Entry #{entry_num} skipped - orphaned orders blocking"

        is_halted, halt_reason = self._check_market_halt()
        if is_halted:
            # A halt is a DELAY (retry later), not a skip — do NOT advance the index.
            return f"Entry #{entry_num} delayed - {halt_reason}"

        has_bp, bp_message = self._check_buying_power()
        if not has_bp:
            self.daily_state.entries_skipped += 1
            self._next_entry_index += 1
            self._record_skipped_entry(entry_num, f"Insufficient margin: {bp_message}", send_alert=False)
            return f"Entry #{entry_num} skipped - {bp_message}"

        whipsaw_reason = self._check_whipsaw_filter()
        if whipsaw_reason:
            self.daily_state.entries_skipped += 1
            self._next_entry_index += 1
            self._record_skipped_entry(entry_num, whipsaw_reason, send_alert=True)
            return f"Entry #{entry_num} skipped - {whipsaw_reason}"

        if (self.fomc_t1_skip_enabled and is_fomc_t_plus_one() and not self._force_normal_day()):
            self.daily_state.entries_skipped += 1
            self._next_entry_index += 1
            self._record_skipped_entry(entry_num, "FOMC T+1 blackout", send_alert=True)
            return f"Entry #{entry_num} skipped - FOMC T+1 blackout"

        return None

    def _initiate_entry(self) -> str:
        """Strangle entry orchestration: shared gates → strikes → place → book.

        Deliberately simpler than HYDRA's IC `_initiate_entry`: a strangle always
        places both naked legs (no one-sided conversion, no MKT-011 spread-credit
        gate, no conditional E6). v1 is single-attempt (no retry loop). Reuses the
        base bookkeeping verbatim (entry tracking, 2-leg commission, stop levels,
        state-save, Sheets/DB logging).
        """
        entry_num = self._next_entry_index + 1
        logger.info(f"STRANGLE: initiating entry #{entry_num}")

        gate = self._strangle_pre_entry_gates(entry_num)
        if gate is not None:
            return gate

        self._entry_in_progress = True
        self.state = MEICState.ENTRY_IN_PROGRESS
        try:
            entry = HydraIronCondorEntry(entry_number=entry_num)
            # Item 6: structure discriminator so logging/DB/analytics label this a
            # 'strangle', not an Iron Condor with phantom 0.0 long wings.
            entry.structure = "strangle"
            # Audit S-HIGH-1: stamp contracts (the IC path does this) — credits,
            # commission, stops, spread_value and reconciliation all scale by it.
            entry.contracts = self.contracts_per_entry
            entry.strategy_id = f"strangle_{get_us_market_time().strftime('%Y%m%d')}_{entry_num:03d}"

            if not self._calculate_strikes(entry):
                self.daily_state.entries_skipped += 1
                self._next_entry_index += 1
                self._record_skipped_entry(entry_num, "strangle: strike calculation failed", send_alert=False)
                return f"Entry #{entry_num} skipped - strike calculation failed"

            success = self._simulate_entry(entry) if self.dry_run else self._execute_entry(entry)
            if not success:
                self.daily_state.entries_failed += 1
                # 2026-07-31: see _record_failed_entry's docstring — this is the
                # same class of gap fixed in the main strategy.py entry path.
                # Strangle is currently unused/dry-run-locked (not wired to a
                # live variant), fixed here for consistency.
                self._record_failed_entry(
                    entry_num, "strangle: placement unsuccessful", used_retry_loop=False
                )
                self._next_entry_index += 1
                return f"Entry #{entry_num} failed - placement unsuccessful"

            entry.entry_time = get_us_market_time()
            entry.is_complete = True
            self.daily_state.entries.append(entry)
            self.daily_state.entries_completed += 1
            self.daily_state.total_credit_received += entry.total_credit
            # Two naked legs (no long wings) → 2-leg open commission.
            entry.open_commission = 2 * self.commission_per_leg * self.contracts_per_entry
            self.daily_state.total_commission += entry.open_commission

            self._calculate_stop_levels_hydra(entry)
            self._save_state_to_disk()      # persist before logging (crash-window guard)
            self._log_entry(entry)
            entry._spx_at_entry = self.current_price
            self._record_entry_to_db(entry)
            self._next_entry_index += 1

            return (
                f"Entry #{entry_num} placed: STRANGLE "
                f"SC {entry.short_call_strike:.0f} / SP {entry.short_put_strike:.0f}, "
                f"credit ${entry.total_credit:.2f}"
            )
        finally:
            self._entry_in_progress = False
            self.state = MEICState.MONITORING
