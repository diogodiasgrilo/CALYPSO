#!/usr/bin/env python3
"""
Event Calendar Module

Provides utilities for detecting market-moving events:
- FOMC (Federal Open Market Committee) meeting dates
- Major earnings dates for QQQ top holdings

Used by trading strategies to avoid entering positions before major events.
"""

import logging
from datetime import datetime, date, timedelta
from typing import List, Dict, Optional, Tuple
from dataclasses import dataclass
from enum import Enum

from shared.market_hours import get_us_market_time

logger = logging.getLogger(__name__)


class EventType(Enum):
    """Types of market-moving events."""
    FOMC = "FOMC Meeting"
    EARNINGS = "Earnings Release"
    JOBS_REPORT = "Jobs Report"
    CPI = "CPI Release"


@dataclass
class MarketEvent:
    """Represents a market-moving event."""
    event_type: EventType
    event_date: date
    description: str
    symbol: Optional[str] = None  # For earnings, the company symbol

    @property
    def days_until(self) -> int:
        """Calculate days until this event from today."""
        today = get_us_market_time().date()
        return (self.event_date - today).days


# ============================================================================
# FOMC Meeting Dates
# ============================================================================

# FOMC meets 8 times per year - dates are published annually
# Source: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm

FOMC_DATES_2024 = [
    date(2024, 1, 30), date(2024, 1, 31),   # Jan 30-31
    date(2024, 3, 19), date(2024, 3, 20),   # Mar 19-20
    date(2024, 4, 30), date(2024, 5, 1),    # Apr 30 - May 1
    date(2024, 6, 11), date(2024, 6, 12),   # Jun 11-12
    date(2024, 7, 30), date(2024, 7, 31),   # Jul 30-31
    date(2024, 9, 17), date(2024, 9, 18),   # Sep 17-18
    date(2024, 11, 6), date(2024, 11, 7),   # Nov 6-7
    date(2024, 12, 17), date(2024, 12, 18), # Dec 17-18
]

FOMC_DATES_2025 = [
    date(2025, 1, 28), date(2025, 1, 29),   # Jan 28-29
    date(2025, 3, 18), date(2025, 3, 19),   # Mar 18-19
    date(2025, 5, 6), date(2025, 5, 7),     # May 6-7
    date(2025, 6, 17), date(2025, 6, 18),   # Jun 17-18
    date(2025, 7, 29), date(2025, 7, 30),   # Jul 29-30
    date(2025, 9, 16), date(2025, 9, 17),   # Sep 16-17
    date(2025, 11, 5), date(2025, 11, 6),   # Nov 5-6
    date(2025, 12, 16), date(2025, 12, 17), # Dec 16-17
]

FOMC_DATES_2026 = [
    # Source: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
    # Announcement/press conference is on day 2 at 2:00 PM EST
    date(2026, 1, 27), date(2026, 1, 28),   # Jan 27-28
    date(2026, 3, 17), date(2026, 3, 18),   # Mar 17-18*
    date(2026, 4, 28), date(2026, 4, 29),   # Apr 28-29
    date(2026, 6, 16), date(2026, 6, 17),   # Jun 16-17*
    date(2026, 7, 28), date(2026, 7, 29),   # Jul 28-29
    date(2026, 9, 15), date(2026, 9, 16),   # Sep 15-16*
    date(2026, 10, 27), date(2026, 10, 28), # Oct 27-28
    date(2026, 12, 8), date(2026, 12, 9),   # Dec 8-9*
    # * = Summary of Economic Projections released
]

FOMC_DATES_2027 = [
    # Source: https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm
    # (revised tentative 2027 schedule; the originally-announced Dec 7-8 meeting
    # was DROPPED in the revision — do not re-add it from an older source).
    # Verified against the Fed's calendar page 2026-12-07.
    date(2027, 1, 26), date(2027, 1, 27),   # Jan 26-27
    date(2027, 3, 16), date(2027, 3, 17),   # Mar 16-17
    date(2027, 4, 27), date(2027, 4, 28),   # Apr 27-28
    date(2027, 6, 8), date(2027, 6, 9),     # Jun 8-9
    date(2027, 7, 27), date(2027, 7, 28),   # Jul 27-28
    date(2027, 9, 14), date(2027, 9, 15),   # Sep 14-15
    date(2027, 10, 26), date(2027, 10, 27), # Oct 26-27 — STRATEGY MEETING, NO
                                            # POLICY DECISION (see
                                            # NO_POLICY_DECISION_DATES below)
    date(2027, 11, 16), date(2027, 11, 17), # Nov 16-17
    # Each 2027 date is TENTATIVE until confirmed at the preceding meeting.
]

