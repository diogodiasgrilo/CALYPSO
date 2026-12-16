"""UNAUTHENTICATED aggregate-only widget feed.

WHY THIS EXISTS
---------------
The Claude app's Home/Lock Screen widget cannot send a credential: its builder
forbids writing a login token into widget code and says plainly "use APIs that
need no key". `/api/widget` is correctly gated behind a scoped
`X-Widget-Token`, so a Claude widget gets {"detail":"Not authenticated"} from
it — the same silent failure the Scriptable widget lived with for ten weeks
after the 2026-08-03 account migration.

The alternative routes were measured and rejected (2026-12-16):
  * a Google Sheets connector — private, but needs a Sheets WRITER revived on
    the trading VM (a path retired in July) and is capped at a 30-minute
    refresh, 6x staler than this, on a 0DTE bot whose stops fire intraday;
  * a secret path — that is a credential again, and nginx's combined log format
    writes the full request line to disk.

WHAT THIS DELIBERATELY DOES NOT SERVE
-------------------------------------
Operator-approved exposure is AGGREGATE PERFORMANCE ONLY. This endpoint must
never describe a live position or the account behind it. Not served, ever:
strikes, conids/uics, option symbols, expiries, per-entry rows, order ids,
account id or value, buying power, margin, contract counts, credit collected,
stop levels, spread values.

The guarantee is structural, not editorial: `_project()` below builds the
response from an explicit ALLOWLIST of key names. A field added to
`/api/widget` or `/api/widget/fleet` later — including one naming a strike —
cannot appear here unless someone also adds its name to that list, which is a
reviewable act. A denylist would fail open on exactly the field nobody thought
of, which is how this class of leak normally happens.

It is read-only (no non-GET route), reuses the fleet endpoint's existing 60s
cache so the public path adds no new DB load, and is rate-limited in nginx
(dashboard/deploy/nginx-dashboard-public.conf).
"""

from fastapi import APIRouter

from dashboard.backend.routers.widget import get_widget_data, get_widget_fleet

router = APIRouter(tags=["public-widget"])

# Session-level aggregates. Every one of these is a roll-up across the day; none
# of them names an instrument, a strike, a price level or an account.
_TODAY_FIELDS = {
    "net_pnl": "net",
    "realized_pnl": "realized",
    "unrealized_pnl": "unrealized",
    "unattributed_pnl": "unattributed",
    "entries": "entries",
    "stops": "stops",
}

# Per-strategy board row. `spark` is a running-cumulative P&L curve — a shape,
# carrying no position data.
_ROW_FIELDS = ("id", "name", "today", "lifetime", "days", "live", "status", "spark")

# Group envelope. `comparable` matters: it is what stops a reader ranking a
# credit condor against a net-debit calendar.
_GROUP_FIELDS = ("id", "label", "pnl_shape", "comparable")


def _project(fleet: dict, live: dict) -> dict:
    """Rebuild the payload from the allowlist above. Never copy wholesale."""
    groups = []
    for g in fleet.get("groups") or []:
        rows = [
            {k: r.get(k) for k in _ROW_FIELDS}
            for r in (g.get("rows") or [])
        ]
        groups.append({**{k: g.get(k) for k in _GROUP_FIELDS}, "rows": rows})

    live_row = fleet.get("live") or {}
    return {
        "date": fleet.get("date", ""),
        "as_of": fleet.get("as_of", ""),
        "market_open": bool(fleet.get("market_open", False)),
        "next_entry": fleet.get("next_entry"),
        "next_entry_day": fleet.get("next_entry_day"),
        "status": live.get("status", "unknown"),
        "seat": {k: live_row.get(k) for k in _ROW_FIELDS},
        "today": {out: live.get(src) for src, out in _TODAY_FIELDS.items()},
        "lifetime": live.get("cumulative_pnl"),
        "groups": groups,
    }


@router.get("/api/public/widget")
async def get_public_widget():
    """Aggregate-only fleet + live-seat feed. No credential required.

    Serves the SAME numbers the authenticated widget serves, projected through
    the allowlist, so the two can never disagree the way the widget and the web
    dashboard did before 2026-12-16.
    """
    fleet = await get_widget_fleet()
    live = await get_widget_data()
    return _project(fleet, live)
