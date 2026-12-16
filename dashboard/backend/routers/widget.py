"""Widget endpoint for iOS Scriptable and Siri shortcuts."""

from typing import Optional

from fastapi import APIRouter

from dashboard.backend.config import settings
from dashboard.backend.services.state_reader import StateFileReader
from dashboard.backend.services.metrics_reader import MetricsFileReader
from dashboard.backend.services.market_status import get_current_status
from dashboard.backend.services.variant_readers import (
    live_state_file, live_metrics_file,
)

router = APIRouter(tags=["widget"])

# Readers for the CURRENT live seat, cached per resolved path so the iOS widget
# follows a C<->B swap with no restart.
_state_readers: dict[str, StateFileReader] = {}
_metrics_readers: dict[str, MetricsFileReader] = {}


def _live_state_reader() -> StateFileReader:
    key = str(live_state_file())
    if key not in _state_readers:
        _state_readers[key] = StateFileReader(live_state_file())
    return _state_readers[key]


def _live_metrics_reader() -> MetricsFileReader:
    key = str(live_metrics_file())
    if key not in _metrics_readers:
        _metrics_readers[key] = MetricsFileReader(live_metrics_file())
    return _metrics_readers[key]


def _entry_dot(e: dict) -> str:
    """Classify one entry into a widget status dot.

    A SKIPPED entry (no trade placed) gets its OWN 'skipped' dot rather than
    falling through to 'expired' — 'expired' reads as a kept-credit win, so a
    no-trade day of skips would otherwise look like a day of winners (dashboard
    audit 2026-07-22).

    2026-07-31: a genuine order-EXECUTION FAILURE also sets both *_side_skipped
    flags (see dashboard/backend/routers/variants.py _entry_disposition's
    docstring for the full incident) — must be checked before the generic
    'skipped' branch, else it renders identically to a routine strategic skip
    on the widget too, the same blind spot this fix closes everywhere else.
    """
    if e.get("is_complete"):
        if e.get("execution_failed"):
            return "failed"
        if e.get("call_side_stopped") or e.get("put_side_stopped"):
            return "stopped"
        if e.get("call_side_skipped") and e.get("put_side_skipped"):
            return "skipped"
        return "expired"
    if e.get("entry_time"):
        return "active"
    return "pending"


