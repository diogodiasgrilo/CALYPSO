"""Strategy-grouping redesign — dashboard BACKEND API (Phase 5).

Pins the new taxonomy-driven /api/strategies/* router:
  * /meta returns the 2 comparability groups + every registered strategy
    (incl. the pre-staged calendar variant E), sourced from
    shared.strategy_taxonomy — no hardcoded letters, NO file paths leaked.
  * group comparison is SHAPE-DISTINCT by pnl_shape: the calendar group's
    payload carries NO IC keys (total_credit / buffer / spread-width), the IC
    group's is credit-shaped.
  * a per-strategy snapshot for a not-yet-running variant returns
    available:false (never a 500).
  * the router is behind the _api_guard (a valid account session is required).

The dashboard backend runs in its own venv (FastAPI). Skip cleanly in the main
bot suite where it isn't installed; this runs in the dashboard env (and the VM).
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

import pyotp  # noqa: E402

import dashboard.backend.config as cfg_mod  # noqa: E402
from dashboard.backend.config import settings  # noqa: E402
from dashboard.backend.services import auth_crypto, auth_db  # noqa: E402


def _enroll_and_login(client, username="tester", password="initial-temp-password-1"):
    """Create an account and complete the full login/2FA flow so the
    TestClient's cookie jar carries a valid session for subsequent requests."""
    # The /login + /verify-totp rate limiter is a module-level in-memory dict
    # (dashboard/backend/routers/auth.py) shared across the whole pytest
    # process — clear it so this fixture doesn't get 429'd by unrelated tests
    # that already hit those endpoints from the same fake TestClient IP.
    from dashboard.backend.routers import auth as auth_router_module
    auth_router_module._rate_buckets.clear()
    auth_router_module._pending.clear()

    auth_db.init_db(settings.dashboard_auth_db)
    auth_db.create_user(settings.dashboard_auth_db, username, auth_crypto.hash_password(password))
    r = client.post("/api/auth/login", json={"username": username, "password": password})
    pending = r.json()["pending_token"]
    r = client.post(
        "/api/auth/change-password",
        json={"pending_token": pending, "new_password": "a-brand-new-strong-password-2"},
    )
    pending = r.json()["pending_token"]
    r = client.post("/api/auth/setup-totp", json={"pending_token": pending})
    secret = r.json()["secret"]
    r = client.post("/api/auth/verify-totp", json={"pending_token": pending, "code": pyotp.TOTP(secret).now()})
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _seed_calendar_db(path: Path) -> None:
    """Seed a minimal dc_calendar.db (the dc_recorder schema) with two closed
    calendar outcomes so the debit-native rollup has data to compute on."""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE dc_outcomes (
            entry_date TEXT, close_date TEXT, entry_number INTEGER, strategy_id TEXT,
            terminal_state TEXT, realized_pnl REAL, spx_at_close REAL,
            close_commission REAL, transform_credit REAL, net_debit REAL,
            PRIMARY KEY (entry_date, entry_number)
        );
        """
    )
    conn.executemany(
        "INSERT INTO dc_outcomes (entry_date, close_date, entry_number, strategy_id, "
        "terminal_state, realized_pnl, spx_at_close, close_commission, transform_credit, net_debit) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("2026-06-10", "2026-06-13", 1, "dctm_x_001", "settled", 320.0, 5000.0, 2.0, 0.0, 200.0),
            ("2026-06-11", "2026-06-14", 1, "dctm_x_002", "stopped", -150.0, 4990.0, 2.0, 0.0, 250.0),
        ],
    )
    conn.commit()
    conn.close()


@pytest.fixture
def client(tmp_path, monkeypatch):
    """A TestClient with a real session cookie (so the _api_guard is ACTIVE —
    require_session is only a no-op with zero accounts) and variant D pointed
    at a seeded calendar DB under tmp_path. The FastAPI app's lifespan starts
    the broadcaster; TestClient(...) as a context manager runs it, but we
    don't depend on it for these REST endpoints."""
    monkeypatch.setattr(settings, "dashboard_auth_db", tmp_path / "dashboard_auth.db", raising=False)
    monkeypatch.setattr(settings, "session_cookie_secure", False, raising=False)

    # These tests verify the calendar payload SHAPE off pre-2026-07-07 seed data,
    # so pin the D/E baseline to full-history (the production default is 2026-07-07,
    # which would otherwise cull the seed). Baseline-filtering itself is covered by
    # tests/test_dc_db_reader.py.
    monkeypatch.setattr(settings, "variant_d_baseline_date", "", raising=False)
    monkeypatch.setattr(settings, "variant_e_baseline_date", "", raising=False)

    # Point variant D's data dir at a seeded calendar DB (the calendar group's
    # comparison reads data/variant_<id>/dc_calendar.db). E stays missing →
    # available:false, which the payload must tolerate.
    vd = tmp_path / "variant_d"
    vd.mkdir()
    _seed_calendar_db(vd / "dc_calendar.db")
    monkeypatch.setattr(settings, "variant_d_state_file", vd / "hydra_state.json", raising=False)

    ve = tmp_path / "variant_e"  # intentionally NOT created → E unavailable
    monkeypatch.setattr(settings, "variant_e_state_file", ve / "hydra_state.json", raising=False)

    from dashboard.backend.main import app
    with TestClient(app) as c:
        _enroll_and_login(c)
        yield c