# Day-2 dates that are NOT policy-announcement days.
#
# The Fed's revised 2027 schedule dedicates October 26-27 to "broad monetary
# policy strategy issues" and states that the Committee announces its policy
# decision on the second day of every meeting EXCEPT that one. No decision and
# no press conference means not the high-volatility event the trading skips
# exist for — and treating it as one would ALSO wrongly black out Oct 28 via
# the T+1 rule, costing two sessions a year for an event that does not happen.
#
# Kept as an explicit exclusion rather than by omitting the meeting from
# FOMC_DATES_2027, so ``is_fomc_meeting_day`` (informational) and
# ``get_next_fomc_date`` still see a real meeting that is really happening.
NO_POLICY_DECISION_DATES = {
    date(2027, 10, 27),
}

# Combined FOMC dates
FOMC_DATES = {
    2024: FOMC_DATES_2024,
    2025: FOMC_DATES_2025,
    2026: FOMC_DATES_2026,
    2027: FOMC_DATES_2027,
}

# The last year with real data. Anything past this is a SILENT no-op unless the
# table is extended — which is the defect fixed on 2026-12-07: ``FOMC_DATES.get(
# year, [])`` returned an empty list for an unknown year, so from 2027-01-01
# every ``is_fomc_announcement_day()`` call would have answered False and the
# fleet's FOMC skips (A/B/C's ``fomc_announcement_skip``, the T+1 blackout, and
# variant G's live-seat skip that resolves blocker G-1) would ALL have gone
# inert without a single log line. Found 25 days before it would have bitten.
FOMC_COVERAGE_LAST_YEAR = max(FOMC_DATES)

# Warn-once memo so an unknown year is loud but not per-tick spam.
_warned_missing_years = set()


def has_fomc_data(year: int) -> bool:
    """Whether the FOMC calendar actually covers ``year``.

    Call this before trusting a False from :func:`is_fomc_announcement_day` —
    "not an FOMC day" and "we have no idea" are different answers, and only this
    function can tell them apart.
    """
    return bool(FOMC_DATES.get(year))


def get_fomc_dates(year: int) -> List[date]:
    """
    Get all FOMC meeting dates for a given year (both days of each meeting).

    Args:
        year: Year to get FOMC dates for

    Returns:
        List of FOMC meeting dates
    """
    return FOMC_DATES.get(year, [])


def get_fomc_announcement_dates(year: int) -> List[date]:
    """
    Get only FOMC announcement days for a given year (day 2 of each meeting).

    This is the day when the Fed releases its decision and the Chair holds
    a press conference at 2:00 PM EST. This is typically the high-volatility day.

    Args:
        year: Year to get FOMC announcement dates for

    Returns:
        List of FOMC announcement dates (day 2 of each meeting)
    """
    all_dates = FOMC_DATES.get(year, [])
    if not all_dates and year not in _warned_missing_years:
        # Loud ONCE per year asked. Silence here is what made this a latent
        # fleet-wide failure rather than an obvious one.
        _warned_missing_years.add(year)
        logger.error(
            "FOMC CALENDAR HAS NO DATA FOR %s — every is_fomc_announcement_day() "
            "call for that year will answer False, so EVERY FOMC skip in the fleet "
            "(fomc_announcement_skip, the T+1 blackout, variant G's live-seat "
            "skip) is INERT. Add FOMC_DATES_%s to shared/event_calendar.py from "
            "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm. "
            "Coverage currently ends %s.",
            year, year, FOMC_COVERAGE_LAST_YEAR,
        )
    # FOMC dates are stored as pairs [day1, day2, day1, day2, ...]
    # Return only day 2 (index 1, 3, 5, 7, ...), MINUS any day 2 the Fed has
    # said carries no policy decision (NO_POLICY_DECISION_DATES).
    return [
        d for i, d in enumerate(all_dates)
        if i % 2 == 1 and d not in NO_POLICY_DECISION_DATES
    ]