@router.get("/api/widget")
async def get_widget_data():
    """Flat JSON for iOS Scriptable widget and Siri shortcuts.

    Returns a simplified view optimized for small displays.
    """
    # `current()`, not `get_cached() or read_latest()`: nothing polls these
    # readers, so the old pattern served the first read for the life of the
    # process and the widget showed 5-day-old numbers (2026-11-21).
    state = _live_state_reader().current()
    metrics = _live_metrics_reader().current()
    market = get_current_status()

    if not state:
        return {
            "status": "offline",
            "summary": "HYDRA dashboard cannot read state file.",
        }

    entries = state.get("entries", [])
    completed = state.get("entries_completed", 0)
    total_stops = state.get("call_stops_triggered", 0) + state.get("put_stops_triggered", 0)

    # Today's P&L comes from the dashboard's OWN summary builder, never from a
    # second calculation here.
    #
    # 2026-12-16: this line used to be
    #     net_pnl = total_realized_pnl - total_commission
    # which DROPS two components the web dashboard includes:
    #
    #   * `unrealized_pnl` — credit already collected on a side that is still
    #     open. A short side that has not been stopped is carrying its full
    #     credit toward expiry, so omitting it understates the day by exactly
    #     that credit. The error is SYSTEMATICALLY NEGATIVE and largest while
    #     positions are open, i.e. all session, converging to 0 only at
    #     settlement. Measured on variant G at 12:58 ET: widget -$468.05
    #     against the web dashboard's -$190.55, a $277.50 gap, on a day the
    #     phone therefore reported as 2.5x worse than it was.
    #   * `unattributed_pnl` — P&L from a failed entry that never became a
    #     position. 0 most days; +$5,995 on 2026-09-24.
    #
    # Same defect class as the ~$1,966 lifetime-card drift of 2026-07-22 and
    # the EntryCard sign reversal of 2026-12-03: a parallel re-implementation
    # of a number the dashboard already computes. Reuse, don't re-derive.
    from dashboard.backend.routers.variants import _summary_from_state
    summary_live = _summary_from_state(state) or {}
    net_pnl = summary_live.get("net_pnl", 0.0)
    unrealized = summary_live.get("unrealized_pnl", 0.0)
    unattributed = summary_live.get("unattributed_pnl", 0.0)
    credit = state.get("total_credit_received", 0)
    bot_state = state.get("state", "Unknown")

    # Build spoken summary for Siri
    pnl_word = "plus" if net_pnl >= 0 else "minus"
    pnl_abs = abs(net_pnl)
    summary = (
        f"HYDRA {bot_state.lower()}. "
        f"{completed} entries, {total_stops} stops. "
        f"Net P and L: {pnl_word} {pnl_abs:.0f} dollars."
    )

    # Entry status dots for medium widget
    entry_dots = [_entry_dot(e) for e in entries]

    # Pad to scheduled entry count (base + conditional, read from state)
    schedule = state.get("entry_schedule", {})
    total_scheduled = len(schedule.get("base", [])) + len(schedule.get("conditional", []))
    pad_to = max(total_scheduled, 3)  # at least 3
    while len(entry_dots) < pad_to:
        entry_dots.append("pending")

    # Lifetime P&L must match the web dashboard's /api/metrics/cumulative card:
    # apply the SAME DB-canonical override + baseline rebase, else the widget
    # shows the raw metrics-file value (which still includes pre-baseline legacy
    # history the rest of the dashboard excludes) — the iOS widget and the web
    # card disagreed by ~$1,966 (dashboard audit 2026-07-22).
    from dashboard.backend.services.db_reader import apply_db_cumulative
    from dashboard.backend.services.variant_readers import canonical_db_reader, live_baseline_date

    cumulative_pnl = 0
    if metrics:
        try:
            overrides = await canonical_db_reader().get_cumulative_overrides(live_baseline_date())
            rebased = apply_db_cumulative(dict(metrics), overrides) or {}
            cumulative_pnl = rebased.get("cumulative_pnl", metrics.get("cumulative_pnl", 0))
        except Exception:
            cumulative_pnl = metrics.get("cumulative_pnl", 0)

    # Phase 2 X-1: expose contract count so iOS widget can show a [Nc] badge
    # next to P&L. Prefer state file's explicit field, fall back to max across
    # per-entry contracts, then 1.
    contracts = (
        state.get("contracts_per_entry")
        or max((e.get("contracts", 1) for e in entries), default=1)
        or 1
    )

    return {
        "status": bot_state.lower(),
        "market_open": market.get("is_open", False),
        "net_pnl": round(net_pnl, 2),
        # Realized-only, exposed separately so the tile can show how much of
        # the day is still open rather than implying it is all locked in.
        "realized_pnl": round(state.get("total_realized_pnl", 0), 2),
        "unrealized_pnl": round(unrealized, 2),
        "unattributed_pnl": round(unattributed, 2),
        "gross_pnl": round(state.get("total_realized_pnl", 0), 2),
        "credit": round(credit, 2),
        "commission": round(state.get("total_commission", 0), 2),
        "entries": completed,
        "stops": total_stops,
        "entry_dots": entry_dots,
        "cumulative_pnl": round(cumulative_pnl, 2),
        "date": state.get("date", ""),
        "as_of": _et_now_hhmm(),
        "summary": summary,
        "contracts_per_entry": contracts,
    }


# ---------------------------------------------------------------------------
# Fleet view (2026-10-22) — every strategy, grouped by COMPARABILITY
# ---------------------------------------------------------------------------
#
# /api/widget serves the live seat alone, which is how it was written in March.
# That makes the home screen a very narrow window on a 9-strategy fleet, so this
# adds the whole board for the Large widget.
#
# Deliberately NOT a single ranked leaderboard, for reasons that are properties
# of the data rather than taste:
#
#   * Cross-group ranking is the one comparison this system exists to prevent.
#     A credit iron condor, a net-debit calendar and a naked strangle do not
#     share a P&L axis — hence `comparable` on GroupMeta and the group-scoping of
#     every /compare command.
#   * Raw dollars rank by SIZE, not edge. A is 1 contract at 75pt; bl/b/c are 7
#     at 5pt; H trades SPY (~1/70th of bl's notional at 1 contract). On the same
#     55 days A returned -$23.55 against B-A's -$432.10 — size scaled the loss.
#   * Lifetimes span DIFFERENT ERAS. Measured 2026-10-22: bl has 9 days of
#     history against c's 94. `days` is returned per row so the number can be
#     read honestly rather than compared blind.
#   * 8 of the 9 are dry-run. Ranking simulated fills against the one live seat
#     would be a category error.
#
# So: grouped, best-first WITHIN a group, live flagged, no global #1.




