"""G-UNLOCK (2026-12-07): the two-key live-arming gate on StrangleStrategy.

Variant G is the fleet's only UNDEFINED-RISK strategy (naked shorts, no
protective wings, no loss cap). It used to be hard-locked: ``__init__`` raised
``ConfigError`` on any ``dry_run=false``. Promoting G to the live paper seat
replaces that lock with a gate that still cannot be opened by accident:

  1. ``dry_run=false`` is NOT sufficient on its own, and
  2. ``strategy.undefined_risk_live_ack`` must equal an exact prose sentinel, and
  3. ``contracts_per_entry`` must not exceed ``MAX_LIVE_CONTRACTS``.

Why two keys and not one: ``config_variant_*.json`` is tracked in git and a
fast-forward pull CAN overwrite it in place despite skip-worktree (verified
2026-08-19, CLAUDE.md § Config Files). A single-key arm is one bad merge away
from arming naked shorts.

Every group below carries a MUTATION CONTROL that reintroduces the real defect
and asserts this suite would catch it — per the standing rule that source-grep
and happy-path tests are blind (memory: feedback_source_grep_tests_are_blind).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bots.hydra.base_strategy import ConfigError
from bots.hydra.strangle_strategy import StrangleStrategy
from bots.hydra.strategy import HydraStrategy

SENTINEL = StrangleStrategy.LIVE_ACK_SENTINEL


def armed_config(contracts=1, ack=SENTINEL, **extra):
    strategy = {"contracts_per_entry": contracts}
    if ack is not None:
        strategy[StrangleStrategy.LIVE_ACK_KEY] = ack
    strategy.update(extra)
    return {"strategy": strategy}


@pytest.fixture
def stub_super(monkeypatch):
    """Replace the heavy base __init__; record whether it ran at all."""
    calls = []

    def fake_init(self, *a, **k):
        calls.append(k)
        self.dry_run = k.get("dry_run", False)
        self.config = a[1] if len(a) > 1 else k.get("config")

    monkeypatch.setattr(HydraStrategy, "__init__", fake_init)
    return calls


# ---------------------------------------------------------------------------
# 1. dry_run=false WITHOUT the acknowledgement is refused
# ---------------------------------------------------------------------------

class TestAckRequired:
    def test_live_without_ack_raises(self, stub_super):
        with pytest.raises(ConfigError) as e:
            StrangleStrategy(None, {"strategy": {}}, None, dry_run=False)
        assert StrangleStrategy.LIVE_ACK_KEY in str(e.value)

    def test_error_names_the_halt_criteria_doc(self, stub_super):
        """The operator must be told WHAT to adopt, not just which key to set."""
        with pytest.raises(ConfigError) as e:
            StrangleStrategy(None, {"strategy": {}}, None, dry_run=False)
        assert "G_HALT_CRITERIA.md" in str(e.value)

    def test_error_says_dry_run_false_is_insufficient(self, stub_super):
        with pytest.raises(ConfigError) as e:
            StrangleStrategy(None, {"strategy": {}}, None, dry_run=False)
        assert "not sufficient" in str(e.value).lower()

    @pytest.mark.parametrize("bad", [
        True, 1, "yes", "true", "G-3", "",
        SENTINEL + " ",          # trailing space
        " " + SENTINEL,          # leading space
        SENTINEL.upper(),        # case changed
        SENTINEL.replace(";", ","),
        SENTINEL[:-1],           # truncated
    ])
    def test_near_miss_acks_are_all_refused(self, stub_super, bad):
        """A truthy or almost-right value must NOT arm an uncapped structure."""
        with pytest.raises(ConfigError):
            StrangleStrategy(None, armed_config(ack=bad), None, dry_run=False)

    def test_exact_sentinel_passes_the_gate(self, stub_super):
        s = StrangleStrategy(None, armed_config(), None, dry_run=False)
        assert s.dry_run is False

    def test_ack_accepted_at_config_root_as_fallback(self, stub_super):
        cfg = {"strategy": {"contracts_per_entry": 1},
               StrangleStrategy.LIVE_ACK_KEY: SENTINEL}
        assert StrangleStrategy(None, cfg, None, dry_run=False) is not None

    def test_mutation_control_truthy_ack_would_be_caught(self, stub_super, monkeypatch):
        """Reintroduce the real defect: accept any truthy acknowledgement."""
        def lax(cls, config):
            strategy = config.get("strategy", {}) if isinstance(config, dict) else {}
            if not strategy.get(cls.LIVE_ACK_KEY):
                raise ConfigError("no ack")

        monkeypatch.setattr(StrangleStrategy, "_assert_live_arming_allowed",
                            classmethod(lax))
        # Under the mutant a bare "yes" arms live naked trading.
        s = StrangleStrategy(None, armed_config(ack="yes"), None, dry_run=False)
        assert s.dry_run is False, (
            "MUTATION CONTROL: a truthy-ack gate armed live — "
            "test_near_miss_acks_are_all_refused must fail against this mutant"
        )


# ---------------------------------------------------------------------------
# 2. Sizing cap — the only real control on an uncapped structure
# ---------------------------------------------------------------------------

class TestSizingCap:
    def test_cap_is_one_contract(self):
        assert StrangleStrategy.MAX_LIVE_CONTRACTS == 1

    @pytest.mark.parametrize("n", [2, 3, 7, 60])
    def test_oversized_live_arm_raises(self, stub_super, n):
        with pytest.raises(ConfigError) as e:
            StrangleStrategy(None, armed_config(contracts=n), None, dry_run=False)
        assert "contracts_per_entry" in str(e.value)

    def test_one_contract_is_allowed(self, stub_super):
        assert StrangleStrategy(None, armed_config(contracts=1), None,
                                dry_run=False) is not None

    def test_unset_contracts_defaults_to_one_and_passes(self, stub_super):
        cfg = {"strategy": {StrangleStrategy.LIVE_ACK_KEY: SENTINEL}}
        assert StrangleStrategy(None, cfg, None, dry_run=False) is not None

    @pytest.mark.parametrize("junk", ["lots", [], {}, "1.5x"])
    def test_unparseable_contracts_raise_rather_than_read_as_one(self, stub_super, junk):
        """Unreadable sizing must not silently sail through the cap as 1."""
        with pytest.raises(ConfigError) as e:
            StrangleStrategy(None, armed_config(contracts=junk), None, dry_run=False)
        assert "not an integer" in str(e.value)

    def test_mutation_control_no_cap_would_be_caught(self, stub_super, monkeypatch):
        """Reintroduce the real defect: ack checked, sizing unchecked."""
        def no_cap(cls, config):
            strategy = config.get("strategy", {}) if isinstance(config, dict) else {}
            if strategy.get(cls.LIVE_ACK_KEY) != cls.LIVE_ACK_SENTINEL:
                raise ConfigError("bad ack")

        monkeypatch.setattr(StrangleStrategy, "_assert_live_arming_allowed",
                            classmethod(no_cap))
        s = StrangleStrategy(None, armed_config(contracts=60), None, dry_run=False)
        assert s.dry_run is False, (
            "MUTATION CONTROL: an uncapped gate armed 60 naked contracts — "
            "test_oversized_live_arm_raises must fail against this mutant"
        )


# ---------------------------------------------------------------------------
# 3. The gate runs BEFORE any broker I/O
# ---------------------------------------------------------------------------

class TestGateRunsBeforeSuperInit:
    def test_refusal_never_reaches_base_init(self, stub_super):
        """Item 10: an illegal live construction must not run the base init,
        which performs broker I/O. Asserted structurally, not by reading source."""
        with pytest.raises(ConfigError):
            StrangleStrategy(None, {"strategy": {}}, None, dry_run=False)
        assert stub_super == [], (
            "base __init__ ran despite a refused live arm — the gate moved "
            "after super() and broker I/O now happens on an illegal config"
        )

    def test_legal_arm_does_reach_base_init(self, stub_super):
        StrangleStrategy(None, armed_config(), None, dry_run=False)
        assert len(stub_super) == 1

    def test_dry_run_reaches_base_init_without_any_ack(self, stub_super):
        """The gate must not make dry-run construction harder."""
        StrangleStrategy(None, {"strategy": {}}, None, dry_run=True)
        assert len(stub_super) == 1

    def test_mutation_control_gate_after_super_would_be_caught(self, monkeypatch):
        """Reintroduce the real defect: check AFTER super().__init__."""
        calls = []

        def fake_init(self, *a, **k):
            calls.append(k)
            self.dry_run = k.get("dry_run", False)
            self.config = a[1] if len(a) > 1 else None

        monkeypatch.setattr(HydraStrategy, "__init__", fake_init)

        class LateGate(StrangleStrategy):
            def __init__(self, *a, **k):
                HydraStrategy.__init__(self, *a, **k)
                if not self.dry_run:
                    self._assert_live_arming_allowed(self.config)

        with pytest.raises(ConfigError):
            LateGate(None, {"strategy": {}}, None, dry_run=False)
        assert calls, (
            "MUTATION CONTROL: a late gate let base init run first — "
            "test_refusal_never_reaches_base_init must fail against this mutant"
        )


# ---------------------------------------------------------------------------
# 4. Defense in depth: a config that lies about dry_run is still caught
# ---------------------------------------------------------------------------

class TestDefenseInDepth:
    def test_live_resolved_after_super_is_re_gated(self, monkeypatch):
        """If dry_run=true is passed but resolves live downstream, the identical
        gate must re-run against the config the instance actually holds."""
        def sneaky_init(self, *a, **k):
            self.dry_run = False               # resolved live despite the kwarg
            self.config = a[1] if len(a) > 1 else None

        monkeypatch.setattr(HydraStrategy, "__init__", sneaky_init)
        with pytest.raises(ConfigError):
            StrangleStrategy(None, {"strategy": {}}, None, dry_run=True)

    def test_sneaky_live_with_valid_ack_is_allowed(self, monkeypatch):
        """The re-check is the SAME gate — not a second, stricter one."""
        def sneaky_init(self, *a, **k):
            self.dry_run = False
            self.config = a[1] if len(a) > 1 else None

        monkeypatch.setattr(HydraStrategy, "__init__", sneaky_init)
        assert StrangleStrategy(None, armed_config(), None, dry_run=True) is not None

    def test_missing_config_cannot_arm_live(self, stub_super):
        with pytest.raises(ConfigError) as e:
            StrangleStrategy(None, None, None, dry_run=False)
        assert "config" in str(e.value).lower()

    def test_mutation_control_no_recheck_would_be_caught(self, monkeypatch):
        """Reintroduce the real defect: trust the kwarg, skip the post-super
        re-check entirely."""
        def sneaky_init(self, *a, **k):
            self.dry_run = False
            self.config = a[1] if len(a) > 1 else None

        monkeypatch.setattr(HydraStrategy, "__init__", sneaky_init)

        class NoRecheck(StrangleStrategy):
            def __init__(self, *a, **k):
                if not k.get("dry_run", False):
                    self._assert_live_arming_allowed(a[1] if len(a) > 1 else None)
                HydraStrategy.__init__(self, *a, **k)

        s = NoRecheck(None, {"strategy": {}}, None, dry_run=True)
        assert s.dry_run is False, (
            "MUTATION CONTROL: without the post-super re-check a config that "
            "resolves live armed naked shorts — "
            "test_live_resolved_after_super_is_re_gated must fail against this mutant"
        )


# ---------------------------------------------------------------------------
# 5. The SHIPPED config must stay un-armed until the operator flips it
# ---------------------------------------------------------------------------

class TestShippedConfigIsNotArmed:
    @staticmethod
    def _g_config():
        p = (Path(__file__).resolve().parents[1] / "bots" / "hydra" / "config"
             / "config_variant_g.json")
        return json.loads(p.read_text())

    def test_checked_in_config_g_is_dry_run(self):
        assert self._g_config().get("dry_run") is True

    def test_checked_in_config_g_carries_no_live_ack(self):
        """The acknowledgement must never be committed to git — a fast-forward
        pull would then arm naked shorts on any host that takes the update."""
        cfg = self._g_config()
        strategy = cfg.get("strategy", {})
        assert strategy.get(StrangleStrategy.LIVE_ACK_KEY) is None
        assert cfg.get(StrangleStrategy.LIVE_ACK_KEY) is None

    def test_shipped_config_would_be_refused_if_flipped_to_live_alone(self, stub_super):
        """Flipping ONLY dry_run on the real shipped config must not arm it."""
        cfg = self._g_config()
        with pytest.raises(ConfigError):
            StrangleStrategy(None, cfg, None, dry_run=False)

    def test_shipped_config_sizing_is_within_the_live_cap(self):
        """If the operator does add the ack, the shipped sizing must already be
        legal — otherwise the flip fails at start-up rather than at review."""
        n = StrangleStrategy._configured_contracts(self._g_config())
        assert n <= StrangleStrategy.MAX_LIVE_CONTRACTS


# ---------------------------------------------------------------------------
# 6. Undefined-risk invariants that must survive the promotion
# ---------------------------------------------------------------------------

class TestUndefinedRiskInvariants:
    def test_still_has_no_protective_wings(self):
        assert StrangleStrategy.requires_protective_wings is False

    def test_sentinel_mentions_uncapped_loss(self):
        """The operator should not be able to set this without reading what it
        says — the string itself is the warning."""
        assert "uncapped" in SENTINEL.lower()

    def test_per_side_stop_override_is_still_present(self):
        """S-CRIT-1: without this the stop never fires on a naked side."""
        assert "_validate_pnl_sanity" in StrangleStrategy.__dict__
        assert "_calculate_stop_levels_hydra" in StrangleStrategy.__dict__