def is_fomc_meeting_day(check_date: date = None) -> bool:
    """
    Check if a specific date is ANY day of an FOMC meeting (day 1 or day 2).

    Use this for informational purposes (e.g., dashboard display). MKT-008
    uses is_fomc_announcement_day() for blocking. Day 1 is a regular meeting
    (no announcement). Day 2 has the 2:00 PM ET announcement.

    Args:
        check_date: Date to check (defaults to today)

    Returns:
        True if the date is any FOMC meeting day
    """
    if check_date is None:
        check_date = get_us_market_time().date()

    all_fomc_dates = get_fomc_dates(check_date.year)
    return check_date in all_fomc_dates


def is_fomc_announcement_day(check_date: date = None) -> bool:
    """
    Check if a specific date is an FOMC announcement day (day 2 only).

    Use this to block trading on FOMC days when the Fed releases its decision.

    Args:
        check_date: Date to check (defaults to today)

    Returns:
        True if the date is an FOMC announcement day
    """
    if check_date is None:
        check_date = get_us_market_time().date()

    announcement_dates = get_fomc_announcement_dates(check_date.year)
    return check_date in announcement_dates


def is_fomc_t_plus_one(check_date: date = None) -> bool:
    """
    Check if today is T+1 after an FOMC announcement (day after day 2).

    Research shows T+1 after FOMC is the most dangerous day for iron condors:
    66.7% down days, 23% more volatility than normal. Used by MKT-038 to force
    call-only entries on T+1.

    Args:
        check_date: Date to check (defaults to today)

    Returns:
        True if yesterday was an FOMC announcement day (day 2)
    """
    if check_date is None:
        check_date = get_us_market_time().date()

    yesterday = check_date - timedelta(days=1)
    return is_fomc_announcement_day(yesterday)


def get_next_fomc_date(from_date: date = None) -> Optional[date]:
    """
    Get the next FOMC meeting date from a given date.

    Args:
        from_date: Starting date (defaults to today)

    Returns:
        Next FOMC meeting date, or None if not found
    """
    if from_date is None:
        from_date = get_us_market_time().date()

    # Check current and next year
    for year in [from_date.year, from_date.year + 1]:
        dates = get_fomc_dates(year)
        for fomc_date in sorted(dates):
            if fomc_date >= from_date:
                return fomc_date

    return None


def is_fomc_approaching(days_ahead: int = 1, from_date: date = None) -> bool:
    """
    Check if an FOMC meeting is within the specified number of days.

    Args:
        days_ahead: Number of days to look ahead
        from_date: Starting date (defaults to today)

    Returns:
        True if FOMC meeting is within days_ahead days
    """
    if from_date is None:
        from_date = get_us_market_time().date()

    next_fomc = get_next_fomc_date(from_date)
    if next_fomc is None:
        return False

    days_until = (next_fomc - from_date).days
    return 0 <= days_until <= days_ahead


def get_fomc_blackout_range(days_before: int = 2) -> Tuple[Optional[date], Optional[date]]:
    """
    Get the current FOMC blackout range (if active).

    Args:
        days_before: Number of days before FOMC to start blackout

    Returns:
        Tuple of (blackout_start, fomc_date) if in blackout, else (None, None)
    """
    today = get_us_market_time().date()
    next_fomc = get_next_fomc_date(today)

    if next_fomc is None:
        return None, None

    blackout_start = next_fomc - timedelta(days=days_before)

    if blackout_start <= today <= next_fomc:
        return blackout_start, next_fomc

    return None, None


# ============================================================================
# Earnings Calendar (QQQ Top Holdings)
# ============================================================================

# QQQ top holdings that could significantly move the index
# These companies typically report earnings quarterly
QQQ_TOP_HOLDINGS = [
    "AAPL",   # Apple
    "MSFT",   # Microsoft
    "NVDA",   # NVIDIA
    "AMZN",   # Amazon
    "GOOGL",  # Alphabet Class A
    "GOOG",   # Alphabet Class C
    "META",   # Meta Platforms
    "TSLA",   # Tesla
    "AVGO",   # Broadcom
    "COST",   # Costco
]

# Typical quarterly earnings months
# Q1: April (fiscal Q1 ends March)
# Q2: July (fiscal Q2 ends June)
# Q3: October (fiscal Q3 ends September)
# Q4: January (fiscal Q4 ends December)

