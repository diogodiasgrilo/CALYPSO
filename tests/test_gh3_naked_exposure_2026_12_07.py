"""GH3 — the stop-FAILURE backstop on variant G. ALERT ONLY, never acts.

docs/migration/G_HALT_CRITERIA.md GH3: an OPEN naked side whose unrealized LOSS
exceeds $1,000/contract means the per-side stop (which triggers at
credit + buffer, i.e. $75-$250) DID NOT EXECUTE. Operator decision 2026-12-07:
alert-only, no automatic flatten.

Two properties carry the whole thing, and both are pinned with controls:

  1. THE QUANTITY IS A LOSS, NOT A COST-TO-CLOSE. On a credit structure they
     differ by the whole credit. Measured on G's 131 entries: the loss form
     fires 0 times (peak ever $302.50); the cost-to-close form would fire on 6
     put sides, every one a HEALTHY high-credit day. The real 2026-11-19 E#1
     put is used verbatim as that control.
  2. THE DETECTOR MUST NEVER BREAK THE STOP PATH, and must never be silent
     about its own failure — a silent detector is indistinguishable from a safe
     market.

Expected production firing rate is ZERO, which is exactly why these tests make
it fire rather than resting on silence as evidence it works.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bots.hydra.strangle_strategy import StrangleStrategy
from bots.hydra.strategy import HydraStrategy

THRESH = StrangleStrategy.GH3_LOSS_PER_CONTRACT


def make_entry(
    *,
    entry_number=1,
    contracts=1,
    call_value=0.0,
    call_credit=0.0,
    put_value=0.0,
    put_credit=0.0,
    call_stopped=False,
    put_stopped=False,
    short_call_strike=7400.0,
    short_put_strike=7200.0,
):
    return SimpleNamespace(
        entry_number=entry_number,
        contracts=contracts,
        call_spread_value=call_value,
        call_spread_credit=call_credit,
        put_spread_value=put_value,
        put_spread_credit=put_credit,
        call_side_stopped=call_stopped,
        put_side_stopped=put_stopped,
        short_call_strike=short_call_strike,
        short_put_strike=short_put_strike,
        call_side_stop=500.0,
        put_side_stop=500.0,
    )


def make_strategy(entries, *, dry_run=False, date="2026-12-07"):
    """A bare StrangleStrategy with only what GH3 reads. No broker, no init."""
    s = StrangleStrategy.__new__(StrangleStrategy)
    s.dry_run = dry_run
    s.daily_state = SimpleNamespace(active_entries=list(entries), date=date)
    s.alert_service = MagicMock()
    return s


# ---------------------------------------------------------------------------
# 1. It fires on a genuine runaway naked side
# ---------------------------------------------------------------------------

class TestFiresOnRealExposure:
    def test_put_side_past_threshold_alerts_critical(self):
        s = make_strategy([make_entry(put_value=1500.0, put_credit=400.0)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 1
        kw = s.alert_service.send_alert.call_args.kwargs
        from shared.alert_service import AlertPriority, AlertType
        assert kw["alert_type"] is AlertType.CRITICAL_INTERVENTION
        assert kw["priority"] is AlertPriority.CRITICAL

    def test_call_side_fires_independently(self):
        s = make_strategy([make_entry(call_value=1400.0, call_credit=300.0)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 1
        assert "CALL" in s.alert_service.send_alert.call_args.kwargs["title"]

    def test_both_sides_fire_separately(self):
        s = make_strategy([make_entry(
            call_value=1400.0, call_credit=200.0,
            put_value=1400.0, put_credit=200.0)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 2

    def test_exactly_at_threshold_fires(self):
        s = make_strategy([make_entry(put_value=THRESH + 100.0, put_credit=100.0)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 1

    def test_message_says_the_stop_failed_and_that_nothing_was_closed(self):
        s = make_strategy([make_entry(put_value=1500.0, put_credit=400.0)])
        s._check_gh3_naked_exposure()
        msg = s.alert_service.send_alert.call_args.kwargs["message"]
        assert "STOP DID NOT EXECUTE" in msg
        assert "does NOT act" in msg and "Nothing has been closed" in msg

    def test_threshold_scales_with_contracts(self):
        """A 2-contract side must need 2x the loss."""
        under = make_strategy([make_entry(
            contracts=2, put_value=1500.0, put_credit=0.0)])     # loss 1500 < 2000
        under._check_gh3_naked_exposure()
        assert under.alert_service.send_alert.call_count == 0
        over = make_strategy([make_entry(
            contracts=2, put_value=2100.0, put_credit=0.0)])     # loss 2100 >= 2000
        over._check_gh3_naked_exposure()
        assert over.alert_service.send_alert.call_count == 1


# ---------------------------------------------------------------------------
# 2. THE UNITS CONTROL — real production data
# ---------------------------------------------------------------------------

class TestLossNotCostToClose:
    """2026-11-19 E#1 put, verbatim from variant G's database:
         put_credit            $1,555.00
         MAX(put_spread_value) $1,625.00   (== entry_mae_mfe.mae_value)
         actual unrealized loss   $70.00
         realized outcome        -$195.00
    A cost-to-close rule at $1,000 fires here. A LOSS rule does not. It was a
    healthy high-credit day.
    """

    REAL_CREDIT = 1555.0
    REAL_PEAK_VALUE = 1625.0

    def test_the_real_high_credit_day_does_not_fire(self):
        s = make_strategy([make_entry(
            put_value=self.REAL_PEAK_VALUE, put_credit=self.REAL_CREDIT)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 0, (
            "GH3 fired on 2026-11-19 E#1 put, where the position was $70 under "
            "water on a day it collected $1,555 of premium — the detector is "
            "reading cost-to-close as a loss"
        )

    def test_mutation_control_cost_to_close_form_would_false_alarm(self):
        """Reintroduce the defect: compare VALUE against the threshold."""
        s = make_strategy([make_entry(
            put_value=self.REAL_PEAK_VALUE, put_credit=self.REAL_CREDIT)])
        assert self.REAL_PEAK_VALUE >= THRESH, (
            "MUTATION CONTROL: the real peak cost-to-close no longer exceeds the "
            "threshold, so test_the_real_high_credit_day_does_not_fire would pass "
            "even against a cost-to-close implementation"
        )
        # And the loss form is far below it — the two really do disagree here.
        assert (self.REAL_PEAK_VALUE - self.REAL_CREDIT) < THRESH

    def test_a_big_credit_does_not_mask_a_real_loss(self):
        """The complement: high credit must not make the detector blind."""
        s = make_strategy([make_entry(put_value=2700.0, put_credit=1555.0)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 1


# ---------------------------------------------------------------------------
# 3. Skips that must hold
# ---------------------------------------------------------------------------

class TestSkips:
    def test_a_stopped_side_does_not_fire(self):
        s = make_strategy([make_entry(
            put_value=1500.0, put_credit=0.0, put_stopped=True)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 0

    def test_a_missing_quote_does_not_alert(self):
        """A tick with no usable quote must not produce a CRITICAL.

        ⚠️ This is a BEHAVIOURAL property, and the ``value <= 0`` guard in the
        implementation is NOT what delivers it: mutation 2026-12-07 showed that
        deleting that guard fails nothing, because with value <= 0 the loss is
        -credit and a short premium's credit is never negative. The property
        holds arithmetically. Recorded so nobody reads this test as evidence
        that the guard is load-bearing — it is belt-and-braces for a future
        refactor, which is the honest claim for it.
        """
        s = make_strategy([make_entry(put_value=0.0, put_credit=1555.0)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 0

    def test_absent_strike_is_skipped(self):
        s = make_strategy([make_entry(
            put_value=1500.0, put_credit=0.0, short_put_strike=0)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 0

    def test_no_entries_is_a_noop(self):
        s = make_strategy([])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 0

    def test_normal_exposure_is_silent(self):
        """G's measured worst-ever peak unrealized loss is $302.50."""
        s = make_strategy([make_entry(put_value=700.0, put_credit=397.5)])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 0


