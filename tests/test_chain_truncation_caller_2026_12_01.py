"""The 2026-10-01 chain-truncation fix never took effect in production.

That fix raised the Polygon pagination cap from 4 pages to 20 because
`limit=250` x `max_pages=4` capped the chain at exactly 1000 contracts, which
left a hole in the delta ladder and cost B two whole trading days
(2026-09-18, 2026-09-30).

It raised the cap in ONE of the two places that decide it: the provider's
default. The only production caller -- `BrandonHydraStrategy
._brandon_get_gex_profile` -> `gex_provider.fetch_polygon_chain_with_greeks`
-- went on passing `max_pages=4`, so the effective cap never moved and the
chain kept truncating: bl hit it on 2026-10-16, 2026-11-18 and 2026-11-30.

It survived two months because the regression test guarding it read the
PROVIDER module's source text:

    def test_the_caller_default_is_no_longer_four(self):
        src = inspect.getsource(gp)            # <- the provider
        assert "max_pages: int = 4," not in src

The test is named for the caller and checks the provider. Both assertions were
true and the production cap was 4 the whole time. A test that greps source text
cannot see a call site in another module, so this file asserts on VALUES and on
the REAL call instead:

  * the provider defaults, read via `inspect.signature` -- the value, not text
  * the live call site, read via `ast` -- so a comment mentioning the old
    number cannot be mistaken for a live override
  * the actual runtime wiring, by driving `_brandon_get_gex_profile` and
    recording what it really passes

Every group carries a mutation control that reproduces the original defect, so
none of them can go vacuously green.
"""
from __future__ import annotations

import ast
import contextlib
import inspect
import os
import sys
import textwrap
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bots.hydra.brandon import gex_provider as gp  # noqa: E402

CALL_NAME = "fetch_polygon_chain_with_greeks"
MIN_PAGES = 20

# The source the production cap is actually decided in. Named here rather than
# inline so a reader can see at a glance that it is the CALLER's module, which
# is the whole point of this file.
import bots.hydra.brandon.strategy as brandon_strategy  # noqa: E402

# The defect, exactly as it stood in production until 2026-12-01.
DEFECT_SRC = """
contracts, candidates_found = gex_provider.fetch_polygon_chain_with_greeks(
    underlying=self.brandon_polygon_underlying,
    expiry=expiry_date,
    api_key=api_key,
    max_pages=4,
    oi_threshold=50,
)
"""


def max_pages_at_call_sites(src: str) -> list:
    """What does each call to CALL_NAME pass for `max_pages`?

    Returns one entry per call site: the literal value, ``None`` if the
    argument is not passed at all (the provider default then governs), or the
    string ``"non-literal"`` if it is an expression we cannot evaluate
    statically.

    AST rather than grep, deliberately. A string search cannot tell a live
    keyword argument from the word ``max_pages=4`` inside a comment warning
    people not to re-add it -- and this module now contains exactly such a
    comment, so a grep-based guard would fail on the FIXED code.
    """
    tree = ast.parse(textwrap.dedent(src))
    out: list = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
        if name != CALL_NAME:
            continue
        kwargs = {k.arg: k.value for k in node.keywords if k.arg}
        if "max_pages" not in kwargs:
            out.append(None)
            continue
        val = kwargs["max_pages"]
        out.append(val.value if isinstance(val, ast.Constant) else "non-literal")
    return out


def _provider_default(fn) -> int:
    return inspect.signature(fn).parameters["max_pages"].default


class TestTheProviderDefaultsAreHighEnough:
    """Read the DEFAULT AS A VALUE. The old test matched the text
    ``"max_pages: int = 20,"``, which a reformat or a trailing comment would
    break while the behaviour was fine, and which says nothing at all about
    what callers do."""

    def test_the_two_pass_wrapper_default(self):
        got = _provider_default(gp.fetch_polygon_chain_with_greeks)
        assert isinstance(got, int) and got >= MIN_PAGES, (
            f"fetch_polygon_chain_with_greeks defaults max_pages={got!r}; "
            f"{MIN_PAGES} x limit=250 = 5000 contracts is the headroom the "
            "2026-10-01 incident settled on (observed untruncated chains ran "
            "484-652)")

    def test_the_inner_paginating_fetcher_default(self):
        got = _provider_default(gp.fetch_polygon_chain)
        assert isinstance(got, int) and got >= MIN_PAGES, (
            f"fetch_polygon_chain defaults max_pages={got!r} -- the wrapper's "
            "default is irrelevant if the function doing the paging caps lower")

    def test_four_pages_would_not_satisfy_this(self):
        """Mutation control: the bar must actually reject the old value."""
        assert not (4 >= MIN_PAGES), (
            "MIN_PAGES has been lowered to <= 4, which would let the original "
            "1000-contract truncation back in")


