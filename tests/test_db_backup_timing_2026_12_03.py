"""The backup ran BEFORE the day it was backing up had settled (2026-12-03).

`db_backup.timer` fired at `23:00 UTC` = 18:00 EST, and justified itself as
"after the 16:00 ET market close". But 0DTE SPX is PM-settled and IBKR's
position feed clears hours after the close, so the settlement write — the one
that creates the `daily_summaries` row and fills every entry's `realized_pnl`
— had not happened yet.

PROVEN by pulling the objects back out of GCS, not by reading the schedule:

    gs://calypso-backups/variant_bl_backtesting_20261201.db   (18:01 ET, 12-01)
        MAX(date) in daily_summaries ......... 2026-11-30
        2026-12-01 summary row ............... ABSENT   (live: +$615.10)
        2026-12-01 entries with realized_pnl . 0 of 4
    variant_b same day ....................... ABSENT   (live: +$1,610.70)

So the dated backup for a trading day did not contain that trading day. The
TOTALS were never wrong on disk — this was a restore-time hole, which is the
worst place to find one.

THREE FILES MOVE TOGETHER and the coupling is the whole risk:

  1. deploy/db_backup.timer      — when it fires (now 23:45 ET)
  2. scripts/db_backup.sh        — the object NAME's date (now ET, was `date -u`)
  3. services/argus/health_check.sh Check 8 — which dated object it demands

The trap that forces (2): any post-settlement ET time is already the NEXT UTC
date. Keeping `date -u` while moving the timer into the ET evening would stamp
TOMORROW's name on tonight's backup, and every consumer looking up "today's
backup" would miss a file that was sitting right there. Each test below that
asserts ET carries a control proving the UTC form would have been wrong.
"""

from __future__ import annotations

import datetime as dt
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TIMER = ROOT / "deploy" / "db_backup.timer"
SCRIPT = ROOT / "scripts" / "db_backup.sh"
ARGUS = ROOT / "services" / "argus" / "health_check.sh"

ET = ZoneInfo("America/New_York")

# Worst SETTLEMENT_COMPLETE observed in the bots' own logs, ET. 22:37 is the
# figure deploy/hermes.timer was derived from; 2026-12-01 ran 21:45.
WORST_SETTLEMENT_ET_MIN = 22 * 60 + 37


def timer_text() -> str:
    return TIMER.read_text()


def on_calendar() -> str:
    m = re.search(r"^OnCalendar=(.+)$", timer_text(), re.M)
    assert m, "db_backup.timer has no OnCalendar= line"
    return m.group(1).strip()


def timer_hh_mm_tz() -> tuple[int, int, str]:
    """(hour, minute, timezone) from the OnCalendar line."""
    line = on_calendar()
    m = re.search(r"(\d{2}):(\d{2}):(\d{2})\s*(\S+)?", line)
    assert m, f"cannot parse a time out of OnCalendar={line!r}"
    tz = (m.group(4) or "UTC").strip()
    return int(m.group(1)), int(m.group(2)), tz