# Hardcoded earnings estimates - these should be updated quarterly
# Format: (year, month, day) - approximate dates, actual dates vary
EARNINGS_CALENDAR_2026 = {
    "AAPL": [
        date(2026, 1, 29),   # Q1 FY26 (fiscal Q1)
        date(2026, 4, 30),   # Q2 FY26
        date(2026, 7, 30),   # Q3 FY26
        date(2026, 10, 29),  # Q4 FY26
    ],
    "MSFT": [
        date(2026, 1, 27),   # Q2 FY26
        date(2026, 4, 28),   # Q3 FY26
        date(2026, 7, 28),   # Q4 FY26
        date(2026, 10, 27),  # Q1 FY27
    ],
    "NVDA": [
        date(2026, 2, 25),   # Q4 FY26
        date(2026, 5, 27),   # Q1 FY27
        date(2026, 8, 26),   # Q2 FY27
        date(2026, 11, 25),  # Q3 FY27
    ],
    "AMZN": [
        date(2026, 2, 5),    # Q4 2025
        date(2026, 4, 30),   # Q1 2026
        date(2026, 7, 30),   # Q2 2026
        date(2026, 10, 29),  # Q3 2026
    ],
    "GOOGL": [
        date(2026, 2, 4),    # Q4 2025
        date(2026, 4, 28),   # Q1 2026
        date(2026, 7, 28),   # Q2 2026
        date(2026, 10, 27),  # Q3 2026
    ],
    "META": [
        date(2026, 2, 4),    # Q4 2025
        date(2026, 4, 29),   # Q1 2026
        date(2026, 7, 29),   # Q2 2026
        date(2026, 10, 28),  # Q3 2026
    ],
    "TSLA": [
        date(2026, 1, 28),   # Q4 2025
        date(2026, 4, 22),   # Q1 2026
        date(2026, 7, 22),   # Q2 2026
        date(2026, 10, 21),  # Q3 2026
    ],
}


def get_upcoming_qqq_earnings(days_ahead: int = 7, from_date: date = None) -> List[MarketEvent]:
    """
    Get upcoming earnings for QQQ top holdings.

    Args:
        days_ahead: Number of days to look ahead
        from_date: Starting date (defaults to today)

    Returns:
        List of MarketEvent objects for upcoming earnings
    """
    if from_date is None:
        from_date = get_us_market_time().date()

    end_date = from_date + timedelta(days=days_ahead)
    upcoming = []

    for symbol, earnings_dates in EARNINGS_CALENDAR_2026.items():
        for earnings_date in earnings_dates:
            if from_date <= earnings_date <= end_date:
                event = MarketEvent(
                    event_type=EventType.EARNINGS,
                    event_date=earnings_date,
                    description=f"{symbol} Q{((earnings_date.month - 1) // 3) + 1} Earnings",
                    symbol=symbol
                )
                upcoming.append(event)

    return sorted(upcoming, key=lambda e: e.event_date)


def is_major_earnings_approaching(days_ahead: int = 1, from_date: date = None) -> bool:
    """
    Check if any major QQQ earnings are within the specified number of days.

    Args:
        days_ahead: Number of days to look ahead
        from_date: Starting date (defaults to today)

    Returns:
        True if major earnings are approaching
    """
    upcoming = get_upcoming_qqq_earnings(days_ahead, from_date)
    return len(upcoming) > 0


def get_next_earnings_date(symbol: str, from_date: date = None) -> Optional[date]:
    """
    Get the next earnings date for a specific symbol.

    Args:
        symbol: Stock symbol (e.g., "AAPL")
        from_date: Starting date (defaults to today)

    Returns:
        Next earnings date or None
    """
    if from_date is None:
        from_date = get_us_market_time().date()

    earnings_dates = EARNINGS_CALENDAR_2026.get(symbol.upper(), [])

    for earnings_date in sorted(earnings_dates):
        if earnings_date >= from_date:
            return earnings_date

    return None


# ============================================================================
# Combined Event Detection
# ============================================================================

def get_all_upcoming_events(days_ahead: int = 7, from_date: date = None) -> List[MarketEvent]:
    """
    Get all upcoming market-moving events.

    Args:
        days_ahead: Number of days to look ahead
        from_date: Starting date (defaults to today)

    Returns:
        List of MarketEvent objects sorted by date
    """
    if from_date is None:
        from_date = get_us_market_time().date()

    events = []

    # Add FOMC events
    end_date = from_date + timedelta(days=days_ahead)
    for year in [from_date.year, from_date.year + 1]:
        for fomc_date in get_fomc_dates(year):
            if from_date <= fomc_date <= end_date:
                event = MarketEvent(
                    event_type=EventType.FOMC,
                    event_date=fomc_date,
                    description="FOMC Meeting"
                )
                events.append(event)

    # Add earnings events
    events.extend(get_upcoming_qqq_earnings(days_ahead, from_date))

    return sorted(events, key=lambda e: e.event_date)