# ---------------------------------------------------------------------------
# 4. Dedup, and the day boundary
# ---------------------------------------------------------------------------

class TestDedup:
    def test_repeated_ticks_alert_once(self):
        e = make_entry(put_value=1500.0, put_credit=0.0)
        s = make_strategy([e])
        for _ in range(25):
            s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 1

    def test_a_new_day_can_alert_again(self):
        e = make_entry(put_value=1500.0, put_credit=0.0)
        s = make_strategy([e])
        s._check_gh3_naked_exposure()
        s.daily_state.date = "2026-12-08"
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 2

    def test_separate_entries_alert_separately(self):
        s = make_strategy([
            make_entry(entry_number=1, put_value=1500.0, put_credit=0.0),
            make_entry(entry_number=2, put_value=1500.0, put_credit=0.0),
        ])
        s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 2

    def test_mutation_control_no_dedup_would_be_caught(self):
        """Without the seen-set, 25 ticks send 25 CRITICAL alerts."""
        e = make_entry(put_value=1500.0, put_credit=0.0)
        s = make_strategy([e])
        for _ in range(25):
            s._gh3_fired = set()        # simulate the missing memo
            s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 25, (
            "MUTATION CONTROL: clearing the memo did not produce repeat alerts — "
            "test_repeated_ticks_alert_once would not catch a missing dedup"
        )


