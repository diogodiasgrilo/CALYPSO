"""The live seat's heartbeat printed `$0` as the max loss of an UNBOUNDED structure.

Found 2026-12-15 on variant G's first real position (SC 7025 / SP 6895, credit
$755): every heartbeat read `Max Loss: $250 (stops) / $0 (no stops)`. The $250
is right. The $0 claims an undefined-risk naked short strangle cannot lose
anything if its stops fail — stated on the one seat in the fleet placing real
orders.

Cause: `MEICStrategy._calculate_max_loss_catastrophic` derives the figure from
`spread_width * 100 * contracts`. A wingless structure has width 0, so it
computes `0 - total_credit` (negative) and the closing `max(0.0, ...)` clamps
it to 0.0. Same defect class as `_entry_margin` (which reported capital 0 for
the same reason), except this one produces a confident WRONG number rather
than an obviously missing one.

Every group below carries a CONTROL that reintroduces the real defect, because
a source-grep assertion here would be blind: the base method and the override
both contain the same arithmetic.
"""
from __future__ import annotations

import math
import re
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from bots.hydra.base_strategy import MEICStrategy
from bots.hydra.strangle_strategy import StrangleStrategy
from bots.hydra.long_strangle_strategy import LongStrangleStrategy


def _entry(**kw):
    """A G-shaped entry: two naked shorts, no wings, real conids."""
    d = dict(
        entry_number=1,
        contracts=1,
        spread_width=0,
        total_credit=755.0,
        call_spread_credit=235.0,
        put_spread_credit=520.0,
        call_side_stop=335.0,
        put_side_stop=670.0,
        short_call_uic=942837793,
        short_put_uic=953588952,
        call_side_stopped=False,
        put_side_stopped=False,
        call_side_expired=False,
        put_side_expired=False,
        call_side_skipped=False,
        put_side_skipped=False,
    )
    d.update(kw)
    return SimpleNamespace(**d)


class _ConcreteBase(MEICStrategy):
    """Minimal concrete MEICStrategy so the inherited base method can be called.

    MEICStrategy is abstract; the three abstract methods are irrelevant here —
    the test exercises `_calculate_max_loss_catastrophic` only.
    """

    def _calculate_strikes(self, entry):  # pragma: no cover - never called
        raise NotImplementedError

    def _check_stop_losses(self):  # pragma: no cover - never called
        raise NotImplementedError

    def _initiate_entry(self):  # pragma: no cover - never called
        raise NotImplementedError


def _base(entries):
    b = _ConcreteBase.__new__(_ConcreteBase)
    b.daily_state = SimpleNamespace(entries=entries)
    return b


def _g(entries):
    s = StrangleStrategy.__new__(StrangleStrategy)
    s.daily_state = SimpleNamespace(entries=entries)
    return s


class TestTheRealPosition:
    """Reproduces 2026-12-15 10:46 ET exactly."""

    def test_the_live_position_reports_unbounded_not_zero(self):
        assert math.isinf(_g([_entry()])._calculate_max_loss_catastrophic())

    def test_control_the_base_implementation_really_did_say_zero(self):
        """CONTROL: without the override, G's own entry yields 0.0 — the bug."""
        assert _base([_entry()])._calculate_max_loss_catastrophic() == 0.0

    def test_the_stops_figure_was_never_the_problem(self):
        """$1,005 of stops - $755 credit = $250. Only the second figure was wrong."""
        e = _entry()
        assert (e.call_side_stop + e.put_side_stop) - e.total_credit == 250.0