def is_event_approaching(days_ahead: int = 1, from_date: date = None) -> Tuple[bool, Optional[MarketEvent]]:
    """
    Check if any market-moving event is approaching.

    Args:
        days_ahead: Number of days to look ahead (default 1)
        from_date: Starting date (defaults to today)

    Returns:
        Tuple of (is_approaching, next_event)
    """
    events = get_all_upcoming_events(days_ahead, from_date)

    if events:
        return True, events[0]

    return False, None


def get_event_status_message(from_date: date = None) -> str:
    """
    Get a human-readable event status message.

    Args:
        from_date: Starting date (defaults to today)

    Returns:
        Status message describing upcoming events
    """
    if from_date is None:
        from_date = get_us_market_time().date()

    # Check next 7 days
    events = get_all_upcoming_events(days_ahead=7, from_date=from_date)

    if not events:
        return "No major events in the next 7 days"

    # Get most imminent event
    next_event = events[0]
    days_until = next_event.days_until

    if days_until == 0:
        return f"TODAY: {next_event.description}"
    elif days_until == 1:
        return f"TOMORROW: {next_event.description}"
    else:
        return f"In {days_until} days: {next_event.description}"


def should_close_for_event(
    days_before_fomc: int = 1,
    days_before_earnings: int = 1,
    from_date: date = None
) -> Tuple[bool, Optional[str]]:
    """
    Determine if positions should be closed due to upcoming events.

    Used by strategies to decide when to exit before major market events.

    Args:
        days_before_fomc: Days before FOMC to close
        days_before_earnings: Days before major earnings to close
        from_date: Starting date (defaults to today)

    Returns:
        Tuple of (should_close, reason)
    """
    if from_date is None:
        from_date = get_us_market_time().date()

    # Check FOMC
    next_fomc = get_next_fomc_date(from_date)
    if next_fomc:
        days_to_fomc = (next_fomc - from_date).days
        if 0 <= days_to_fomc <= days_before_fomc:
            return True, f"FOMC meeting in {days_to_fomc} day(s)"

    # Check major earnings
    upcoming_earnings = get_upcoming_qqq_earnings(days_before_earnings, from_date)
    if upcoming_earnings:
        next_earnings = upcoming_earnings[0]
        return True, f"{next_earnings.symbol} earnings in {next_earnings.days_until} day(s)"

    return False, None


# ============================================================================
# CPI Release Dates (Bureau of Labor Statistics)
# Source: https://www.bls.gov/schedule/news_release/cpi.htm
# ============================================================================

CPI_DATES_2026 = [
    date(2026, 1, 14),   # Dec 2025 CPI
    date(2026, 2, 11),   # Jan 2026 CPI
    date(2026, 3, 11),   # Feb 2026 CPI
    date(2026, 4, 14),   # Mar 2026 CPI
    date(2026, 5, 13),   # Apr 2026 CPI
    date(2026, 6, 10),   # May 2026 CPI
    date(2026, 7, 15),   # Jun 2026 CPI
    date(2026, 8, 12),   # Jul 2026 CPI
    date(2026, 9, 16),   # Aug 2026 CPI
    date(2026, 10, 14),  # Sep 2026 CPI
    date(2026, 11, 12),  # Oct 2026 CPI
    date(2026, 12, 10),  # Nov 2026 CPI
]

# ============================================================================
# Non-Farm Payrolls (NFP/Jobs Report) — typically first Friday of each month
# Source: https://www.bls.gov/schedule/news_release/empsit.htm
# Released at 8:30 AM ET (before market open)
# Note: BLS adjusts for holidays (Jan/May delayed to 2nd Friday, Jul on Thursday)
# ============================================================================

NFP_DATES_2026 = [
    date(2026, 1, 9),    # Dec 2025 NFP
    date(2026, 2, 6),    # Jan 2026 NFP
    date(2026, 3, 6),    # Feb 2026 NFP
    date(2026, 4, 3),    # Mar 2026 NFP
    date(2026, 5, 8),    # Apr 2026 NFP
    date(2026, 6, 5),    # May 2026 NFP
    date(2026, 7, 2),    # Jun 2026 NFP
    date(2026, 8, 7),    # Jul 2026 NFP
    date(2026, 9, 4),    # Aug 2026 NFP
    date(2026, 10, 2),   # Sep 2026 NFP
    date(2026, 11, 6),   # Oct 2026 NFP
    date(2026, 12, 4),   # Nov 2026 NFP
]


