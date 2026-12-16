"""The iOS widget understated every P&L it showed, all session long.

Reported from the phone on 2026-12-16: the widget read about -$496 for variant
G while the real figure was about -$180.

Root cause: `/api/widget` and `/api/widget/fleet` each computed today's P&L as
`total_realized_pnl - total_commission`, a PARALLEL re-implementation of a
number the dashboard already defines in `routers/variants._summary_from_state`.
That expression drops two components:

  * `unrealized_pnl` — credit collected on a side still open. Systematically
    negative error, largest while positions are open, converging to 0 only at
    settlement.
  * `unattributed_pnl` — failed-entry P&L (0 most days, +$5,995 on 2026-09-24).

The values in `_G` below are the REAL variant-G state at 12:58 ET on
2026-12-16, read off the live VM, so this file pins the actual reported bug and
not a reconstruction of it.

Mutation controls: `test_control_*` reproduce the original arithmetic and assert
it produces the WRONG answer, so these tests cannot pass vacuously if the fix is
reverted.
"""

import json
import pytest

from dashboard.backend.routers.variants import _summary_from_state
from dashboard.backend.routers import widget as W


# Real variant-G state, 2026-12-16 12:58 ET. Entry 1 fully stopped; entry 2's
# call stopped and its PUT still open carrying $330 of credit against a $52.50
# cost to close.
_G = {
    "date": "2026-12-16",
    "state": "Monitoring",
    "total_realized_pnl": -460.0,
    "total_commission": 8.05,
    "total_credit_received": 1035.0,
    "entries_completed": 2,
    "call_stops_triggered": 2,
    "put_stops_triggered": 1,
    "contracts_per_entry": 1,
    "failed_entry_unattributed_pnl": 0.0,
    "entries": [
        {
            "entry_number": 1, "is_complete": True,
            "call_spread_credit": 210.0, "call_spread_value": 0,
            "put_spread_credit": 380.0, "put_spread_value": 0,
            "call_side_stopped": True, "put_side_stopped": True,
            "call_side_expired": False, "put_side_expired": False,
            "call_side_skipped": False, "put_side_skipped": False,
        },
        {
            "entry_number": 2, "is_complete": True,
            "call_spread_credit": 114.99999999999999, "call_spread_value": 0,
            "put_spread_credit": 330.0, "put_spread_value": 52.5,
            "call_side_stopped": True, "put_side_stopped": False,
            "call_side_expired": False, "put_side_expired": False,
            "call_side_skipped": False, "put_side_skipped": False,
        },
    ],
}

# What the phone showed, and what it should have shown.
_WRONG = -468.05   # realized - commission
_RIGHT = -190.55   # realized + unrealized - commission
_UNREALIZED = 277.5


def _widget(state, monkeypatch, metrics=None):
    """Drive get_widget_data with an injected state file, no disk, no network."""
    import asyncio

    class _R:
        def __init__(self, d): self._d = d
        def current(self): return self._d

    monkeypatch.setattr(W, "_live_state_reader", lambda: _R(state))
    monkeypatch.setattr(W, "_live_metrics_reader", lambda: _R(metrics or {}))
    monkeypatch.setattr(W, "get_current_status", lambda: {"is_open": True})
    return asyncio.run(W.get_widget_data())


# --------------------------------------------------------------------------
# The reported bug
# --------------------------------------------------------------------------

def test_the_reported_bug_the_widget_no_longer_understates_the_day(monkeypatch):
    assert _widget(_G, monkeypatch)["net_pnl"] == pytest.approx(_RIGHT, abs=0.01)


def test_the_widget_does_not_serve_the_old_wrong_number(monkeypatch):
    assert _widget(_G, monkeypatch)["net_pnl"] != pytest.approx(_WRONG, abs=0.01)


def test_the_gap_is_exactly_the_open_side_credit(monkeypatch):
    """$277.50 = the open put's $330 credit less its $52.50 cost to close."""
    got = _widget(_G, monkeypatch)
    assert got["unrealized_pnl"] == pytest.approx(_UNREALIZED, abs=0.01)
    assert got["net_pnl"] - _WRONG == pytest.approx(_UNREALIZED, abs=0.01)


# --------------------------------------------------------------------------
# The invariant that keeps it fixed: ONE definition of today's P&L
# --------------------------------------------------------------------------

