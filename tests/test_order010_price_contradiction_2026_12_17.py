"""ORDER-010-PRICE: a zero-fill order record that names a fill PRICE has filled.

2026-12-15, the live paper seat's FIRST week as an undefined-risk naked
strangle. Variant g, entry #2, Put 6895 / conid 953588952:

    11:16:07  Attempt 1: LIMIT @ $3.30                  (rung 1)
    11:16:47  Cancelling working order 1760501598 (0/1 filled)
    11:16:53  Attempt 2: LIMIT @ $3.20                  (rung 2)
    11:16:55  OK Filled Put 6895 1/1 @ avg $3.20         (booked ONE)
              ... the broker held TWO, avg cost $3.2339 ...
    11:32:12  POS-003: conid 953588952 expected -1, broker shows -2
              QTY-LEDGER: est $323.39 of premium OUTSIDE the booked record

Order 1760501598 reports -- still, when read back days later --
``filledQuantity: 0.0, totalSize: 0.0, sizeAndFills: '0/0', Cancelled`` while
carrying ``avgPrice: '3.30'``. It says it filled nothing AND names the price it
filled at. The cancel at 11:16:47 was a faithful read of a record that lied,
rung 2 then doubled a position nothing was tracking, and for ~17 minutes an
undefined-risk short sat on the live account with no stop monitoring it.

Every existing guard was structurally blind to it:

* MONOTONIC (2026-11-10) preserves a high-water mark. This order never reports
  a non-zero count -- 0 -> 0 -> Cancelled -- so there is no mark to preserve.
* ``_build_fill_result_dict``'s sibling guard keys on ``status == "filled"``.
  This record says ``Cancelled``.
* The A2 position check read ``+0`` twice, including a deferred pass 120s
  later, because the IBKR position feed lagged (2m40s measured that day).

The fix reads the one field in the record that cannot be faked. It does NOT
guess a quantity -- a price proves something executed, never how much -- so it
fails closed: no further rung, no remainder sized, the order orphaned and the
leg aborted for reconciliation, which is the detector that actually worked.

Effect on the real incident: a CRITICAL at 11:16:50 instead of a HIGH at
11:32:12 (~15 minutes earlier) and the broker left at -1 instead of -2.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bots.hydra.base_strategy import MEICStrategy  # noqa: E402
from bots.hydra.order_types import BuySell  # noqa: E402


# The real record, verbatim from the 2026-12-15 read-back.
THE_RECORD = {
    "order_id": "1760501598",
    "status": "Cancelled",
    "filledQuantity": 0.0,
    "totalSize": 0.0,
    "sizeAndFills": "0/0",
    "avgPrice": "3.30",
}

# The same shape with the price absent: an HONEST zero-fill cancel. 255 of
# these were measured over the retained logs; they must keep working or we
# stop placing entries at all.
AN_HONEST_ZERO = {
    "order_id": "1760501598",
    "status": "Cancelled",
    "filledQuantity": 0.0,
    "totalSize": 0.0,
    "sizeAndFills": "0/0",
}


class TestTheHelper:
    def test_the_real_2026_12_15_record_is_flagged(self):
        price = MEICStrategy._fill_price_contradicts_count(THE_RECORD, 0)
        assert price == 3.30, (
            "the record names avgPrice 3.30 while reporting 0 filled; that "
            "contradiction is the whole signal")

    def test_an_honest_zero_fill_cancel_is_NOT_flagged(self):
        assert MEICStrategy._fill_price_contradicts_count(AN_HONEST_ZERO, 0) is None

    def test_a_positive_count_means_the_price_CORROBORATES(self):
        """Not a contradiction: we already believe it filled 5."""
        rec = dict(THE_RECORD, filledQuantity=5.0)
        assert MEICStrategy._fill_price_contradicts_count(rec, 5) is None

    def test_the_monotonic_fallback_is_not_disturbed(self):
        """2026-11-10 shape: observed 5, cancelled status says 0, price present.
        counted is the preserved 5, so this must NOT fail closed."""
        assert MEICStrategy._fill_price_contradicts_count(THE_RECORD, 5) is None

    def test_every_price_key_spelling_ibkr_uses(self):
        for key in ("avg_fill_price", "avgPrice", "average_price", "avgFillPrice"):
            rec = {"status": "Cancelled", "filled_quantity": 0, key: "1.25"}
            assert MEICStrategy._fill_price_contradicts_count(rec, 0) == 1.25, key

    def test_a_zero_or_blank_price_is_not_a_fill(self):
        for bad in (0, 0.0, "0", "", None, "not-a-number", "-1"):
            rec = {"status": "Cancelled", "filled_quantity": 0, "avgPrice": bad}
            assert MEICStrategy._fill_price_contradicts_count(rec, 0) is None, bad

    def test_an_empty_or_missing_status_is_not_a_fill(self):
        assert MEICStrategy._extract_fill_price({}) is None
        assert MEICStrategy._extract_fill_price(None) is None
        assert MEICStrategy._fill_price_contradicts_count({}, None) is None

    def test_a_count_of_None_still_consults_the_price(self):
        """A thin status with no quantity field at all: terminal is None, and
        the price must still be read rather than treated as 'counted'."""
        assert MEICStrategy._fill_price_contradicts_count(THE_RECORD, None) == 3.30

    def test_the_key_list_matches_ib_client(self):
        """Pinned so the two cannot drift: a spelling added there and not here
        would reopen the bug."""
        import inspect
        from shared import ib_client
        src = inspect.getsource(ib_client._build_fill_result_dict)
        for key in ("avg_fill_price", "avgPrice", "average_price", "avgFillPrice"):
            assert f'"{key}"' in src or f"'{key}'" in src, key


def _settle_stub(statuses):
    class _Stub:
        ORDER_SETTLE_TIMEOUT_S = 0.3
        ORDER_SETTLE_POLL_S = 0.01
        _extract_filled_quantity = staticmethod(MEICStrategy._extract_filled_quantity)
        _extract_fill_price = staticmethod(MEICStrategy._extract_fill_price)
        _fill_price_contradicts_count = classmethod(
            MEICStrategy._fill_price_contradicts_count.__func__)
        _await_terminal_fill = MEICStrategy._await_terminal_fill

        def __init__(self, seq):
            self._seq = list(seq)

        def _get_order_status(self, order_id):
            return self._seq.pop(0) if self._seq else {}
    return _Stub(statuses)


class TestAwaitTerminalFill:
    """The STRICT branch (a partial already banked) must fail closed too."""

    def test_a_terminal_status_that_contradicts_itself_is_NOT_settled(self):
        s = _settle_stub([THE_RECORD])
        filled, settled = s._await_terminal_fill("1760501598", 0,
                                                 cancel_confirmed=True)
        assert settled is False, (
            "Cancelled + avgPrice 3.30 + 0 filled must refuse to settle; a "
            "terminal status alone is not enough when the record lies")
        assert filled == 0

    def test_an_honest_terminal_zero_IS_settled(self):
        """CONTROL for the above: identical record, price removed."""
        s = _settle_stub([AN_HONEST_ZERO])
        filled, settled = s._await_terminal_fill("1760501598", 0,
                                                 cancel_confirmed=True)
        assert settled is True and filled == 0

    def test_a_banked_partial_with_a_price_still_settles(self):
        """fallback=5 is preserved by MONOTONIC, so the price corroborates it
        and the remainder may be sized. Narrow scope is deliberate."""
        s = _settle_stub([THE_RECORD])
        filled, settled = s._await_terminal_fill("1760501598", 5,
                                                 cancel_confirmed=True)
        assert (filled, settled) == (5, True)

    def test_a_real_full_fill_is_unaffected(self):
        s = _settle_stub([{"status": "Filled", "filled_quantity": 7,
                           "avgPrice": "1.10"}])
        assert s._await_terminal_fill("x", 0, cancel_confirmed=True) == (7, True)


# ---------------------------------------------------------------------------
# The ELSE branch -- the path the real incident actually took (rung 1, nothing
# banked yet, so snapshot == 0 and filled_so_far == 0). Driven through the REAL
# _place_option_order_ib rung loop, not a reimplementation of it.
# ---------------------------------------------------------------------------

class _S(MEICStrategy):
    def _calculate_strikes(self, *a, **k): raise NotImplementedError
    def _check_stop_losses(self, *a, **k): raise NotImplementedError
    def _initiate_entry(self, *a, **k): raise NotImplementedError


def _rig(status_after_cancel):
    """Variant g's entry #2 put, rung 1: placed, not reported filled, cancelled."""
    s = _S.__new__(_S)
    s.dry_run = False
    s.broker = MagicMock()
    s.contracts_per_entry = 1
    s.alert_service = MagicMock()
    s.orphaned = []
    s.flattened = []
    s.placed = []

    s._read_option_chain = lambda expiry, strikes: ({}, {6895.0: 953588952})
    s._validate_order_size = lambda *a, **k: (True, None)
    s._net_qty_at_conid = lambda **k: 0
    s._read_open_positions = lambda *a, **k: []
    s._entry_checkpoint = lambda where: None
    s._read_option_quote = lambda conid: {"bid": 3.30, "ask": 3.40, "mid": 3.35}
    s._monitor_fill_slippage = lambda **k: None
    s._add_orphaned_order = lambda oid: s.orphaned.append(oid)
    s._flatten_accumulated_partial = lambda *a, **k: s.flattened.append(a)
    s._cancel_order = lambda oid: True
    s._get_order_status = lambda oid: status_after_cancel

    def _place(**kw):
        s.placed.append(kw)
        if len(s.placed) == 1:
            # Rung 1: IBKR reports nothing filled. (It had filled at $3.30.)
            return {"filled": False, "filled_quantity": 0,
                    "order_id": "1760501598"}
        # Rung 2, as it really went on 2026-12-15: fills at $3.20.
        return {"filled": True, "order_id": "rung2", "fill_price": 3.20}
    s._place_leg_order = _place
    return s