def is_opex_week(check_date: date = None) -> bool:
    """Check if date falls in monthly options expiration week (third Friday).

    Monthly OpEx = third Friday of the month. OpEx "week" = Mon-Fri containing
    that third Friday. OpEx weeks often have different volatility patterns.
    """
    if check_date is None:
        check_date = get_us_market_time().date()

    # Find third Friday of the month
    # First day of month
    first_day = check_date.replace(day=1)
    # Find first Friday (weekday 4)
    days_until_friday = (4 - first_day.weekday()) % 7
    first_friday = first_day + timedelta(days=days_until_friday)
    # Third Friday = first Friday + 14 days
    third_friday = first_friday + timedelta(days=14)

    # OpEx week = Monday through Friday containing third Friday
    opex_monday = third_friday - timedelta(days=third_friday.weekday())
    opex_friday = opex_monday + timedelta(days=4)

    return opex_monday <= check_date <= opex_friday


def get_economic_events_for_date(check_date: date = None) -> List[str]:
    """Return list of economic event names for a given date.

    Used for tagging daily_summaries with what events occurred.
    Returns e.g. ["CPI", "FOMC_T1"] or [] if no events.
    """
    if check_date is None:
        check_date = get_us_market_time().date()

    events = []

    # FOMC
    if is_fomc_meeting_day(check_date):
        if is_fomc_announcement_day(check_date):
            events.append("FOMC_ANNOUNCEMENT")
        else:
            events.append("FOMC_DAY1")

    if is_fomc_t_plus_one(check_date):
        events.append("FOMC_T1")

    # CPI (8:30 AM release — before market open, absorbed by entry time)
    if check_date in CPI_DATES_2026:
        events.append("CPI")

    # NFP/Jobs Report (8:30 AM release)
    if check_date in NFP_DATES_2026:
        events.append("NFP")

    # OpEx week
    if is_opex_week(check_date):
        events.append("OPEX_WEEK")

    return events


# ============================================================================
# Test
# ============================================================================

if __name__ == "__main__":
    print("=" * 70)
    print("EVENT CALENDAR TEST")
    print("=" * 70)

    today = get_us_market_time().date()
    print(f"\nToday: {today}")

    # Test FOMC dates
    print("\n" + "-" * 70)
    print(f"FOMC DATES FOR {today.year}")
    print("-" * 70)

    fomc_dates = get_fomc_dates(today.year)
    for d in sorted(fomc_dates):
        marker = " <-- UPCOMING" if d >= today else ""
        print(f"  {d.strftime('%Y-%m-%d (%A)')}{marker}")

    next_fomc = get_next_fomc_date()
    if next_fomc:
        days_until = (next_fomc - today).days
        print(f"\nNext FOMC: {next_fomc} ({days_until} days away)")
        print(f"FOMC approaching (within 2 days)? {is_fomc_approaching(2)}")

    # Test earnings
    print("\n" + "-" * 70)
    print("UPCOMING QQQ EARNINGS (Next 30 days)")
    print("-" * 70)

    upcoming = get_upcoming_qqq_earnings(days_ahead=30)
    if upcoming:
        for event in upcoming:
            print(f"  {event.event_date}: {event.description} ({event.days_until} days)")
    else:
        print("  No earnings in the next 30 days")

    # Test combined events
    print("\n" + "-" * 70)
    print("ALL UPCOMING EVENTS (Next 14 days)")
    print("-" * 70)

    all_events = get_all_upcoming_events(days_ahead=14)
    if all_events:
        for event in all_events:
            print(f"  {event.event_date}: {event.event_type.value} - {event.description}")
    else:
        print("  No events in the next 14 days")

    # Test event status
    print("\n" + "-" * 70)
    print("EVENT STATUS")
    print("-" * 70)
    print(f"  {get_event_status_message()}")

    # Test should_close
    print("\n" + "-" * 70)
    print("SHOULD CLOSE CHECK")
    print("-" * 70)
    should_close, reason = should_close_for_event()
    print(f"  Should close? {should_close}")
    if reason:
        print(f"  Reason: {reason}")

    print("\n" + "=" * 70)