# ---------------------------------------------------------------------------
# _api_guard
# ---------------------------------------------------------------------------


class TestApiGuard:
    def test_requires_session(self, client):
        # No session cookie → 401 (the guard is active because an account exists).
        client.cookies.clear()
        assert client.get("/api/strategies/meta").status_code == 401

    def test_accepts_valid_session(self, client):
        assert client.get("/api/strategies/meta").status_code == 200


# ---------------------------------------------------------------------------
# /meta
# ---------------------------------------------------------------------------


def _declared_live_seat() -> str:
    """The taxonomy's declared PAPER live seat.

    DERIVED, not hardcoded. These assertions were literal — "c" until
    2026-09-18, then "bl" until 2026-12-11 — and each time the seat moved the
    literal silently described the previous world until someone noticed. The
    surrounding comments already said the point was to assert "the
    taxonomy-declared fallback"; now the test actually does.
    """
    from shared.strategy_taxonomy import PAPER, STRATEGIES
    live = [m.id for m in STRATEGIES.values()
            if m.account_kind == PAPER and m.status == "live"]
    assert len(live) == 1, f"expected exactly one declared paper live seat, got {live}"
    return live[0]


class TestMeta:
    def test_two_groups_and_strategies_incl_e(self, client):
        r = client.get("/api/strategies/meta")
        assert r.status_code == 200
        body = r.json()
        # UPDATED 2026-09-18: was "c". No variant configs exist under the test
        # environment, so this asserts the FALLBACK — and the old frozen "c" had been
        # describing the pre-2026-07-24 world for two months. B has held the live seat
        # since that swap; the taxonomy-declared fallback now says so.
        assert body["primary_id"] == _declared_live_seat()

        group_ids = {g["id"] for g in body["groups"]}
        # long_gamma_0dte added 2026-09-23 with variant H (0DTE long strangle). It is
        # the only group that BUYS premium: ic_0dte and undefined_risk_0dte are credit,
        # calendar_multiday is net debit but theta-POSITIVE. Its pnl_shape="debit" is
        # what keeps H out of the IC comparison readers, the same mechanism that has
        # always excluded D/E. (This test's name still says "two groups" — historical,
        # it has asserted three since undefined_risk_0dte landed.)
        assert group_ids == {
            "ic_0dte", "calendar_multiday", "undefined_risk_0dte", "long_gamma_0dte",
        }

        # ic_0dte = credit, calendar_multiday = debit; members derived from taxonomy.
        by_id = {g["id"]: g for g in body["groups"]}
        assert by_id["ic_0dte"]["pnl_shape"] == "credit"
        # 2026-09-18: `bm` (real money) joined ic_0dte. It is STRUCTURALLY identical to B
        # — same class, same shape, same capital basis — so it belongs on the same P&L
        # axis, and paper-B vs bm on identical signals is the execution-drag measurement.
        # What makes the money real is `account_kind`, not group membership; the group is
        # about structure, which is exactly the separation capital_basis established.
        assert by_id["ic_0dte"]["member_ids"] == ["a", "b", "bl", "bm", "c", "f"]
        assert by_id["calendar_multiday"]["pnl_shape"] == "debit"
        assert by_id["calendar_multiday"]["member_ids"] == ["d", "e"]
        # baseline is the first member, not hardcoded "a".
        assert by_id["calendar_multiday"]["baseline_id"] == "d"

        strat_ids = {s["id"] for s in body["strategies"]}
        assert {"a", "b", "c", "d", "e", "f", "g"} <= strat_ids
        e = next(s for s in body["strategies"] if s["id"] == "e")
        assert e["data_kind"] == "dc_calendar"
        assert e["family"] == "double_calendar"
        assert e["pnl_shape"] == "debit"
        assert e["is_primary"] is False
        # E hasn't run → available:false; capabilities expose calendar_cards, not history.
        assert e["available"] is False
        assert e["capabilities"]["calendar_cards"] is True

        g = next(s for s in body["strategies"] if s["id"] == "g")
        assert g["data_kind"] == "ic_state"  # reuses the existing reader — same entry shape as A/B/C/F
        assert g["family"] == "strangle"
        assert g["pnl_shape"] == "credit"
        # DERIVED 2026-12-11: G took the live paper seat, so is_primary became
        # True here. Asserted against the taxonomy rather than flipped to a new
        # literal — a hardcoded True would be just as stale after the next swap
        # as the hardcoded False was after this one.
        assert g["is_primary"] is (_declared_live_seat() == "g")
        # Solo, non-comparable group → no comparison capability.
        assert g["capabilities"]["comparison"] is False
        # CORRECTED 2026-09-17 (defect D11). These two used to assert False,
        # pinning a gate of structure_family == "iron_condor". That was the
        # wrong question: History and Analytics read the IC entry/stop SCHEMA,
        # and G's data_kind is "ic_state" — both pages render G correctly today,
        # which the 42-surface visual audit confirmed by screenshotting them.
        # The flag said "incapable" while the reality was "works", and nothing
        # enforced the flag because the frontend ignored capabilities entirely.
        # Now that the frontend honours them, leaving these False would DELETE
        # two working pages from G. The gate is data_kind.
        assert g["capabilities"]["history"] is True
        assert g["capabilities"]["analytics"] is True
        assert g["capabilities"]["calendar_cards"] is False
        assert g["capabilities"]["main_dashboard"] is True
        # CORRECTED 2026-09-17 (D11): history and analytics were SPLIT because
        # the pages read different tables. History reads daily_summaries — which
        # E writes (52 rows) — so a P&L calendar is meaningful for it and the
        # flag is True; only the IC-specific entry/stop COLUMNS drop out.
        # Analytics reads trade_entries/trade_stops deeply and stays False.
        assert e["capabilities"]["history"] is True
        assert e["capabilities"]["analytics"] is False

        c = next(s for s in body["strategies"] if s["id"] == "c")
        assert c["data_kind"] == "ic_state"
        # UPDATED 2026-09-18, same root cause as primary_id above: with no variant
        # configs in the test environment this is the FALLBACK, and the old frozen "c"
        # had been asserting a pre-2026-07-24 world. C is a dry-run shadow now — marking
        # it primary is precisely the wrong answer LIVE_MONEY_ARCHITECTURE.md §3.2
        # describes.
        assert c["is_primary"] is False
        assert c["capabilities"]["history"] is True

        # EXACTLY ONE strategy may be primary, and it must be the declared seat.
        # This used to assert `bl is_primary is True` literally; the swap to G on
        # 2026-12-11 made that false. Asserting the INVARIANT instead catches
        # both the old defect (a stale variant marked primary) and the one a
        # literal cannot: two primaries at once.
        seat = _declared_live_seat()
        primaries = [x["id"] for x in body["strategies"] if x["is_primary"]]
        assert primaries == [seat], (
            f"expected exactly one primary, the declared seat {seat!r}; got {primaries}")
        bl = next(x for x in body["strategies"] if x["id"] == "bl")
        assert bl["account_kind"] == "paper"

    def test_no_filesystem_paths_leaked(self, client):
        # The whole /meta payload must NOT contain any path-ish string.
        import json
        raw = json.dumps(client.get("/api/strategies/meta").json())
        assert "/opt/calypso" not in raw
        assert "/" not in raw  # no path separators anywhere
        assert ".json" not in raw and ".db" not in raw