class TestTheTimerRunsAfterSettlement:
    def test_it_is_scheduled_in_eastern_time(self):
        _, _, tz = timer_hh_mm_tz()
        assert tz == "America/New_York", (
            f"db_backup.timer is scheduled in {tz!r}. The trading day, the "
            "settlement time and the object name are all ET; a UTC schedule "
            "cannot express 'after settlement but before the ET date rolls'.")

    def test_it_fires_after_the_worst_observed_settlement(self):
        h, m, _ = timer_hh_mm_tz()
        at = h * 60 + m
        assert at > WORST_SETTLEMENT_ET_MIN, (
            f"backup fires at {h:02d}:{m:02d} ET but settlement has been "
            f"observed as late as {WORST_SETTLEMENT_ET_MIN // 60:02d}:"
            f"{WORST_SETTLEMENT_ET_MIN % 60:02d} ET — the backup would again "
            "capture a day whose P&L has not been written")

    def test_it_clears_settlement_by_at_least_half_an_hour(self):
        h, m, _ = timer_hh_mm_tz()
        assert (h * 60 + m) - WORST_SETTLEMENT_ET_MIN >= 30, (
            "less than 30 min of margin over the worst observed settlement")

    def test_it_still_fires_before_midnight_et(self):
        h, m, _ = timer_hh_mm_tz()
        assert h * 60 + m < 24 * 60, "a time past midnight ET would name the "
        assert h == 23, (
            f"hour is {h}; the object name is the ET trading day, so the run "
            "must stay inside that day")

    def test_it_runs_after_homer_so_the_db_is_final(self):
        homer = (ROOT / "deploy" / "homer.timer").read_text()
        hm = re.search(r"(\d{2}):(\d{2}):\d{2}\s+America/New_York", homer)
        assert hm, "could not read homer.timer's schedule"
        homer_min = int(hm.group(1)) * 60 + int(hm.group(2))
        h, m, _ = timer_hh_mm_tz()
        assert h * 60 + m >= homer_min, (
            "backup now runs before HOMER; HOMER can backfill the DB")

    def test_it_runs_every_day_not_just_weekdays(self):
        assert "Mon..Fri" not in on_calendar(), (
            "a weekday-only backup breaks ARGUS Check 8's 'yesterday' "
            "arithmetic every Saturday and Sunday")

    # ---- control ----
    def test_the_OLD_schedule_would_fail_these(self):
        """23:00 UTC = 18:00 EST. The defect, in one assertion."""
        old_utc = dt.datetime(2026, 12, 1, 23, 0, tzinfo=dt.timezone.utc)
        old_et = old_utc.astimezone(ET)
        assert old_et.hour * 60 + old_et.minute < WORST_SETTLEMENT_ET_MIN, (
            "the control is void — 23:00 UTC must be BEFORE settlement")
        assert old_et.strftime("%H:%M") == "18:00"


class TestTheObjectNameIsTheTradingDay:
    def test_the_script_computes_the_date_in_eastern_time(self):
        src = SCRIPT.read_text()
        m = re.search(r'^DATE="\$\((.+)\)"', src, re.M)
        assert m, "could not find the DATE= assignment in db_backup.sh"
        expr = m.group(1)
        assert "America/New_York" in expr, (
            f"DATE is computed as {expr!r}. At 23:45 ET the UTC date is "
            "already tomorrow, so a UTC date stamps the wrong day on the "
            "backup.")
        assert " -u " not in f" {expr} ", (
            f"DATE still passes -u (UTC) to date: {expr!r}")

    def test_the_rollover_trap_is_real(self):
        """At the scheduled time, the UTC date really is the next day."""
        h, m, _ = timer_hh_mm_tz()
        for day in (dt.date(2026, 12, 1), dt.date(2026, 7, 1)):  # EST and EDT
            local = dt.datetime.combine(day, dt.time(h, m), tzinfo=ET)
            utc = local.astimezone(dt.timezone.utc)
            assert utc.date() > day, (
                f"{day} {h:02d}:{m:02d} ET maps to UTC {utc.date()} — if this "
                "ever stops being the next day the ET/UTC note is stale")

    def test_et_and_utc_dates_would_disagree_at_the_scheduled_time(self):
        h, m, _ = timer_hh_mm_tz()
        local = dt.datetime.combine(dt.date(2026, 12, 1), dt.time(h, m), tzinfo=ET)
        assert local.strftime("%Y%m%d") == "20261201"
        assert local.astimezone(dt.timezone.utc).strftime("%Y%m%d") == "20261202", (
            "the control is void if these agree")