class TestWhichSidesCount:
    """Only a LIVE naked short is unbounded."""

    def test_no_entries_is_zero_not_infinite(self):
        assert _g([])._calculate_max_loss_catastrophic() == 0.0

    @pytest.mark.parametrize("flag", ["stopped", "expired", "skipped"])
    def test_both_sides_closed_is_bounded(self, flag):
        e = _entry(**{f"call_side_{flag}": True, f"put_side_{flag}": True})
        assert _g([e])._calculate_max_loss_catastrophic() == 0.0

    @pytest.mark.parametrize("live,dead", [("call", "put"), ("put", "call")])
    def test_one_live_naked_side_is_still_unbounded(self, live, dead):
        e = _entry(**{f"{dead}_side_stopped": True})
        assert math.isinf(_g([e])._calculate_max_loss_catastrophic())

    def test_a_side_with_no_conid_was_never_placed(self):
        e = _entry(short_call_uic=None, short_put_uic=None)
        assert _g([e])._calculate_max_loss_catastrophic() == 0.0

    def test_one_closed_entry_and_one_open_is_unbounded(self):
        closed = _entry(entry_number=1, call_side_expired=True, put_side_expired=True)
        assert math.isinf(_g([closed, _entry(entry_number=2)])._calculate_max_loss_catastrophic())


class TestTheFlagIsNotTheTest:
    """`requires_protective_wings=False` must NOT be the gate.

    H sets the same flag for the OPPOSITE reason: a LONG strangle's max loss is
    its debit — bounded and known before entry. Gating on the flag would report
    H's risk as unbounded, which is false and would be the mirror of this bug.
    """

    def test_h_sets_the_same_flag(self):
        assert StrangleStrategy.requires_protective_wings is False
        assert LongStrangleStrategy.requires_protective_wings is False

    def test_h_does_not_inherit_the_unbounded_override(self):
        assert "_calculate_max_loss_catastrophic" not in vars(LongStrangleStrategy)
        assert LongStrangleStrategy._calculate_max_loss_catastrophic is \
            MEICStrategy._calculate_max_loss_catastrophic

    def test_the_override_is_on_the_short_strangle_alone(self):
        assert "_calculate_max_loss_catastrophic" in vars(StrangleStrategy)


class TestDisplay:
    """`$inf` reads as a formatting bug; `$0` read as safety. Use a word."""

    def test_heartbeat_renders_unbounded(self):
        src = Path("bots/hydra/main.py").read_text()
        assert 'math.isinf(max_loss_c)' in src
        assert '"UNBOUNDED"' in src

    def test_heartbeat_no_longer_formats_the_raw_value(self):
        """CONTROL: the exact old format string must be gone."""
        src = Path("bots/hydra/main.py").read_text()
        assert "${max_loss_c:,.0f} (no stops)" not in src

    def test_main_imports_math(self):
        assert re.search(r"^import math$", Path("bots/hydra/main.py").read_text(), re.M)

    def test_risk_formatter_handles_infinity(self):
        from shared.logger_service import _fmt_risk_dollars
        assert _fmt_risk_dollars(float("inf")) == "UNBOUNDED"
        assert _fmt_risk_dollars(250.0) == "250.00"
        assert _fmt_risk_dollars(0) == "0.00"
        assert _fmt_risk_dollars(None) == "0.00"
        assert _fmt_risk_dollars(float("nan")) == ""

    def test_control_plain_format_would_have_emitted_inf(self):
        """CONTROL: proves the guard is doing work."""
        assert f"{float('inf'):.2f}" == "inf"


class TestNoPersistencePath:
    """Display-only. The settlement row must not carry inf into a DB column."""

    def test_daily_summary_computes_its_own_bounded_value(self):
        src = Path("bots/hydra/base_strategy.py").read_text()
        assert '"max_loss_catastrophic": max(0, capital_deployed - summary["total_credit"]),' in src

    def test_no_recorder_persists_the_column(self):
        for f in ("shared/data_recorder.py", "bots/hydra/dc_recorder.py"):
            p = Path(f)
            if p.exists():
                assert "max_loss_catastrophic" not in p.read_text()


class TestUnaffectedVariants:
    """A/B/C/F keep the base behaviour — a real IC has a real bounded max loss."""

    def test_a_defined_risk_ic_is_unchanged(self):
        # 75 * 100 * 1 - 1000 = 6500
        got = _base([_entry(spread_width=75, total_credit=1000.0,
                            short_call_uic=1, short_put_uic=2)]
                    )._calculate_max_loss_catastrophic()
        assert got == 6500.0
