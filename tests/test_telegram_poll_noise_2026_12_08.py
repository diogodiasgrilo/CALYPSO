"""Telegram poll failures must be logged at a severity matching their duration.

THE DEFECT. The poller rate-limited its failure logging with
``_consecutive_errors % ERROR_LOG_INTERVAL == 1``. That is true at 1, so the
FIRST failure of every run always reached WARNING; the suppression only ever
applied to attempts 2..60 of a sustained outage.

THE MEASUREMENT that makes it a defect rather than a style question: on variant
A (the Telegram-poller owner) on 2026-12-08 there were **33 poll failures in
one session and every one of them was "error #1"** -- each recovered on the
next 5s poll. So the branch that was supposed to suppress noise had never
suppressed anything, and the only population that actually occurs produced 33
WARNINGs a day in the log an operator greps for real faults. Same class as the
2026-10-28 noise pass: the system reporting that it was working.

These tests EXECUTE the real methods (bound onto a minimal stub, because
constructing the handler loads credentials) rather than reading their source --
the Guard 8 suite's parse-only tests passed against a script that had a bare
command in it, and this file is deliberately not repeating that.
"""

from __future__ import annotations

import logging
import time
import types

import pytest

from bots.hydra.telegram_commands import (
    ERROR_LOG_INTERVAL,
    ERROR_WARN_AFTER,
    POLL_INTERVAL,
    TRANSIENT_SUMMARY_INTERVAL,
    TelegramCommandHandler,
)

LOGGER_NAME = "bots.hydra.telegram_commands"


class _Poller:
    """The three attributes the failure/success path touches, nothing else."""

    def __init__(self, window_start: float | None = None):
        self._consecutive_errors = 0
        self._transient_errors = 0
        self._transient_window_start = (
            time.time() if window_start is None else window_start
        )
        for name in ("_on_poll_failure", "_on_poll_success",
                     "_maybe_log_transient_summary"):
            setattr(self, name, types.MethodType(
                getattr(TelegramCommandHandler, name), self))

    def fail(self, n: int = 1, exc: Exception | None = None):
        for _ in range(n):
            self._on_poll_failure(exc or OSError("connection aborted"))

    def ok(self):
        self._on_poll_success()


def _records(caplog, level: int) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


@pytest.fixture
def cap(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER_NAME)
    return caplog


# ───────────────────────────── the constants ────────────────────────────────

class TestConstants:

    def test_the_blip_threshold_is_above_one(self):
        """The whole fix. At 1 there is no distinction between a blip and an
        outage, which is the state this replaces."""
        assert ERROR_WARN_AFTER >= 2

    def test_the_threshold_is_still_a_short_window(self):
        """It must not become a way to hide a real outage: the delay before an
        operator is told should stay well under a minute."""
        assert ERROR_WARN_AFTER * POLL_INTERVAL <= 30

    def test_an_outage_is_still_rate_limited(self):
        assert ERROR_LOG_INTERVAL >= 12  # >= 1 min between repeats


# ──────────────────────── the population that actually occurs ───────────────

class TestIsolatedBlips:

    def test_a_single_failure_does_not_warn(self, cap):
        p = _Poller()
        p.fail(1)
        assert _records(cap, logging.WARNING) == []
        assert len(_records(cap, logging.DEBUG)) == 1

    @pytest.mark.parametrize("n", range(1, 3))
    def test_no_run_shorter_than_the_threshold_warns(self, cap, n):
        if n >= ERROR_WARN_AFTER:
            pytest.skip("not a blip at this threshold")
        _Poller().fail(n)
        assert _records(cap, logging.WARNING) == []

    def test_the_measured_day_produces_zero_warnings(self, cap):
        """The real 2026-12-08 shape: 33 failures, each followed by a success.

        Before the fix this produced 33 WARNINGs. It must now produce none, and
        must still have counted all 33.
        """
        p = _Poller()
        for _ in range(33):
            p.fail(1)
            p.ok()
        assert _records(cap, logging.WARNING) == []
        assert p._transient_errors == 33

    def test_a_blip_is_not_silently_dropped(self, cap):
        """DEBUG is suppression, not deletion: the line still exists, carries
        the attempt number and says a retry is coming."""
        _Poller().fail(1)
        msg = _records(cap, logging.DEBUG)[0]
        assert "attempt 1" in msg
        assert str(POLL_INTERVAL) in msg
        assert "connection aborted" in msg


# ────────────────────────────── a real outage ───────────────────────────────