# ---------------------------------------------------------------------------
# group comparison — shape distinction
# ---------------------------------------------------------------------------

# The full set of IC-only keys that MUST NOT appear anywhere in a calendar payload.
_IC_FORBIDDEN_KEYS = {
    "total_credit", "total_credit_received", "total_credit_collected",
    "call_credit", "put_credit", "min_buffer_margin", "buffer",
    "call_stop_buffer", "put_stop_buffer", "call_spread_width", "put_spread_width",
    "capital_deployed", "call_spread_credit", "put_spread_credit",
}


def _collect_keys(obj, acc: set) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            acc.add(k)
            _collect_keys(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            _collect_keys(v, acc)


class TestGroupComparisonShape:
    def test_calendar_group_is_debit_and_has_no_ic_keys(self, client):
        r = client.get("/api/strategies/groups/calendar_multiday/comparison")
        assert r.status_code == 200
        body = r.json()
        assert body["pnl_shape"] == "debit"
        assert body["family"] == "double_calendar"
        assert body["baseline_id"] == "D"
        # It carries a calendar payload, NOT an IC variants/leaderboard-credit one.
        assert "calendars" in body
        assert "variants" not in body  # IC-only key

        # D (seeded) is available with debit-native lifetime totals.
        d = body["calendars"]["members"]["D"]
        assert d["available"] is True
        assert d["lifetime"]["cumulative_pnl"] == pytest.approx(170.0)  # 320 - 150
        assert d["lifetime"]["capital_at_risk"] == pytest.approx(450.0)  # 200 + 250
        # E unavailable, tolerated (no crash, available:false).
        assert body["calendars"]["members"]["E"]["available"] is False

        # The HARD assertion: NO IC-only key anywhere in the calendar payload.
        keys: set = set()
        _collect_keys(body, keys)
        leaked = keys & _IC_FORBIDDEN_KEYS
        assert not leaked, f"calendar payload leaked IC keys: {leaked}"

    def test_ic_group_is_credit_shaped(self, client):
        r = client.get("/api/strategies/groups/ic_0dte/comparison")
        assert r.status_code == 200
        body = r.json()
        assert body["pnl_shape"] == "credit"
        assert body["family"] == "iron_condor"
        # IC payload shape: a leaderboard + per-variant variants block.
        assert "leaderboard" in body
        assert "variants" in body
        assert body["leaderboard"]["baseline_id"] == "A"

    def test_unknown_group_404(self, client):
        assert client.get("/api/strategies/groups/nope/comparison").status_code == 404


# ---------------------------------------------------------------------------
# /{id}/snapshot
# ---------------------------------------------------------------------------


class TestSnapshot:
    def test_missing_variant_is_available_false_not_500(self, client):
        # E has no state file / artifacts → available:false in the body, 200 OK.
        r = client.get("/api/strategies/e/snapshot")
        assert r.status_code == 200
        body = r.json()
        assert body["data_kind"] == "dc_calendar"
        assert body["body"]["available"] is False
        # Header chrome present even when unavailable (re-bind needs it).
        assert "display_name" in body and "underlying_symbol" in body

    def test_missing_ic_variant_is_available_false(self, client, tmp_path, monkeypatch):
        # Point an IC variant at a missing state file → available:false, not 500.
        monkeypatch.setattr(settings, "variant_a_state_file",
                            tmp_path / "nope" / "hydra_state.json", raising=False)
        r = client.get("/api/strategies/a/snapshot")
        assert r.status_code == 200
        assert r.json()["data_kind"] == "ic_state"
        assert r.json()["body"]["available"] is False

    def test_unknown_letter_degrades_gracefully(self, client):
        # An unregistered letter → safe sentinel (ic_state default), no crash.
        r = client.get("/api/strategies/z/snapshot")
        assert r.status_code == 200
        assert r.json()["body"]["available"] is False


# ---------------------------------------------------------------------------
# group aggregate
# ---------------------------------------------------------------------------


class TestGroupAggregate:
    def test_calendar_aggregate_debit_no_ic_keys(self, client):
        r = client.get("/api/strategies/groups/calendar_multiday/aggregate")
        assert r.status_code == 200
        body = r.json()
        assert body["pnl_shape"] == "debit"
        assert "calendars" in body
        d = body["calendars"]["members"]["D"]
        assert d["available"] is True
        # close_date attribution → curve dates are the CLOSE dates, in order.
        assert [p["date"] for p in d["cumulative_curve"]] == ["2026-06-13", "2026-06-14"]
        assert d["cumulative_curve"][-1]["cumulative"] == pytest.approx(170.0)
        keys: set = set()
        _collect_keys(body, keys)
        assert not (keys & _IC_FORBIDDEN_KEYS)

    def test_ic_aggregate_credit(self, client):
        r = client.get("/api/strategies/groups/ic_0dte/aggregate")
        assert r.status_code == 200
        body = r.json()
        assert body["pnl_shape"] == "credit"
        assert "variants" in body and "head_to_head" in body


def test_entry_realized_pnl_early_close_nets_the_close_cost():
    """2026-06-25: an EOD-flatten/TP early-close records its close cost in
    actual_*_stop_debit but reuses *_side_expired — realized must be
    credit - debit, NOT the full credit (which over-counted C E#2 as $210 vs $175)."""
    from dashboard.backend.routers.variants import _entry_realized_pnl
    flat = {"call_spread_credit": 0, "put_spread_credit": 210, "actual_put_stop_debit": 35,
            "actual_call_stop_debit": 0, "put_side_expired": True, "put_side_stopped": False,
            "call_side_expired": False, "call_side_stopped": False, "early_closed": True}
    assert _entry_realized_pnl(flat) == 175  # 210 - 35, not 210
    worthless = {"call_spread_credit": 0, "put_spread_credit": 210, "actual_put_stop_debit": 0,
                 "actual_call_stop_debit": 0, "put_side_expired": True, "put_side_stopped": False,
                 "call_side_expired": False, "call_side_stopped": False, "early_closed": False}
    assert _entry_realized_pnl(worthless) == 210  # true worthless expiry keeps full credit


# ---------------------------------------------------------------------------
# _primary_id() — dashboard default view follows the LIVE Brandon seat (B or C)
# so a C<->B live-paper swap needs no dashboard code change (swap coherence).
# ---------------------------------------------------------------------------


def _write_cfg(path: Path, dry_run: bool) -> None:
    import json
    path.write_text(json.dumps({"dry_run": dry_run}))


def test_primary_id_follows_live_seat(tmp_path, monkeypatch):
    from dashboard.backend.routers import strategies as S

    b = tmp_path / "config_variant_b.json"
    c = tmp_path / "config_variant_c.json"
    monkeypatch.setattr(settings, "variant_b_config_file", b, raising=False)
    monkeypatch.setattr(settings, "variant_c_config_file", c, raising=False)

    # C live (today's reality) -> primary c
    _write_cfg(b, True); _write_cfg(c, False)
    assert S._primary_id() == "c"

    # After the swap: B live -> primary follows to b. SYNTHETIC fixture: it proves
    # the resolver FOLLOWS dry_run, so the expected id is whichever this fixture
    # made live — not whichever variant happens to be live in production.
    _write_cfg(b, False); _write_cfg(c, True)
    assert S._primary_id() == "b"


def test_primary_id_falls_back_when_ambiguous(tmp_path, monkeypatch):
    from dashboard.backend.routers import strategies as S

    b = tmp_path / "config_variant_b.json"
    c = tmp_path / "config_variant_c.json"
    monkeypatch.setattr(settings, "variant_b_config_file", b, raising=False)
    monkeypatch.setattr(settings, "variant_c_config_file", c, raising=False)

    # UPDATED 2026-09-18: the fallback is the TAXONOMY-DECLARED live seat, not a frozen
    # "c". See test_dashboard_live_seat_canonical_2026_07_22.py for the full reasoning —
    # in short, "c" has named a dry-run variant since the 2026-07-24 swap, so the old
    # fallback answered "which bot is trading" with one that places no orders.
    # "must not pick arbitrarily" still holds; the non-arbitrary answer is now correct
    # rather than merely stable.

    # both dry -> declared seat
    _write_cfg(b, True); _write_cfg(c, True)
    assert S._primary_id() == _declared_live_seat()

    # both live (should never happen, but must not pick arbitrarily) -> declared seat
    _write_cfg(b, False); _write_cfg(c, False)
    assert S._primary_id() == _declared_live_seat()

    # unreadable configs -> declared seat (never raises)
    monkeypatch.setattr(settings, "variant_b_config_file", tmp_path / "nope_b.json", raising=False)
    monkeypatch.setattr(settings, "variant_c_config_file", tmp_path / "nope_c.json", raising=False)
    assert S._primary_id() == _declared_live_seat()


# ---------------------------------------------------------------------------
# Audit fixes 2026-07-22: _is_live follows dry_run (swap-coherent); the calendar
# leaderboard won't crown a 0-outcome variant over one with real results.
# ---------------------------------------------------------------------------


def test_is_live_follows_dry_run(tmp_path, monkeypatch):
    from dashboard.backend.routers import strategies as S
    import json as _json

    c = tmp_path / "config_variant_c.json"
    b = tmp_path / "config_variant_b.json"
    c.write_text(_json.dumps({"dry_run": False}))   # C live today
    b.write_text(_json.dumps({"dry_run": True}))
    monkeypatch.setattr(settings, "variant_c_config_file", c, raising=False)
    monkeypatch.setattr(settings, "variant_b_config_file", b, raising=False)
    assert S._is_live("c") is True
    assert S._is_live("b") is False

    # After the swap: B live, C dry — is_live must follow, not stay pinned to C.
    c.write_text(_json.dumps({"dry_run": True}))
    b.write_text(_json.dumps({"dry_run": False}))
    assert S._is_live("b") is True
    assert S._is_live("c") is False


def test_calendar_winner_excludes_zero_outcome_variant():
    from dashboard.backend.routers.strategies import _decide_calendar_winner
    # E has 0 clean outcomes at $0; D has 5 outcomes at a real loss -> D wins, not E.
    assert _decide_calendar_winner({"D": -1180.0, "E": 0.0}, {"D": 5, "E": 0}) == "D"
    # nobody has outcomes -> n/a (not a hollow $0 winner)
    assert _decide_calendar_winner({"D": 0.0, "E": 0.0}, {"D": 0, "E": 0}) == "n/a"
    # genuine tie among variants that both have outcomes
    assert _decide_calendar_winner({"D": 5.0, "E": 5.0}, {"D": 2, "E": 3}) == "tie"
