"""A routine, self-healing broker pause was logged as an ERROR.

On 2026-10-23 at 09:30 variants a, f and h each logged:

    ERROR | Broker session unavailable (morning re-auth gate) — pausing
            trading and waiting for the broker to self-heal (NOT exiting).

An error sweep of that day therefore reported three faults that were nothing
of the kind. In broker mode this path is explicitly NOT a failure: the strategy
pauses, the broker self-heals in its own maintenance loop, the bot does not
exit, and the paired alert is LOW ("paused, not exiting"). The message says so
in its own text while being filed at the level that means "something broke".

ERROR is retained for the LEGACY direct-IBClient paths, where the same outage
really does end in a restart.

The point is not tidiness — an error level that cries wolf is how a real error
gets skimmed past. This is the same class as the derive-don't-assert log
findings: the record has to mean what it says.
"""

from __future__ import annotations

import os
import re
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

SRC = open(os.path.join(ROOT, "bots/hydra/main.py")).read()


def _call_at(marker: str) -> str:
    i = SRC.index(marker)
    return SRC[max(0, i - 400):i + 400]


class TestTheSelfHealingPauseIsNotAnError:
    def test_the_morning_gate_logs_at_WARNING(self):
        w = _call_at("Broker session unavailable (morning re-auth ")
        assert 'level="WARNING"' in w, "morning re-auth pause still at ERROR"

    def test_the_intraday_recheck_logs_at_WARNING(self):
        w = _call_at("Broker session unavailable (intraday re-check)")
        assert 'level="WARNING"' in w, "intraday pause still at ERROR"

    def test_neither_broker_mode_pause_uses_log_error(self):
        for marker in ("Broker session unavailable (morning re-auth ",
                       "Broker session unavailable (intraday re-check)"):
            i = SRC.index(marker)
            # the logging call immediately preceding the message
            before = SRC[max(0, i - 220):i]
            assert "log_error(" not in before, f"{marker!r} still log_error"

    def test_it_is_NOT_silently_downgraded_to_INFO(self):
        """A pause that stops trading must still be visible. log_event defaults
        to INFO, so dropping the level kwarg would hide it entirely — which an
        intermediate version of this change did."""
        for marker in ("Broker session unavailable (morning re-auth ",
                       "Broker session unavailable (intraday re-check)"):
            w = _call_at(marker)
            assert 'level="WARNING"' in w


class TestRealFailuresKeepTheirLevel:
    def test_ERROR_is_still_used_elsewhere_in_the_loop(self):
        """The control: this must not have become a blanket downgrade."""
        assert SRC.count("trade_logger.log_error(") >= 15, (
            "log_error has been stripped from the main loop wholesale")

    def test_the_LEGACY_path_still_errors(self):
        """Outside broker mode the same outage ends in a restart, so ERROR is
        correct there. Both branches mention the same gate, so assert the
        legacy one still carries an ERROR call after the broker-mode block."""
        i = SRC.index("Broker session unavailable (morning re-auth ")
        after = SRC[i:i + 1800]
        assert "Legacy direct-IBClient" in after
        assert "log_error(" in after, "legacy re-auth path no longer errors"

    def test_the_paired_alert_stays_LOW_and_says_paused(self):
        """The paired alert must state it PAUSED rather than exited.

        ⚠️ REWRITTEN 2026-12-05, structurally. This searched the 1,200
        characters BEFORE the log marker for the text "paused=True" — i.e. it
        required the alert call to sit physically above the log line. On
        2026-12-05 the notification moved BELOW it, so it could wait for the
        outage to persist past 120s instead of firing on the first probe
        (18 of 19 of which were routine 20-46s blips). The code was right and
        the measurement was wrong; a sibling test in
        tests/test_session_alert_wording_2026_10_22.py had already broken this
        way once, on an inserted comment.

        The property has nothing to do with ordering: inside the broker-mode
        branch, every session alert passes `paused=True`. Read that off the
        AST.
        """
        import ast

        branches = [
            n for n in ast.walk(ast.parse(SRC))
            if isinstance(n, ast.If) and isinstance(n.test, ast.Name)
            and n.test.id == "_is_broker_mode"
        ]
        assert len(branches) >= 2, (
            f"found {len(branches)} broker-mode branches, expected >=2 — if "
            "the selector stops matching this test is vacuous, which is the "
            "failure mode the regex version actually hit")
        checked = 0
        for branch in branches:
            for call in ast.walk(branch):
                if not isinstance(call, ast.Call):
                    continue
                fn = call.func
                name = (fn.attr if isinstance(fn, ast.Attribute)
                        else getattr(fn, "id", None))
                if name != "on_ensure_connected_failed":
                    continue
                paused = next(
                    (kw.value.value for kw in call.keywords
                     if kw.arg == "paused"
                     and isinstance(kw.value, ast.Constant)), None)
                assert paused is True, (
                    "the alert must still state it paused rather than exited")
                checked += 1
        assert checked >= 2, (
            f"checked {checked} broker-mode alert calls, expected >=2")