def _et_now_hhmm() -> str:
    """Exchange-time HH:MM, or "" if the clock is unreadable."""
    try:
        from shared.market_hours import get_us_market_time
        return get_us_market_time().strftime("%H:%M")
    except Exception:  # noqa: BLE001
        return ""



def _next_entry_day_label() -> Optional[str]:
    """``None`` when the next entry is TODAY, else a short weekday ("Mon").

    The widget showed "12:15 / next entry" at 8:30pm on a SUNDAY. `next_entry`
    is read from `entry_schedule[next_entry_index]`, which resets to slot 0
    overnight and has no idea the market is shut — so on a weekend or holiday
    it confidently names a time that is a day or more away. That is a factually
    wrong statement on the face of the tile, not merely an unclear one.

    `get_next_market_open` already skips weekends and holidays, so it is the
    single source of truth for when the bot can next trade.
    """
    try:
        from shared.market_hours import (
            get_us_market_time, get_next_market_open, is_market_open,
        )
        now = get_us_market_time()
        if is_market_open(now):
            return None                      # trading right now
        nxt, _secs = get_next_market_open()
        if nxt.date() == now.date():
            return None                      # later today — a bare time is right
        return nxt.strftime("%a")            # "Mon"
    except Exception:  # noqa: BLE001
        return None


def _next_entry_time(vid: str):
    """The live seat's NEXT scheduled entry (ET "HH:MM"), or None.

    Read from the bot's OWN pointer — `next_entry_index` into
    `entry_schedule.base` — rather than re-derived from the clock, so a slot
    the bot has already consumed, skipped or capped away is never advertised
    as still to come.
    """
    try:
        from dashboard.backend.services.variant_readers import state_file_for
        import json as _json
        with open(state_file_for(vid)) as fh:
            st = _json.load(fh)
        sched = (st.get("entry_schedule") or {}).get("base") or []
        idx = int(st.get("next_entry_index") or 0)
        if 0 <= idx < len(sched):
            return str(sched[idx])
    except Exception:  # noqa: BLE001
        pass
    return None


def _spark_series(summaries: list, points: int = 16) -> list:
    """A downsampled running-cumulative curve for the widget's sparkline.

    Reuses the dashboard's own definition of "cumulative" (variants.py
    `_cumulative_series`) rather than inventing a second one — a parallel
    calculation here is exactly how the widget's lifetime card drifted ~$1,966
    from the web card before the 2026-07-22 fix.

    Downsampled to at most `points` because a 95-day curve rendered into ~40pt
    of width resolves to nothing finer, and the payload is fetched by a phone
    every 15 minutes.
    """
    if not summaries:
        return []
    from dashboard.backend.routers.variants import _cumulative_series
    series = [p["cumulative"] for p in _cumulative_series(summaries)]
    if len(series) <= points:
        return series
    step = (len(series) - 1) / float(points - 1)
    # Always keep the FIRST and LAST point: the endpoints are what make the
    # shape readable, and a naive stride can drop the latest value entirely.
    return [series[min(len(series) - 1, int(round(i * step)))] for i in range(points)]


_FLEET_TTL_S = 60.0
_fleet_cache: dict = {"at": 0.0, "payload": None}


def _variant_today_pnl(vid: str) -> float:
    """Today's net from the variant's STATE file, not daily_summaries.

    daily_summaries is only written at settlement, so during the session it
    carries yesterday — reading it here would show a stale number all day on
    the one view meant to be glanceable.

    2026-12-16: this carried the SAME realized-only defect as the live-seat
    endpoint (see get_widget_data), so every row of the fleet board understated
    its variant for the whole session, not just the live seat. It now routes
    through the dashboard's own summary builder, which is the single definition
    of "today's P&L" on this project.
    """
    try:
        from dashboard.backend.services.variant_readers import state_file_for
        from dashboard.backend.routers.variants import _summary_from_state
        import json as _json
        with open(state_file_for(vid)) as fh:
            st = _json.load(fh)
        return round(float((_summary_from_state(st) or {}).get("net_pnl", 0.0) or 0.0), 2)
    except Exception:  # noqa: BLE001
        return 0.0


