"""The FOMC calendar ran out at the end of 2026 — SILENTLY.

``FOMC_DATES.get(year, [])`` returned an empty list for an unknown year, so from
2027-01-01 every ``is_fomc_announcement_day()`` call would have answered False
and EVERY FOMC skip in the fleet would have gone inert without one log line:

  * A/B/C's ``fomc_announcement_skip``
  * the ``fomc_t1_skip_enabled`` blackout (all variants)
  * variant G's live-seat skip — the entire resolution of blocker G-1
  * ``flip_g_live.sh`` Guard 5, which would have waved G live into a Fed day

Found 2026-12-07, 25 days before it would have bitten. Fixed three ways: the
2027 dates are in (verified against the Fed's own calendar page), an unknown
year now logs an ERROR naming the consequence, and ``has_fomc_data()`` lets a
caller tell "not an FOMC day" apart from "we have no idea".

The October 26-27 2027 meeting is a **Monetary Policy Strategy Meeting** with no
policy decision, so its day 2 is deliberately NOT an announcement day — treating
it as one would also black out Oct 28 via T+1, costing two sessions a year for
an event that does not happen.
"""

from __future__ import annotations

import datetime
import logging

import pytest

import shared.event_calendar as ec


# ---------------------------------------------------------------------------
# 1. 2027 is covered, and matches the Fed's published schedule
# ---------------------------------------------------------------------------

class TestCoverage:
    def test_2027_is_covered(self):
        assert ec.has_fomc_data(2027)

    def test_coverage_marker_matches_the_table(self):
        assert ec.FOMC_COVERAGE_LAST_YEAR == max(ec.FOMC_DATES)

    def test_2027_has_eight_meetings(self):
        assert len(ec.FOMC_DATES_2027) == 16, "8 meetings x 2 days"

    def test_2027_meeting_day_pairs_are_consecutive(self):
        d = ec.FOMC_DATES_2027
        for i in range(0, len(d), 2):
            assert (d[i + 1] - d[i]).days == 1, f"{d[i]}..{d[i+1]} not consecutive"

    def test_2027_meetings_are_tuesday_wednesday(self):
        """Every 2027 FOMC meeting the Fed published is Tue-Wed."""
        d = ec.FOMC_DATES_2027
        for i in range(0, len(d), 2):
            assert d[i].weekday() == 1, f"{d[i]} is not a Tuesday"
            assert d[i + 1].weekday() == 2, f"{d[i+1]} is not a Wednesday"

    def test_the_dropped_december_2027_meeting_is_not_present(self):
        """The originally-announced Dec 7-8 2027 meeting was DROPPED in the
        revised schedule. An older source would re-add it."""
        assert datetime.date(2027, 12, 8) not in ec.FOMC_DATES_2027
        assert datetime.date(2027, 12, 7) not in ec.FOMC_DATES_2027

    @pytest.mark.parametrize("d", [
        datetime.date(2027, 1, 27), datetime.date(2027, 3, 17),
        datetime.date(2027, 4, 28), datetime.date(2027, 6, 9),
        datetime.date(2027, 7, 28), datetime.date(2027, 9, 15),
        datetime.date(2027, 11, 17),
    ])
    def test_each_policy_decision_day_is_an_announcement_day(self, d):
        assert ec.is_fomc_announcement_day(d)

    def test_2027_has_seven_announcement_days_not_eight(self):
        """8 meetings, 7 decisions — October is strategy-only."""
        assert len(ec.get_fomc_announcement_dates(2027)) == 7


# ---------------------------------------------------------------------------
# 2. The October 2027 strategy meeting is not a policy event
# ---------------------------------------------------------------------------

class TestStrategyMeetingExclusion:
    OCT_DAY2 = datetime.date(2027, 10, 27)

    def test_it_is_a_real_meeting(self):
        """Excluded from announcements, NOT deleted — it is really happening."""
        assert self.OCT_DAY2 in ec.FOMC_DATES_2027
        assert ec.is_fomc_meeting_day(self.OCT_DAY2)

    def test_it_is_not_an_announcement_day(self):
        assert not ec.is_fomc_announcement_day(self.OCT_DAY2)

    def test_the_day_after_is_not_blacked_out(self):
        """The T+1 consequence — this is half the cost of getting it wrong."""
        assert not ec.is_fomc_t_plus_one(datetime.date(2027, 10, 28))

    def test_mutation_control_including_it_would_cost_two_sessions(self):
        """Reintroduce the defect: no exclusion set."""
        day2 = [d for i, d in enumerate(ec.FOMC_DATES_2027) if i % 2 == 1]
        assert self.OCT_DAY2 in day2, (
            "MUTATION CONTROL: Oct 27 2027 is no longer a day-2 date, so the "
            "exclusion set is doing nothing and the tests above are vacuous"
        )
        assert self.OCT_DAY2 in ec.NO_POLICY_DECISION_DATES


