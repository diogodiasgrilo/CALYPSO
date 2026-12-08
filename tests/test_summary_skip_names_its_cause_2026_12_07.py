"""The daily-summary skip line named a cause that was demonstrably absent.

On variant GF's first start (2026-12-07 22:07 ET) the bot logged, at ERROR:

    Daily summary SKIPPED — stale prior-day state
    (state_date=2026-12-07, today=2026-12-07, spx_close=0.0)

Three defects in one line:

  1. "stale prior-day state" is the STALE_NO_RESET signature, but the two dates
     printed are IDENTICAL — it fired on STALE_NO_SPX_TODAY. The message
     ASSERTED a cause instead of DERIVING it.
  2. It printed ``strategy.current_price`` while the predicate was evaluated
     with ``_spx_close`` (the RESOLVED close). Different variables — and the
     resolver exists precisely because they differ.
  3. ERROR regardless of whether anything was lost. A brand-new variant with no
     session data yet loses nothing; the 06-03 phantom discards real aggregates.
     One severity cannot be right for both.

Same family as the 2026-10-07 "log lines must DERIVE, not assert" finding and
the 2026-12-05 LEG-FATE alarm that cited its own accuracy to deny being noise.
"""

from __future__ import annotations

import pytest

from bots.hydra.strategy import HydraStrategy as H


# ---------------------------------------------------------------------------
# 1. The reasons are derived, independently, and the bool API is unchanged
# ---------------------------------------------------------------------------

class TestReasonsAreDerived:
    def test_no_spx_today_alone(self):
        r = H._daily_summary_stale_reasons("2026-12-07", "2026-12-07", 0.0)
        assert r == [H.STALE_NO_SPX_TODAY]

    def test_no_reset_alone(self):
        r = H._daily_summary_stale_reasons("2026-12-06", "2026-12-07", 7220.3)
        assert r == [H.STALE_NO_RESET]

    def test_both_reasons_can_fire_together(self):
        r = H._daily_summary_stale_reasons("2026-12-06", "2026-12-07", 0.0)
        assert r == [H.STALE_NO_SPX_TODAY, H.STALE_NO_RESET]

    def test_clean_state_yields_no_reasons(self):
        assert H._daily_summary_stale_reasons("2026-12-07", "2026-12-07", 7220.3) == []

    def test_empty_state_date_is_allowed(self):
        """Fresh recovery before the date is set — handled by _handle_idle."""
        assert H._daily_summary_stale_reasons("", "2026-12-07", 7220.3) == []

    @pytest.mark.parametrize("px", [None, 0, 0.0, -1.0])
    def test_missing_or_nonpositive_close_counts_as_no_spx(self, px):
        assert H.STALE_NO_SPX_TODAY in H._daily_summary_stale_reasons(
            "2026-12-07", "2026-12-07", px)

    def test_the_gf_first_start_case_does_NOT_claim_a_reset_failure(self):
        """THE REGRESSION. The exact values from GF's first start."""
        r = H._daily_summary_stale_reasons("2026-12-07", "2026-12-07", 0.0)
        assert H.STALE_NO_RESET not in r, (
            "the skip still blames a failed new-day reset on a day whose "
            "state_date EQUALS today — the defect this file exists for"
        )

    def test_the_two_reason_strings_are_distinguishable(self):
        """They end up concatenated into one line; if either were a substring of
        the other, a reader could not tell which fired."""
        assert H.STALE_NO_SPX_TODAY != H.STALE_NO_RESET
        assert H.STALE_NO_SPX_TODAY not in H.STALE_NO_RESET
        assert H.STALE_NO_RESET not in H.STALE_NO_SPX_TODAY

    def test_neither_reason_string_asserts_the_other_s_cause(self):
        """STALE_NO_SPX_TODAY must not mention a reset, and vice versa."""
        assert "reset" not in H.STALE_NO_SPX_TODAY.lower()
        assert "spx" not in H.STALE_NO_RESET.lower()


class TestBoolApiPreserved:
    """Four existing test files call _daily_summary_is_stale and compare with
    `is True` / `is False`, so it must keep returning a real bool."""

    @pytest.mark.parametrize("args,want", [
        (("2026-12-07", "2026-12-07", 0.0), True),
        (("2026-12-06", "2026-12-07", 7220.3), True),
        (("2026-12-06", "2026-12-07", 0.0), True),
        (("2026-12-07", "2026-12-07", 7220.3), False),
        (("", "2026-12-07", 7220.3), False),
    ])
    def test_identity_comparison_still_works(self, args, want):
        got = H._daily_summary_is_stale(*args)
        assert got is want, f"{args} -> {got!r}, not the bool {want!r}"

    def test_it_agrees_with_the_reasons_helper(self):
        for sd in ("", "2026-12-06", "2026-12-07"):
            for px in (None, 0.0, 7220.3):
                assert (H._daily_summary_is_stale(sd, "2026-12-07", px)
                        is bool(H._daily_summary_stale_reasons(sd, "2026-12-07", px)))


# ---------------------------------------------------------------------------
# 2. The call site: derived message, right variable, derived severity
# ---------------------------------------------------------------------------