@router.get("/api/widget/fleet")
async def get_widget_fleet():
    """Every strategy's today + lifetime, grouped by comparability group."""
    import time as _time
    now = _time.monotonic()
    if _fleet_cache["payload"] is not None and now - _fleet_cache["at"] < _FLEET_TTL_S:
        return _fleet_cache["payload"]

    from dashboard.backend.config import settings as _settings
    from dashboard.backend.services.variant_readers import (
        db_reader_for_variant, live_seat_id, state_file_for,
    )
    from shared import strategy_taxonomy as tax

    market = get_current_status()
    seat = live_seat_id()
    groups: dict[str, dict] = {}

    for sid, meta in tax.STRATEGIES.items():
        # Skip anything with no state file on this host — that is how `bm`
        # (real-money, built but never installed) excludes itself, instead of a
        # hardcoded name that a future variant would silently fall foul of.
        try:
            if not state_file_for(sid).exists():
                continue
        except Exception:  # noqa: BLE001
            continue

        lifetime, days, spark = None, 0, []
        try:
            baseline = getattr(_settings, f"variant_{sid}_baseline_date", "") or ""
            reader = db_reader_for_variant(sid)
            ov = await reader.get_cumulative_overrides(baseline)
            lifetime = (ov or {}).get("cumulative_pnl")
            summaries = await reader.get_all_summaries(baseline)
            days = len(summaries)
            spark = _spark_series(summaries)
        except Exception:  # noqa: BLE001
            pass  # a variant with no DB yet shows "-", never breaks the board

        g = tax.GROUPS.get(meta.group_id)
        bucket = groups.setdefault(meta.group_id, {
            "id": meta.group_id,
            "label": getattr(g, "label", meta.group_id) if g else meta.group_id,
            "pnl_shape": getattr(g, "pnl_shape", meta.pnl_shape) if g else meta.pnl_shape,
            "comparable": bool(getattr(g, "comparable", False)) if g else False,
            "rows": [],
        })
        bucket["rows"].append({
            "id": sid,
            "name": meta.ui_name or sid.upper(),
            "today": _variant_today_pnl(sid),
            "lifetime": round(lifetime, 2) if isinstance(lifetime, (int, float)) else None,
            "days": days,
            "spark": spark,
            "live": sid == seat,
            "status": str(meta.status),
        })

    # Best-first WITHIN each group. A row with no lifetime sorts last rather
    # than being treated as a zero, which would rank "no data yet" above a
    # genuine loss.
    for b in groups.values():
        b["rows"].sort(key=lambda r: (r["lifetime"] is None,
                                      -(r["lifetime"] or 0.0)))

    ordered = [groups[gid] for gid in tax.GROUPS if gid in groups]
    live_row = next((r for b in ordered for r in b["rows"] if r["live"]), None)

    # The ET trading date, from the project's canonical exchange clock.
    # get_current_status() carries NO date field — using market.get("date")
    # would have shipped "" straight into the widget's staleness check, which
    # treats a falsy date as "cannot tell" and would silently disable the stale
    # warning on the fleet view forever.
    try:
        from shared.market_hours import get_us_market_time
        et_date = get_us_market_time().strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        et_date = ""

    payload = {
        "date": et_date,
        # WHEN this data was read, in exchange time. A widget renders once and
        # then sits there ageing, so it cannot display "N minutes ago" — that
        # number would freeze at the moment of drawing and become a lie. A
        # TIMESTAMP stays true however long the tile sits, and the reader
        # compares it against their own clock.
        #
        # Stamped where the payload is BUILT, so it is inside the 60s cache and
        # honestly reports the age of the figures rather than of the request.
        "as_of": _et_now_hhmm(),
        "next_entry": _next_entry_time(seat),
        # None when that entry is today; a weekday when it is not, so the tile
        # can say "Mon 12:15" instead of a bare "12:15" on a Sunday evening.
        "next_entry_day": _next_entry_day_label(),
        "market_open": market.get("is_open", False),
        "live": live_row,
        "groups": ordered,
    }
    _fleet_cache.update(at=now, payload=payload)
    return payload
