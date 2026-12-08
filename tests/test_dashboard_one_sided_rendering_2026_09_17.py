"""A one-sided entry must never render the side it did not trade.

Phase 8 / defect D7. F (Ghauri) places a true one-sided vertical and stores the
absent side at ZERO — verified against its real record:

    date        entry_type   SC     LC     SP      LP      call_credit  put_credit
    2026-09-15  put_only     0.0    0.0    7550.0  7540.0     0.0         127.5

Any renderer that draws both sides unguarded therefore prints a call spread at
strike 0 for $0 — a leg that does not exist.

FINDING, recorded because the plan was wrong about it. `DASHBOARD_REBUILD_PLAN`
§8 stated "F still renders a phantom call leg wherever entries are drawn". It
does not. Rendering F's real entry shows a PUT ONLY badge, "C SKIPPED", and
"C:skipped" beside "P:7550/7540". The guards landed in fb99151 and de4b895 on
2026-06-15/16, three months before the plan claimed the bug was live.

So this file is a REGRESSION GUARD over behaviour that already works, not a fix
— plus one genuine hardening in SessionReplay, which guarded on the recorded
`entry_type` string alone. That string can be blank on a legacy row, and the
absent side is stored at 0.0, so `entry_type` by itself would have rendered a
phantom "C:0". It now also requires the strike to be positive.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import shared.strategy_taxonomy as tax  # noqa: E402

SRC = ROOT / "dashboard" / "frontend" / "src"

#: Every component that renders a short-call strike. If a new one appears it
#: must be added here WITH a guard — that is the point of the inventory test.
RENDERERS = {
    "components/entries/EntryCard.tsx",
    "components/dashboard/IronCondorDashboard.tsx",
    "components/dashboard/icEntryView.tsx",
    "components/history/DayDetailEntries.tsx",
    "components/history/SessionReplay.tsx",
    "components/market/SPXChart.tsx",
    "components/market/PositionHeatmap.tsx",
    "pages/Comparison.tsx",
}

#: Any of these constitutes a guard against drawing an absent side.
GUARD_PATTERNS = (
    "short_call_strike > 0",
    "short_put_strike > 0",
    "call_side_skipped",
    "put_side_skipped",
    "put_only",
    "call_only",
)


def _renderers_on_disk() -> set[str]:
    out = set()
    for p in SRC.rglob("*.tsx"):
        # __tests__ files mention the field in order to TEST a renderer; they
        # are not renderers. Without this, adding a test for this very defect
        # class made the inventory demand the test file be listed as a
        # component and guarded (seen 2026-12-08).
        if "__tests__" in p.parts:
            continue
        if "short_call_strike" in p.read_text():
            out.add(str(p.relative_to(SRC)))
    return out


#: Renderers that draw a LONG (wing) strike. A different absence from the
#: one-sided case above, and the distinction is the whole point: F's put_only
#: entry has short_call_strike == 0 (a side that was not placed), while variant
#: G — a naked strangle — has long_*_strike == 0 permanently, because the wing
#: does not exist at all. Every renderer below had the ONE-SIDED guard and
#: three of them still rendered G as "7280/0", so the existing inventory could
#: not have caught it: it was asking about the other zero.
WING_RENDERERS = {
    "components/entries/EntryCard.tsx",
    "components/dashboard/icEntryView.tsx",
    "components/history/DayDetailEntries.tsx",
    "pages/Comparison.tsx",
}

#: Any of these constitutes a guard against drawing a non-existent wing.
WING_GUARD_PATTERNS = (
    "long_call_strike > 0",
    "long_put_strike > 0",
    "longStrike > 0",
)


#: A short strike and a long strike joined by "/" ON ONE LINE — i.e. a spread
#: being FORMATTED for display. Deliberately line-scoped: a file-wide check
#: picked up IronCondorDashboard.tsx, which only NORMALIZES the field
#: (`long_call_strike: n(e.long_call_strike)`) and renders nothing, so it would
#: have been required to carry a guard it has no use for.
_SPREAD_FORMAT_RE = re.compile(
    r"(short_(?:call|put)_strike|shortStrike)[^\n]*?/[^\n]*?"
    r"(long_(?:call|put)_strike|longStrike)"
)


def _wing_renderers_on_disk() -> set[str]:
    out = set()
    for p in SRC.rglob("*.tsx"):
        if "__tests__" in p.parts:
            continue
        for line in p.read_text().splitlines():
            if _SPREAD_FORMAT_RE.search(line):
                out.add(str(p.relative_to(SRC)))
                break
    return out


def test_f_is_the_one_sided_strategy():
    assert tax.meta("f").sides == "one_sided"
    for vid in ("a", "b", "c", "g"):
        assert tax.meta(vid).sides == "two_sided"


def test_renderer_inventory_is_complete():
    """A NEW component that draws a call strike must be added to RENDERERS and
    guarded. Without this the suite silently stops covering the new one."""
    on_disk = _renderers_on_disk()
    missing = on_disk - RENDERERS
    assert not missing, (
        f"new call-strike renderer(s) not covered by this test: {sorted(missing)} "
        f"— add them to RENDERERS and confirm they guard the absent side."
    )
    gone = RENDERERS - on_disk
    assert not gone, f"RENDERERS lists files that no longer draw a call strike: {sorted(gone)}"


@pytest.mark.parametrize("rel", sorted(RENDERERS))
def test_every_renderer_guards_the_absent_side(rel):
    src = (SRC / rel).read_text()
    assert any(g in src for g in GUARD_PATTERNS), (
        f"{rel} draws a short-call strike with no one-sided guard — F's "
        f"put_only entry stores short_call_strike 0.0, so it would render a "
        f"phantom call spread at strike 0 for $0."
    )


def test_entry_card_shows_a_one_sided_badge():
    src = (SRC / "components" / "entries" / "EntryCard.tsx").read_text()
    assert "PUT ONLY" in src and "CALL ONLY" in src, (
        "the one-sided badge is gone — a reader cannot tell a deliberate "
        "one-sided entry from a half-failed iron condor."
    )


def test_entry_card_gates_the_strike_line_on_a_positive_strike():
    """Guarding on skip-flags alone is not enough: the absent side is stored at
    0.0, and a 0 strike must never be printed."""
    src = (SRC / "components" / "entries" / "EntryCard.tsx").read_text()
    assert "!(entry.short_call_strike > 0)" in src
    assert "!(entry.short_put_strike > 0)" in src


def test_session_replay_guards_on_the_strike_not_only_entry_type():
    """The one genuine hardening here. entry_type is a recorded string and can
    be blank on a legacy row; the strike cannot lie."""
    src = (SRC / "components" / "history" / "SessionReplay.tsx").read_text()
    assert "!(e.short_call_strike > 0)" in src, (
        "SessionReplay guards only on entry_type — a row with a blank "
        "entry_type and a 0 strike renders a phantom 'C:0'."
    )
    assert "!(e.short_put_strike > 0)" in src


def test_position_heatmap_requires_a_positive_strike_to_draw_a_bar():
    src = (SRC / "components" / "market" / "PositionHeatmap.tsx").read_text()
    for side in ("call", "put"):
        assert re.search(rf"has{side.capitalize()}\s*=\s*e\.short_{side}_strike > 0", src), (
            f"the {side} bar is drawn without checking the strike is positive — "
            f"a one-sided entry would paint a bar at 0."
        )


# ─────────────────────────────────────────────────────────────────────────────
# Rules of hooks — the latent crash in the same component
# ─────────────────────────────────────────────────────────────────────────────

def test_entry_card_hooks_run_before_the_early_returns():
    """EntryCard called useAnimatedNumber TWICE after two early returns.

    It never actually crashed, and a three-arm repro showed why: React's
    didRenderTooFewHooks check is `currentHook !== null && ...`, so a branch
    calling ZERO hooks slips through. It was benign only because nothing else
    hooked above those returns — adding any hook there would have turned a
    routine transition (an entry becoming execution_failed mid-session, as one
    did on 2026-08-03) into "Rendered fewer hooks than expected".

    computeEntryPnl is pure, so hoisting costs nothing.
    """
    src = (SRC / "components" / "entries" / "EntryCard.tsx").read_text()
    body = src[src.index("export function EntryCard("):]
    first_hook = body.index("useAnimatedNumber(")
    first_return = body.index("return (")
    assert first_hook < first_return, (
        "useAnimatedNumber is called after an early return again — React Hooks "
        "must run in the same order on every render."
    )


# ─────────────────────── the WINGLESS case (variant G) ──────────────────────

def test_wing_renderer_inventory_is_complete():
    """A NEW component that formats short/long as a spread must be listed here.

    Added 2026-12-08, when variant G (a naked strangle, no wing) took the live
    paper seat. Three of the four renderers below formatted `short/long`
    unguarded and displayed G's real rows as "7280/0" — a strike of zero, which
    reads as a spread down to nothing. One of the three was the live seat's own
    HOMEPAGE (data_kind "ic_state" routes the primary through icEntryView).
    """
    on_disk = _wing_renderers_on_disk()
    missing = on_disk - WING_RENDERERS
    assert not missing, (
        f"new spread-formatting renderer(s) not covered: {sorted(missing)} — add "
        f"them to WING_RENDERERS and confirm they guard a long strike of 0."
    )
    gone = WING_RENDERERS - on_disk
    assert not gone, (
        f"WING_RENDERERS lists files that no longer format a spread: {sorted(gone)}"
    )


@pytest.mark.parametrize("rel", sorted(WING_RENDERERS))
def test_every_wing_renderer_guards_the_absent_wing(rel):
    src = (SRC / rel).read_text()
    assert any(g in src for g in WING_GUARD_PATTERNS), (
        f"{rel} formats short/long with no `long_* > 0` guard — variant G is a "
        f"naked strangle whose long_*_strike is permanently 0.0, so it would "
        f"render '7280/0': a spread down to a strike of zero."
    )


@pytest.mark.parametrize("rel", sorted(WING_RENDERERS))
def test_every_wing_renderer_says_naked_in_the_same_words(rel):
    """One wording across all of them.

    Two of these can appear on the same screen (the dashboard side-line and the
    entry cards). "naked" in one and an em dash in the other would be worse
    than either alone, and nothing but a test couples the wording.

    NOTE: this is a FILE-level inventory check, deliberately coarse. It cannot
    tell that one of a renderer's two SIDES lost the wording while the other
    kept it — verified by mutation on 2026-12-08, where replacing 1 of
    DayDetailEntries' 2 occurrences left this green. Per-side coverage is
    vitest's job and is real: dashboard/frontend/src/__tests__/
    nakedStrikeRendering.test.tsx RENDERS the components and caught exactly
    that revert. Do not strengthen this one into a renderer test; keep the
    inventory here and the behaviour there.
    """
    src = (SRC / rel).read_text()
    assert "(naked)" in src, (
        f"{rel} does not use the shared '(naked)' wording for a wingless short"
    )


def test_the_two_inventories_ask_about_DIFFERENT_zeros():
    """Guards the guards.

    If someone collapses these two lists, the suite would appear to cover both
    absences while actually checking one. They overlap but are not equal:
    SPXChart/PositionHeatmap/SessionReplay/IronCondorDashboard draw strikes
    without formatting a short/long pair, so they need the one-sided guard and
    not the wing guard.
    """
    assert WING_RENDERERS != RENDERERS
    assert WING_RENDERERS < RENDERERS, (
        "every wing renderer should also be a strike renderer; if that stopped "
        "being true, one of the two scans is wrong"
    )
    assert set(WING_GUARD_PATTERNS).isdisjoint(GUARD_PATTERNS), (
        "the two guard-pattern sets share a pattern — a one-sided guard would "
        "then satisfy the wing test, which is the confusion that let G render "
        "'7280/0' in three renderers that all had the one-sided guard"
    )