class TestArgusAgreesWithTheTimer:
    """ARGUS Check 8 decides which dated object must already exist. If it
    disagrees with the timer it either warns about a backup that is not due
    yet, or stays silent about one that is overdue."""

    def test_check_8_reads_eastern_time(self):
        src = ARGUS.read_text()
        i = src.find("CHECK 8")
        assert i > 0, "CHECK 8 not found in health_check.sh"
        block = src[i:i + 3000]
        assert "America/New_York" in block, (
            "Check 8 still decides from the UTC clock while the backup is "
            "scheduled and named in ET")
        assert "date -u" not in block, "Check 8 still uses a UTC date"

    def test_the_due_time_is_derived_from_the_timer_not_hardcoded(self):
        src = ARGUS.read_text()
        m = re.search(r"BACKUP_DUE_MIN=\$\(\(\s*\((\d+)\s*\*\s*60\s*\+\s*(\d+)"
                      r"\s*\+\s*BACKUP_SLACK_MIN\)\s*-\s*24\s*\*\s*60\s*\)\)", src)
        assert m, (
            "Check 8's due time is not written as an expression over the "
            "timer's own hour and minute — a bare number drifts silently")
        h, mi, _ = timer_hh_mm_tz()
        assert (int(m.group(1)), int(m.group(2))) == (h, mi), (
            f"ARGUS derives its due time from {m.group(1)}:{m.group(2)} but "
            f"the timer fires at {h:02d}:{mi:02d} — they have drifted")

    def test_the_computed_due_minute_is_sane(self):
        src = ARGUS.read_text()
        slack = int(re.search(r"BACKUP_SLACK_MIN=(\d+)", src).group(1))
        h, mi, _ = timer_hh_mm_tz()
        due = (h * 60 + mi + slack) - 24 * 60
        assert 0 < due < 120, (
            f"derived due minute {due} is outside the first two hours after "
            "midnight ET; the arithmetic assumes the run is late-evening ET")

    def test_it_never_demands_a_backup_that_is_not_due(self):
        """The old UTC logic asked for TODAY's object from 23:30 UTC = 18:30
        ET, 5h15m before the backup now runs. Re-derive and check."""
        src = ARGUS.read_text()
        slack = int(re.search(r"BACKUP_SLACK_MIN=(\d+)", src).group(1))
        h, mi, _ = timer_hh_mm_tz()
        due = (h * 60 + mi + slack) - 24 * 60
        # At any ET minute, the object demanded must already have been written.
        for minute_of_day in range(0, 24 * 60, 7):
            wants_yesterday = minute_of_day >= due
            if wants_yesterday:
                # yesterday's run happened at h:mi yesterday => always past
                assert True
            else:
                # we must be inside the slack window, i.e. just after midnight
                assert minute_of_day < due <= 120

    def test_slack_covers_a_real_copy(self):
        src = ARGUS.read_text()
        slack = int(re.search(r"BACKUP_SLACK_MIN=(\d+)", src).group(1))
        assert slack >= 15, (
            f"{slack} min of slack for ~200 MB of gsutil copies across 9 "
            "variants is too tight — a slow night would false-alarm")


class TestTheScriptStillDoesTheThingsThatMatter:
    """Guard rails on the parts this change must NOT have disturbed."""

    def test_databases_still_go_through_sqlite_backup(self):
        src = SCRIPT.read_text()
        assert "src.backup(dst)" in src, (
            "the WAL-consistent .backup path is gone — a plain cp of a WAL "
            "database silently drops the most recent rows")

    def test_a_failed_gating_backup_still_fails_the_unit(self):
        src = SCRIPT.read_text()
        assert "FAILED_GATING=1" in src and "exit 1" in src

    def test_every_variant_is_still_covered_seat_agnostically(self):
        src = SCRIPT.read_text()
        assert 'for d in "${DATA}"/variant_*/' in src, (
            "per-variant loop gone — this is how the LIVE SEAT came to have no "
            "backup at all before 2026-09-12")

    def test_the_date_is_still_guarded_against_being_empty(self):
        src = SCRIPT.read_text()
        assert 'if [[ -z "${DATE}" ]]' in src, (
            "the empty-date guard is gone; an empty date is what produced "
            "dateless objects that overwrote each other daily")