class TestTheLiveCallSiteDoesNotOverrideIt:
    def test_the_production_caller_passes_no_cap_of_its_own(self):
        found = max_pages_at_call_sites(inspect.getsource(brandon_strategy))
        assert found, (
            f"no call to {CALL_NAME} found in brandon/strategy.py -- if the "
            "call moved, re-point this test rather than deleting it; an "
            "unenforced cap is how this defect lasted two months")
        for value in found:
            assert value is None or (isinstance(value, int) and value >= MIN_PAGES), (
                f"the live call site passes max_pages={value!r}, overriding the "
                f"provider default of {_provider_default(gp.fetch_polygon_chain_with_greeks)}. "
                "This is the 2026-12-01 defect: the 2026-10-01 fix raised the "
                "default while this call site kept capping at 4, so the chain "
                "truncated at 1000 contracts on 2026-10-16, 11-18 and 11-30.")

    def test_effective_cap_is_what_the_chain_actually_gets(self):
        """The number that matters is caller-or-default, not either alone."""
        found = max_pages_at_call_sites(inspect.getsource(brandon_strategy))
        default = _provider_default(gp.fetch_polygon_chain_with_greeks)
        effective = [default if v is None else v for v in found]
        assert all(isinstance(e, int) and e >= MIN_PAGES for e in effective), (
            f"effective pagination cap(s) {effective} -- at limit=250 that is "
            f"{[e * 250 for e in effective if isinstance(e, int)]} contracts")


class TestTheMutationControls:
    """Each proves a check above FAILS on the real defect. Without these the
    AST walk could silently match nothing and every assertion would pass."""

    def test_the_original_defect_is_detected(self):
        assert max_pages_at_call_sites(DEFECT_SRC) == [4], (
            "the AST walk no longer sees the production defect it exists to "
            "catch -- it would now pass the exact code that truncated the chain")

    def test_the_defect_fails_the_live_assertion(self):
        found = max_pages_at_call_sites(DEFECT_SRC)
        assert found == [4]
        with pytest.raises(AssertionError):
            for value in found:
                assert value is None or (isinstance(value, int) and value >= MIN_PAGES)

    def test_a_comment_naming_the_old_value_is_not_an_override(self):
        """The fixed code deliberately documents `max_pages=4` so nobody
        re-adds it. A grep-based guard would call that a regression."""
        fixed = """
        gex_provider.fetch_polygon_chain_with_greeks(
            underlying=u,
            # Do not re-add max_pages=4 -- it capped the chain at 1000.
            oi_threshold=50,
        )
        """
        assert max_pages_at_call_sites(fixed) == [None]
        assert "max_pages=4" in fixed, "the control is void without the text present"

    def test_the_old_grep_assertion_passes_on_the_broken_system(self):
        """The precise blindness, demonstrated: the provider text the old test
        checked is clean while the caller is broken."""
        provider_src = inspect.getsource(gp)
        assert "max_pages: int = 4," not in provider_src
        assert "max_pages: int = 20," in provider_src
        # Both of the old test's assertions hold -- and the cap was still 4:
        assert max_pages_at_call_sites(DEFECT_SRC) == [4]

    def test_a_missing_call_is_not_silently_green(self):
        assert max_pages_at_call_sites("x = 1") == [], (
            "a source with no such call must return empty so the live test's "
            "`assert found` can fail loudly rather than vacuously pass")


class TestTheWiringAtRuntime:
    """Drive the real method and record what it really passes. The AST tests
    pin the text of the call; this pins the call that actually happens."""

    def _fake_self(self):
        import types
        return types.SimpleNamespace(
            brandon_gex_enabled=True,
            _brandon_gex_failure_at=None,
            brandon_polygon_underlying="SPX",
            brandon_polygon_api_key_env="CALYPSO_TEST_POLYGON_KEY",
            current_price=7000.0,
            _brandon_gex_profile=None,
            _brandon_gex_profile_fetched_at=None,
            brandon_gex_max_contracts_to_hydrate=250,
        )

    def test_the_real_call_lets_the_provider_default_govern(self, monkeypatch):
        from bots.hydra.brandon import gex_shared_cache
        from bots.hydra.brandon import strategy as bs

        seen = {}

        class _Stop(Exception):
            pass

        def spy(**kwargs):
            seen.update(kwargs)
            raise _Stop("captured")

        monkeypatch.setenv("CALYPSO_TEST_POLYGON_KEY", "k")
        monkeypatch.setattr(gex_shared_cache, "load_shared_profile",
                            lambda **kw: None)
        monkeypatch.setattr(gex_shared_cache, "fetch_lock",
                            lambda *a, **k: contextlib.nullcontext())
        monkeypatch.setattr(bs.gex_provider, CALL_NAME, spy)

        bs.BrandonHydraStrategy._brandon_get_gex_profile(
            self._fake_self(), date(2026, 12, 1), force_refresh=True
        )

        assert seen, (
            "the provider was never called -- the runtime test proved nothing. "
            "A cache layer or an early return changed shape; fix the harness "
            "rather than deleting the test")
        passed = seen.get("max_pages", "ABSENT")
        assert passed == "ABSENT" or passed >= MIN_PAGES, (
            f"at runtime the caller passed max_pages={passed!r}, overriding the "
            "provider default -- the chain will truncate at "
            f"{passed * 250 if isinstance(passed, int) else '?'} contracts")

    def test_the_spy_would_catch_an_override(self, monkeypatch):
        """Mutation control for the harness itself: if the call site passed 4,
        this is the assertion that fires."""
        passed = 4
        with pytest.raises(AssertionError):
            assert passed == "ABSENT" or passed >= MIN_PAGES
