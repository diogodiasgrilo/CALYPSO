"""The public widget feed must stay aggregate-only, structurally.

Operator decision 2026-12-16: expose aggregate PERFORMANCE without a credential
so the Claude app's Home Screen widget can read it (that widget cannot send one
at all). The approved exposure stops at roll-ups. Nothing here may describe a
live position or the account behind it.

The test that matters is `test_a_new_upstream_field_cannot_leak`: it feeds the
projector a payload stuffed with the fields we never publish — strikes, conids,
account value, order ids — and asserts none reaches the output. That is what
makes the allowlist a guarantee instead of a comment, and it is why the
projector copies by key name rather than filtering a denylist: a denylist fails
open on precisely the field nobody thought of.
"""

import pytest

from dashboard.backend.routers.public_widget import _project, _ROW_FIELDS


# Every one of these would be a real leak. Kept as substrings so a variant
# spelling (short_call_strike, call_conid, avgPrice) is caught too.
_FORBIDDEN = (
    "strike", "conid", "uic", "expiry", "expiration", "occ", "symbol",
    "order_id", "orderid", "coid", "account", "balance", "buying_power",
    "margin", "contracts", "credit", "debit", "stop_level", "spread_value",
    "position", "leg", "fill", "avgprice", "quantity", "token", "secret",
)