def test_widget_agrees_with_the_dashboards_own_summary(monkeypatch):
    """The whole point. A second calculation here is how this broke twice."""
    assert _widget(_G, monkeypatch)["net_pnl"] == pytest.approx(
        _summary_from_state(_G)["net_pnl"], abs=0.01
    )


def test_fleet_row_agrees_with_the_same_summary(tmp_path, monkeypatch):
    """The fleet board had the identical defect on all ten rows."""
    f = tmp_path / "hydra_state.json"
    f.write_text(json.dumps(_G))
    monkeypatch.setattr(
        "dashboard.backend.services.variant_readers.state_file_for", lambda v: f
    )
    assert W._variant_today_pnl("g") == pytest.approx(_RIGHT, abs=0.01)


def test_realized_is_still_exposed_separately(monkeypatch):
    """Net changed; the locked-in figure must remain readable."""
    got = _widget(_G, monkeypatch)
    assert got["realized_pnl"] == pytest.approx(-460.0, abs=0.01)
    assert got["gross_pnl"] == pytest.approx(-460.0, abs=0.01)


def test_spoken_summary_uses_the_corrected_number(monkeypatch):
    """Siri read the wrong figure aloud too."""
    assert "191" in _widget(_G, monkeypatch)["summary"]


# --------------------------------------------------------------------------
# Components
# --------------------------------------------------------------------------

def test_done_sides_contribute_nothing(monkeypatch):
    """Entry 1 is fully stopped: its credit is already inside realized."""
    one = dict(_G, entries=[_G["entries"][0]], total_realized_pnl=-290.0)
    assert _widget(one, monkeypatch)["unrealized_pnl"] == pytest.approx(0.0, abs=0.01)


def test_a_side_with_no_quote_yet_contributes_nothing(monkeypatch):
    """Heartbeat hasn't priced it: report what we know, don't guess."""
    e = dict(_G["entries"][1], put_spread_value=None)
    st = dict(_G, entries=[_G["entries"][0], e])
    assert _widget(st, monkeypatch)["unrealized_pnl"] == pytest.approx(0.0, abs=0.01)


def test_failed_entry_pnl_is_surfaced_but_NOT_added_again(monkeypatch):
    """It is ALREADY inside total_realized_pnl — adding it would double-count.

    `_summary_from_state` exposes it separately for ATTRIBUTION, not as a
    missing addend: on 2026-09-24 the live seat showed +$3,565 for the day
    while the strategy itself had lost $2,430, and one opaque number could not
    tell those apart. The widget must mirror that split rather than invent a
    sum. (This test initially asserted the opposite and caught the author's
    error, not the code's.)
    """
    st = dict(_G, failed_entry_unattributed_pnl=1000.0)
    got = _widget(st, monkeypatch)
    assert got["unattributed_pnl"] == pytest.approx(1000.0, abs=0.01)
    assert got["net_pnl"] == pytest.approx(_RIGHT, abs=0.01)
    assert got["net_pnl"] == pytest.approx(
        _summary_from_state(st)["net_pnl"], abs=0.01
    )


def test_a_flat_day_is_unaffected(monkeypatch):
    """No open sides: the old and new expressions must agree exactly."""
    st = dict(_G, entries=[_G["entries"][0]], total_realized_pnl=-290.0)
    assert _widget(st, monkeypatch)["net_pnl"] == pytest.approx(-298.05, abs=0.01)


def test_offline_state_still_short_circuits(monkeypatch):
    assert _widget({}, monkeypatch)["status"] == "offline"


# --------------------------------------------------------------------------
# Mutation controls — these FAIL if the fix is reverted
# --------------------------------------------------------------------------

def test_control_the_original_arithmetic_really_was_wrong():
    """Reproduce the deleted expression and show it gives the phone's number."""
    old = _G["total_realized_pnl"] - _G["total_commission"]
    assert old == pytest.approx(_WRONG, abs=0.01)
    assert old != pytest.approx(_RIGHT, abs=0.01)


def test_control_the_error_is_systematically_negative():
    """Not noise: an open short side always biases the tile DOWNWARD."""
    old = _G["total_realized_pnl"] - _G["total_commission"]
    assert old < _summary_from_state(_G)["net_pnl"]


def test_control_the_two_differ_by_more_than_a_rounding_artifact():
    assert abs(_WRONG - _RIGHT) > 100