class TestTheRungLoop:
    def test_the_2026_12_15_record_stops_the_second_rung(self):
        s = _rig(THE_RECORD)
        result = s._place_option_order_ib(
            strike=6895.0, put_call="Put", buy_sell=BuySell.SELL,
            expiry="2026-12-15", external_ref="g-e2-put", quantity=1)

        assert result is None, "the leg must abort, not report a fill"
        assert len(s.placed) == 1, (
            f"rung 2 must NOT be placed against a count the record contradicts "
            f"-- that is what doubled the position to -2 "
            f"(placed {len(s.placed)} rungs)")
        assert "1760501598" in s.orphaned, (
            "the order that really filled must be handed to reconciliation")

    def test_CONTROL_an_honest_zero_does_still_escalate(self):
        """Reintroduces the pre-fix world by removing only the price field.
        If this does NOT place a second rung, the fix is too broad and would
        stop ordinary entries (255 such cancels in the retained logs)."""
        s = _rig(AN_HONEST_ZERO)
        result = s._place_option_order_ib(
            strike=6895.0, put_call="Put", buy_sell=BuySell.SELL,
            expiry="2026-12-15", external_ref="g-e2-put", quantity=1)
        assert len(s.placed) == 2, (
            f"an honest zero-fill cancel must still retry at the next rung "
            f"(placed {len(s.placed)})")
        assert result is not None and result["fill_price"] == 3.20
        assert s.orphaned == []