def _flatten(obj, path=""):
    """Every key name and string value in the payload, with its path."""
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.append((f"{path}/{k}", str(k)))
            out += _flatten(v, f"{path}/{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += _flatten(v, f"{path}[{i}]")
    elif isinstance(obj, str):
        out.append((path, obj))
    return out


def _upstream(extra_row=None, extra_top=None):
    """A fleet+live pair shaped like the real endpoints."""
    row = {
        "id": "g", "name": "G Strangle", "today": -155.55, "lifetime": 5162.15,
        "days": 80, "spark": [1.0, 2.0], "live": True, "status": "live",
    }
    row.update(extra_row or {})
    fleet = {
        "date": "2026-12-16", "as_of": "14:35", "market_open": True,
        "next_entry": "11:15", "next_entry_day": None,
        "live": dict(row),
        "groups": [{
            "id": "undefined_risk_0dte", "label": "Undefined risk 0DTE",
            "pnl_shape": "credit", "comparable": False, "rows": [row],
        }],
    }
    fleet.update(extra_top or {})
    live = {
        "status": "monitoring", "net_pnl": -155.55, "realized_pnl": -460.0,
        "unrealized_pnl": 312.5, "unattributed_pnl": 0.0,
        "entries": 2, "stops": 3, "cumulative_pnl": 5162.15,
    }
    return fleet, live


# --------------------------------------------------------------------------
# The containment guarantee
# --------------------------------------------------------------------------

def test_a_new_upstream_field_cannot_leak():
    """THE test. Stuff the upstream with everything we never publish."""
    leaky = {
        "short_call_strike": 7175.0, "short_put_strike": 6895.0,
        "call_conid": 801234567, "put_uic": 801234568,
        "account_id": "DU1234567", "account_value": 1043887.12,
        "buying_power": 998000.0, "margin_used": 10942.3,
        "contracts": 1, "total_credit": 1035.0, "stop_level": 710.0,
        "order_id": "1760501598", "coid": "abc-123",
        "positions": [{"conid": 1, "quantity": -2}],
        "option_symbol": "SPXW  261216P06895000",
        "expiry": "2026-12-16", "avgPrice": "3.30",
    }
    got = _project(*_upstream(extra_row=leaky, extra_top=leaky))
    # KEY NAMES must never contain a forbidden term. Values are checked by the
    # next test (by value, which is the stronger check) -- scanning values here
    # would flag `pnl_shape: "credit"`, which is the group's STRUCTURAL shape
    # ("credit" vs "debit"), not an amount of credit. Conflating the two is the
    # same units confusion this project has recorded three times.
    for path, text in _flatten(got):
        if not path.endswith("/" + text):
            continue                      # a value, not a key
        low = text.lower()
        for bad in _FORBIDDEN:
            assert bad not in low, f"{bad!r} leaked as a key at {path}"


def test_the_leaky_values_are_absent_not_merely_renamed():
    """A value can leak under an innocent key. Check the numbers themselves."""
    leaky = {"short_put_strike": 6895.0, "account_value": 1043887.12,
             "order_id": "1760501598"}
    got = _project(*_upstream(extra_row=leaky, extra_top=leaky))
    blob = repr(got)
    for v in ("6895", "1043887", "1760501598"):
        assert v not in blob, f"{v} present in {blob[:400]}"


def test_rows_carry_only_allowlisted_keys():
    got = _project(*_upstream(extra_row={"short_call_strike": 7175.0}))
    for g in got["groups"]:
        for r in g["rows"]:
            assert set(r) == set(_ROW_FIELDS)
    assert set(got["seat"]) == set(_ROW_FIELDS)


def test_control_the_leaky_fixture_really_is_leaky():
    """If the fixture were clean the test above would pass vacuously."""
    fleet, _ = _upstream(extra_row={"short_call_strike": 7175.0})
    assert any("strike" in k.lower()
               for _, k in _flatten(fleet["groups"][0]["rows"][0]))


def test_control_a_wholesale_copy_would_fail():
    """Prove the allowlist is what protects us, not the fixture's shape."""
    leaky = {"short_call_strike": 7175.0}
    fleet, live = _upstream(extra_row=leaky)
    naive = {"groups": fleet["groups"]}          # what copying wholesale gives
    assert any("strike" in k.lower() for _, k in _flatten(naive))


# --------------------------------------------------------------------------
# The numbers it DOES serve
# --------------------------------------------------------------------------

def test_it_serves_the_corrected_pnl_not_realized_only():
    """The whole reason the widget was rebuilt. -155.55, never -468.05."""
    got = _project(*_upstream())
    assert got["today"]["net"] == pytest.approx(-155.55)
    assert got["today"]["unrealized"] == pytest.approx(312.5)
    assert got["today"]["realized"] == pytest.approx(-460.0)


def test_group_comparability_survives():
    """Without it a reader ranks a condor against a calendar."""
    got = _project(*_upstream())
    assert got["groups"][0]["comparable"] is False
    assert got["groups"][0]["pnl_shape"] == "credit"


def test_missing_upstream_keys_degrade_to_none_not_crash():
    got = _project({}, {})
    assert got["groups"] == []
    assert got["today"]["net"] is None
    assert got["market_open"] is False


# --------------------------------------------------------------------------
# Auth posture
# --------------------------------------------------------------------------

def test_public_route_answers_with_no_credential():
    from fastapi.testclient import TestClient
    from dashboard.backend.main import app
    assert TestClient(app).get("/api/public/widget").status_code == 200


def test_the_guarded_routers_still_carry_their_dependencies():
    """Assert the WIRING, not a status code.

    Status codes cannot express this here: with no accounts configured
    `require_session` is a deliberate dev no-op, so a local TestClient gets 200
    from guarded routes and a naive 401 assertion would pass while proving
    nothing -- and would keep passing if someone unmounted the guard. Checking
    that the dependency is attached holds in every environment.
    """
    import inspect
    from dashboard.backend import main as m
    src = inspect.getsource(m)
    assert "app.include_router(public_widget.router)" in src, \
        "the public router must stay dependency-free"
    for guarded in ("strategies.router", "variants.router", "hydra.router",
                    "metrics.router", "long_strangle.router"):
        assert f"app.include_router({guarded}, dependencies=_api_guard)" in src, \
            f"{guarded} lost its session guard"
    assert ("app.include_router(widget.router, "
            "dependencies=[Depends(require_widget_token)])") in src, \
        "the scoped-token guard on /api/widget was loosened"


def test_public_router_is_read_only():
    """No write verb may ever appear on this router."""
    from dashboard.backend.routers.public_widget import router
    for r in router.routes:
        assert set(getattr(r, "methods", set())) <= {"GET", "HEAD"}