# ---------------------------------------------------------------------------
# 5. It is ALERT-ONLY, and it cannot break the stop path
# ---------------------------------------------------------------------------

class TestAlertOnlyAndNonFatal:
    def test_it_never_closes_anything(self):
        """No close/flatten/stop-execution call may appear on the strategy."""
        e = make_entry(put_value=1500.0, put_credit=0.0)
        s = make_strategy([e])
        for name in ("_execute_stop_loss", "_close_position_with_retry",
                     "_close_leg_order", "_unwind_partial_entry"):
            setattr(s, name, MagicMock(side_effect=AssertionError(
                f"GH3 called {name} — it must be ALERT-ONLY")))
        s._check_gh3_naked_exposure()
        assert e.put_side_stopped is False
        assert s.alert_service.send_alert.call_count == 1

    def test_dry_run_logs_but_does_not_alert(self, caplog):
        s = make_strategy([make_entry(put_value=1500.0, put_credit=0.0)],
                          dry_run=True)
        with caplog.at_level(logging.WARNING):
            s._check_gh3_naked_exposure()
        assert s.alert_service.send_alert.call_count == 0
        assert "GH3-DRYRUN" in caplog.text

    def test_a_raising_detector_does_not_break_the_stop_path(self, monkeypatch, caplog):
        """The stop monitor's result must survive a detector that blows up."""
        monkeypatch.setattr(HydraStrategy, "_check_stop_losses",
                            lambda self: "STOP-RESULT", raising=False)
        s = StrangleStrategy.__new__(StrangleStrategy)
        monkeypatch.setattr(StrangleStrategy, "_check_gh3_naked_exposure",
                            lambda self: (_ for _ in ()).throw(RuntimeError("boom")))
        with caplog.at_level(logging.ERROR):
            assert s._check_stop_losses() == "STOP-RESULT"
        assert "GH3 detector raised" in caplog.text, (
            "the detector failed silently — a silent detector is "
            "indistinguishable from a safe market"
        )

    def test_a_failing_alert_still_leaves_the_warning(self, caplog):
        s = make_strategy([make_entry(put_value=1500.0, put_credit=0.0)])
        s.alert_service.send_alert.side_effect = RuntimeError("telegram down")
        with caplog.at_level(logging.WARNING):
            s._check_gh3_naked_exposure()
        assert "FLATTEN THIS SIDE" in caplog.text
        assert "GH3 alert failed to send" in caplog.text

    def test_the_stop_logic_still_runs_and_its_result_is_returned(self, monkeypatch):
        """GH3 must not shadow or replace the inherited stop decision."""
        calls = []
        monkeypatch.setattr(HydraStrategy, "_check_stop_losses",
                            lambda self: (calls.append(1), "FIRED")[1], raising=False)
        s = StrangleStrategy.__new__(StrangleStrategy)
        s.dry_run = True
        s.daily_state = SimpleNamespace(active_entries=[], date="2026-12-07")
        s.alert_service = MagicMock()
        assert s._check_stop_losses() == "FIRED"
        assert calls == [1]


# ---------------------------------------------------------------------------
# 6. The threshold matches the adopted criteria
# ---------------------------------------------------------------------------

class TestThresholdMatchesTheAdoptedDoc:
    def test_threshold_is_one_thousand_per_contract(self):
        assert StrangleStrategy.GH3_LOSS_PER_CONTRACT == 1000.0

    def test_the_doc_states_the_same_number_and_the_loss_quantity(self):
        from pathlib import Path
        doc = (Path(__file__).resolve().parents[1]
               / "docs" / "migration" / "G_HALT_CRITERIA.md").read_text()
        assert "**−$1,000**" in doc
        assert "unrealized **LOSS**" in doc
        assert "LOSS, not cost-to-close" in doc