class TestTheCallSite:
    """Read main.py's STRING LITERALS and f-string references off the AST, not
    its raw text.

    An earlier version of ``test_the_old_asserted_cause_is_gone`` searched the
    source text and FAILED on this file's own explanatory comment, which quotes
    the retired wording. A text search cannot distinguish a live string from a
    comment about it — and in the presence-asserting direction that mistake
    passes silently instead of failing loudly. Same lesson as 2026-12-05.
    """

    @staticmethod
    def _literals_and_refs():
        """Every str constant, and every name referenced inside an f-string."""
        import ast
        import inspect
        import bots.hydra.main as m

        tree = ast.parse(inspect.getsource(m))
        literals, refs = [], set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.append(node.value)
            if isinstance(node, ast.FormattedValue):
                for sub in ast.walk(node.value):
                    if isinstance(sub, ast.Name):
                        refs.add(sub.id)
                    elif isinstance(sub, ast.Attribute):
                        refs.add(sub.attr)
        return literals, refs

    @staticmethod
    def _skip_block():
        """main.py source around the skip line (for structural checks only)."""
        import inspect
        import bots.hydra.main as m
        src = inspect.getsource(m)
        i = src.index("Daily summary SKIPPED")
        return src[i - 3200:i + 3200]

    def test_the_skip_message_exists(self):
        literals, _ = self._literals_and_refs()
        assert any("Daily summary SKIPPED" in t for t in literals)

    def test_the_old_asserted_cause_is_gone_from_every_string_literal(self):
        """THE REGRESSION, checked where it matters: no live string says it."""
        literals, _ = self._literals_and_refs()
        offenders = [t for t in literals if "stale prior-day state" in t]
        assert not offenders, (
            f"a live string literal still hard-codes one cause: {offenders!r}"
        )

    def test_no_literal_asserts_a_cause_at_all(self):
        """The cause must arrive from the reasons list, so no literal in the
        skip message may name either signature itself."""
        literals, _ = self._literals_and_refs()
        for t in literals:
            if "Daily summary SKIPPED" in t:
                low = t.lower()
                assert "prior-day" not in low and "reset never" not in low, (
                    f"the skip message asserts a cause in its own text: {t!r}"
                )

    def test_it_interpolates_the_value_the_decision_used(self):
        """``_spx_close`` is what the predicate was given. The old line
        interpolated ``current_price`` instead — a different variable."""
        _, refs = self._literals_and_refs()
        assert "_spx_close" in refs, (
            "no f-string references _spx_close, so the skip line cannot be "
            "reporting the resolved close the staleness decision was made from"
        )

    def test_the_guard_calls_the_reasons_helper(self):
        import ast
        import inspect
        import bots.hydra.main as m
        tree = ast.parse(inspect.getsource(m))
        called = {
            node.func.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        assert "_daily_summary_stale_reasons" in called
        assert "_daily_summary_is_stale" not in called, (
            "main.py still calls the bool form, so it cannot name the cause"
        )

    def test_both_severities_are_reachable_via_an_if_else(self):
        import ast
        import inspect
        import bots.hydra.main as m
        tree = ast.parse(inspect.getsource(m))
        found = False
        for node in ast.walk(tree):
            if isinstance(node, ast.If) and node.body and node.orelse:
                if "_loses_data" in ast.dump(node.test):
                    found = True
        assert found, (
            "no if/else branching on _loses_data — the severity is not derived, "
            "so one of the two paths is dead code"
        )

    def test_the_error_path_and_the_warning_path_both_exist(self):
        block = self._skip_block()
        assert "log_error(_msg)" in block
        assert 'log_event(_msg, level="WARNING")' in block, (
            "a benign first-start skip would still be logged at ERROR"
        )

    def test_loses_data_includes_both_triggers(self):
        """STALE_NO_RESET *or* trading activity. Dropping either silences a real
        loss: the 06-03 phantom, or a traded day losing its summary."""
        block = self._skip_block()
        i = block.index("_loses_data =")
        line = block[i:block.index("\n", i)]
        assert "_no_reset" in line and "had_trading_activity" in line, (
            f"_loses_data is not derived from both triggers: {line!r}"
        )

    def test_it_reports_whether_anything_traded(self):
        """The reader needs to know if data was lost, not just that a skip
        happened."""
        literals, refs = self._literals_and_refs()
        assert any("traded_today=" in t for t in literals)
        assert "had_trading_activity" in refs


# ---------------------------------------------------------------------------
# 3. The DB-write sibling call site names its reason too
# ---------------------------------------------------------------------------

class TestDbWriteCallSiteAlsoNamesTheCause:
    def test_it_uses_the_reasons_helper(self):
        import inspect
        src = inspect.getsource(H._record_daily_summary_to_db)
        assert "_daily_summary_stale_reasons(" in src

    def test_it_no_longer_says_only_stale_incomplete(self):
        import inspect
        src = inspect.getsource(H._record_daily_summary_to_db)
        assert "stale/incomplete state" not in src

    def test_it_already_reported_the_right_variable(self):
        """Unlike main.py, this site always printed the evaluated spx_close.
        Pinned so a later 'tidy-up' does not make it match the broken one."""
        import inspect
        src = inspect.getsource(H._record_daily_summary_to_db)
        assert "spx_close=%s" in src or "spx_close={spx_close}" in src