# ---------------------------------------------------------------------------
# 3. An uncovered year is LOUD, not silent
# ---------------------------------------------------------------------------

class TestUncoveredYearIsLoud:
    FUTURE = 2099

    @pytest.fixture(autouse=True)
    def _clear_memo(self):
        ec._warned_missing_years.discard(self.FUTURE)
        yield
        ec._warned_missing_years.discard(self.FUTURE)

    def test_has_fomc_data_is_false(self):
        assert not ec.has_fomc_data(self.FUTURE)

    def test_it_logs_an_error_naming_the_consequence(self, caplog):
        with caplog.at_level(logging.ERROR):
            ec.get_fomc_announcement_dates(self.FUTURE)
        assert "NO DATA FOR 2099" in caplog.text
        assert "INERT" in caplog.text, (
            "the warning must say what BREAKS, not merely that data is missing — "
            "that is the difference between a line someone acts on and one they skim"
        )

    def test_it_names_where_to_get_the_dates(self, caplog):
        with caplog.at_level(logging.ERROR):
            ec.get_fomc_announcement_dates(self.FUTURE)
        assert "federalreserve.gov" in caplog.text

    def test_it_warns_once_per_year_not_per_call(self, caplog):
        with caplog.at_level(logging.ERROR):
            for _ in range(30):
                ec.get_fomc_announcement_dates(self.FUTURE)
        assert caplog.text.count("NO DATA FOR 2099") == 1, (
            "per-tick spam would bury the line it is meant to surface"
        )

    def test_the_predicate_still_answers_false_rather_than_raising(self):
        """Fail-open at the data layer is deliberate: raising here would take the
        whole fleet down over a calendar gap. The LOUDNESS is the control, and
        callers that must not guess use has_fomc_data()."""
        assert ec.is_fomc_announcement_day(datetime.date(self.FUTURE, 6, 10)) is False

    def test_mutation_control_a_silent_miss_would_be_caught(self, caplog):
        """Reintroduce the original defect: return [] with no log at all."""
        original = ec.get_fomc_announcement_dates

        def silent(year):
            return [d for i, d in enumerate(ec.FOMC_DATES.get(year, []))
                    if i % 2 == 1]

        try:
            ec.get_fomc_announcement_dates = silent
            with caplog.at_level(logging.ERROR):
                ec.get_fomc_announcement_dates(self.FUTURE)
            assert "NO DATA" not in caplog.text, (
                "MUTATION CONTROL: the silent implementation still logged — "
                "test_it_logs_an_error_naming_the_consequence would not catch it"
            )
        finally:
            ec.get_fomc_announcement_dates = original


# ---------------------------------------------------------------------------
# 4. 2026 is unchanged (the fix must not disturb the live year)
# ---------------------------------------------------------------------------

class TestTwentyTwentySixUnchanged:
    def test_december_2026_announcement_is_still_the_ninth(self):
        """The imminent one, and the reason flip_g_live.sh Guard 5 exists."""
        assert ec.is_fomc_announcement_day(datetime.date(2026, 12, 9))
        assert ec.is_fomc_t_plus_one(datetime.date(2026, 12, 10))

    def test_2026_still_has_eight_announcement_days(self):
        assert len(ec.get_fomc_announcement_dates(2026)) == 8

    def test_no_2026_date_was_excluded(self):
        assert not any(d.year == 2026 for d in ec.NO_POLICY_DECISION_DATES)

    def test_the_flip_window_this_week_reads_as_expected(self):
        """Mon 12-07 and Tue 12-08 clean, Wed 12-09 FOMC, Thu 12-10 T+1,
        Fri 12-11 clean — the basis for scheduling the G flip."""
        d = datetime.date
        assert not ec.is_fomc_announcement_day(d(2026, 12, 8))
        assert not ec.is_fomc_t_plus_one(d(2026, 12, 8))
        assert ec.is_fomc_announcement_day(d(2026, 12, 9))
        assert ec.is_fomc_t_plus_one(d(2026, 12, 10))
        assert not ec.is_fomc_announcement_day(d(2026, 12, 11))
        assert not ec.is_fomc_t_plus_one(d(2026, 12, 11))