class TestSustainedOutage:

    def test_the_threshold_failure_warns(self, cap):
        _Poller().fail(ERROR_WARN_AFTER)
        warns = _records(cap, logging.WARNING)
        assert len(warns) == 1, warns

    def test_the_warning_says_what_is_broken_for_the_operator(self, cap):
        _Poller().fail(ERROR_WARN_AFTER)
        msg = _records(cap, logging.WARNING)[0]
        assert "UNAVAILABLE" in msg
        # It must name the consequence, not just the error.
        assert "not being received" in msg
        assert "connection aborted" in msg

    def test_the_outage_warning_is_rate_limited(self, cap):
        p = _Poller()
        p.fail(ERROR_WARN_AFTER + ERROR_LOG_INTERVAL - 1)
        assert len(_records(cap, logging.WARNING)) == 1

    def test_but_it_does_repeat(self, cap):
        p = _Poller()
        p.fail(ERROR_WARN_AFTER + ERROR_LOG_INTERVAL)
        assert len(_records(cap, logging.WARNING)) == 2

    def test_recovery_from_an_outage_is_announced(self, cap):
        """An operator who saw the WARNING must be able to see it END.

        Otherwise the only evidence Telegram came back is the absence of
        further warnings -- which is also exactly what a dead poller looks
        like.
        """
        p = _Poller()
        p.fail(ERROR_WARN_AFTER)
        p.ok()
        infos = _records(cap, logging.INFO)
        assert any("RECOVERED" in m for m in infos), infos
        assert any(str(ERROR_WARN_AFTER) in m for m in infos)

    def test_recovery_resets_the_run(self, cap):
        p = _Poller()
        p.fail(ERROR_WARN_AFTER + 5)
        p.ok()
        assert p._consecutive_errors == 0
        cap.clear()
        p.fail(1)
        assert _records(cap, logging.WARNING) == [], (
            "after recovery the next isolated failure must be a blip again"
        )

    def test_a_blip_does_not_claim_recovery(self, cap):
        """Only a run that was WARNING-worthy gets a RECOVERED line."""
        p = _Poller()
        p.fail(1)
        p.ok()
        assert not any("RECOVERED" in m for m in _records(cap, logging.INFO))

    def test_an_outage_is_not_counted_as_transient(self, cap):
        p = _Poller()
        p.fail(ERROR_WARN_AFTER + 10)
        p.ok()
        assert p._transient_errors == 0


# ─────────────────── suppressed must not mean unexamined ────────────────────

class TestHourlyDisclosure:

    def test_the_aggregate_fires_once_the_window_elapses(self, cap):
        """Blips accumulate within the window, then one line reports the lot.

        Written the other way round first and it was wrong: with an already-
        elapsed window the FIRST blip discloses "1" and resets, so the
        remaining six are counted into a fresh window. The realistic shape --
        and the one worth pinning -- is accumulate, then cross the boundary.
        """
        p = _Poller()                      # window starts now
        for _ in range(7):
            p.fail(1)
            p.ok()
        assert p._transient_errors == 7
        assert not any("transient" in m for m in _records(cap, logging.INFO))

        # the hour passes, and the next blip carries the disclosure
        p._transient_window_start = time.time() - TRANSIENT_SUMMARY_INTERVAL - 1
        p.fail(1)
        p.ok()
        infos = _records(cap, logging.INFO)
        assert any("8 transient" in m for m in infos), (
            "the blip that crosses the boundary must be included in the count"
        )

    def test_the_aggregate_resets_its_window_and_counter(self, cap):
        start = time.time() - TRANSIENT_SUMMARY_INTERVAL - 1
        p = _Poller(window_start=start)
        p.fail(1)
        p.ok()
        assert p._transient_errors == 0
        assert p._transient_window_start > start

    def test_nothing_is_logged_when_there_was_nothing_to_report(self, cap):
        """An elapsed window with zero blips must stay silent -- the fix must
        not trade 33 warnings for 24 hourly infos."""
        p = _Poller(window_start=time.time() - TRANSIENT_SUMMARY_INTERVAL - 1)
        p._maybe_log_transient_summary()
        assert not any("transient" in m for m in _records(cap, logging.INFO))

    def test_the_aggregate_does_not_fire_early(self, cap):
        p = _Poller()  # window starts now
        for _ in range(50):
            p.fail(1)
            p.ok()
        assert not any("transient" in m for m in _records(cap, logging.INFO))
        assert p._transient_errors == 50

    def test_the_aggregate_states_what_was_suppressed_and_where(self, cap):
        p = _Poller(window_start=time.time() - TRANSIENT_SUMMARY_INTERVAL - 1)
        p.fail(1)
        p.ok()
        msg = next(m for m in _records(cap, logging.INFO) if "transient" in m)
        assert "DEBUG" in msg, (
            "the aggregate must say where the individual lines went, or a "
            "reader cannot find them"
        )


# ──────────────────────────────── CONTROLS ──────────────────────────────────

class TestControls:
    """Each reproduces the original defect, so none of the above can pass
    vacuously."""

    def test_the_old_predicate_really_did_warn_on_the_first_failure(self):
        """`n % ERROR_LOG_INTERVAL == 1` at n=1. This is the bug, in one line.

        It also shows the suppression never applied to the measured population:
        a run of length 1 satisfies it every time.
        """
        assert 1 % ERROR_LOG_INTERVAL == 1
        # ... and the new predicate does not fire there.
        assert not (1 >= ERROR_WARN_AFTER)

    def test_the_old_predicate_would_have_warned_33_times(self):
        """The measured day, scored under the old rule."""
        warns = sum(1 for _ in range(33) if 1 % ERROR_LOG_INTERVAL == 1)
        assert warns == 33

    def test_the_new_rule_scores_the_same_day_at_zero(self, cap):
        p = _Poller()
        for _ in range(33):
            p.fail(1)
            p.ok()
        assert len(_records(cap, logging.WARNING)) == 0

    def test_a_threshold_of_one_would_restore_the_defect(self, cap, monkeypatch):
        """Proves the threshold is what does the work, not the restructuring."""
        monkeypatch.setattr("bots.hydra.telegram_commands.ERROR_WARN_AFTER", 1)
        p = _Poller()
        p.fail(1)
        assert len(_records(cap, logging.WARNING)) == 1
