"""Variant GF — the FOMC-event shadow of G, created 2026-12-07.

Blocker G-1 was resolved by SPLITTING it: the LIVE seat stops trading FOMC
announcement days, and this permanently-dry-run shadow keeps recording them.

What must hold, and why each is pinned:

  * GF differs from G in EXACTLY ONE strategy setting. If it drifts, the shadow
    stops being a shadow and its event-day record stops meaning anything.
  * GF can NEVER be armed. It must not carry the acknowledgement key, and the
    two-key gate must refuse it.
  * GF is wired into EVERY fleet list. This repo has recorded the same defect
    four times — a fleet list or stop command written without a variant
    (2026-09-19 D/E/F/G; `ab63407` the DB backup; 2026-11-16 the gating audit;
    2026-11-22 the runbook stop commands) — so a new variant is pinned against
    the taxonomy rather than trusted to have been added everywhere.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import shared.strategy_taxonomy as tax
from bots.hydra.base_strategy import ConfigError
from bots.hydra.strangle_strategy import StrangleStrategy
from bots.hydra.strategy import HydraStrategy

ROOT = Path(__file__).resolve().parents[1]
CFG_G = ROOT / "bots" / "hydra" / "config" / "config_variant_g.json"
CFG_GF = ROOT / "bots" / "hydra" / "config" / "config_variant_gf.json"
UNIT_GF = ROOT / "deploy" / "hydra_variant_gf.service"


def cfg(p: Path) -> dict:
    return json.loads(p.read_text())


def flat(d, pre=""):
    out = {}
    for k, v in d.items():
        key = f"{pre}{k}"
        if isinstance(v, dict):
            out.update(flat(v, key + "."))
        else:
            out[key] = v
    return out


# ---------------------------------------------------------------------------
# 1. Taxonomy
# ---------------------------------------------------------------------------

class TestTaxonomy:
    def test_gf_is_registered(self):
        assert "gf" in tax.STRATEGIES

    def test_gf_is_paper_and_dry_run_shadow(self):
        m = tax.STRATEGIES["gf"]
        assert m.account_kind == tax.PAPER
        assert m.status == "dry_run_shadow"

    def test_gf_shares_g_s_group_and_shape(self):
        g, gf = tax.STRATEGIES["g"], tax.STRATEGIES["gf"]
        assert gf.group_id == g.group_id == "undefined_risk_0dte"
        assert gf.structure_family == g.structure_family
        assert gf.pnl_shape == g.pnl_shape
        assert gf.strategy_class == g.strategy_class == "strangle"

    def test_gf_does_not_become_a_live_seat_candidate(self):
        live = [k for k, v in tax.STRATEGIES.items()
                if v.account_kind == tax.PAPER and v.status == "live"]
        assert "gf" not in live
        assert len(live) <= 1


# ---------------------------------------------------------------------------
# 2. EXACTLY ONE intentional strategy difference from G
# ---------------------------------------------------------------------------

class TestOnlyOneDifference:
    # Keys that legitimately differ: identity, paths, and the one flag.
    ALLOWED = {
        "bot_name",
        "api_pacing_multiplier",
        "logging.log_dir",
        "logging.spreadsheet_name",
        "strategy.fomc_announcement_skip",
        "alerts.email",
        "alerts.phone_number",
    }

    def test_no_unexpected_strategy_divergence(self):
        fg, fgf = flat(cfg(CFG_G)), flat(cfg(CFG_GF))
        diffs = {
            k for k in set(fg) | set(fgf)
            if fg.get(k, "<absent>") != fgf.get(k, "<absent>")
            and not k.split(".")[-1].startswith("_comment")
        }
        unexpected = diffs - self.ALLOWED
        assert not unexpected, (
            f"GF has drifted from G in {sorted(unexpected)} — it is supposed to be "
            "the SAME strategy on a different FOMC setting, so any other "
            "difference makes its event-day record incomparable to G's"
        )

    def test_the_one_flag_is_false_on_gf(self):
        assert cfg(CFG_GF)["strategy"]["fomc_announcement_skip"] is False

    def test_t_plus_one_skip_still_matches_g(self):
        """T+1 was never the open question — only announcement day."""
        g, gf = cfg(CFG_G)["strategy"], cfg(CFG_GF)["strategy"]
        assert gf.get("fomc_t1_skip_enabled") == g.get("fomc_t1_skip_enabled") is True

    def test_contracts_match_g(self):
        assert (cfg(CFG_GF)["strategy"]["contracts_per_entry"]
                == cfg(CFG_G)["strategy"]["contracts_per_entry"] == 1)

    def test_gf_runs_the_slowest_heartbeat_in_the_fleet(self):
        """Rate-gate hygiene: a 10th process is a real cost (72% of calls were
        already waiting when GF was added)."""
        assert cfg(CFG_GF)["api_pacing_multiplier"] >= 4.0


# ---------------------------------------------------------------------------
# 3. GF can never be armed
# ---------------------------------------------------------------------------

class TestCanNeverBeArmed:
    def test_config_is_dry_run(self):
        assert cfg(CFG_GF)["dry_run"] is True

    def test_config_carries_no_acknowledgement(self):
        c = cfg(CFG_GF)
        assert c["strategy"].get(StrangleStrategy.LIVE_ACK_KEY) is None
        assert c.get(StrangleStrategy.LIVE_ACK_KEY) is None

    def test_the_gate_refuses_gf_even_flipped_to_live(self, monkeypatch):
        """Flipping only dry_run must not arm it."""
        monkeypatch.setattr(HydraStrategy, "__init__",
                            lambda self, *a, **k: None, raising=False)
        with pytest.raises(ConfigError):
            StrangleStrategy(None, cfg(CFG_GF), None, dry_run=False)

    def test_alerts_are_disabled(self):
        assert cfg(CFG_GF)["alerts"]["enabled"] is False


# ---------------------------------------------------------------------------
# 4. Path isolation — bl spent its first days writing into b's log file
# ---------------------------------------------------------------------------

class TestPathIsolation:
    def test_log_dir_is_its_own(self):
        """`logging.log_dir` BEATS HYDRA_VARIANT_ID, which is how bl wrote into
        B-A's log for days (2026-10-09)."""
        assert cfg(CFG_GF)["logging"]["log_dir"] == "logs/hydra_variant_gf"
        assert cfg(CFG_GF)["logging"]["log_dir"] != cfg(CFG_G)["logging"]["log_dir"]

    def test_unit_sets_its_own_variant_id_and_paths(self):
        u = UNIT_GF.read_text()
        assert 'HYDRA_VARIANT_ID=gf"' in u
        assert "/opt/calypso/data/variant_gf/hydra_state.json" in u
        assert "/opt/calypso/data/variant_gf/state_snapshots" in u
        assert "config_variant_gf.json" in u
        assert "SyslogIdentifier=hydra_variant_gf" in u

    def test_unit_has_no_leftover_variant_g_paths(self):
        u = UNIT_GF.read_text()
        import re
        assert not re.search(r"variant_g(?![a-z])", u), (
            "the GF unit still references variant_g paths — it would share "
            "state/db/logs with G"
        )

    def test_unit_proxies_through_the_shared_broker(self):
        """Without this it opens its own IBKR session and evicts the fleet."""
        assert "CALYPSO_BROKER_URL=http://127.0.0.1:8788" in UNIT_GF.read_text()


# ---------------------------------------------------------------------------
# 5. Wired into EVERY fleet list (the four-time-recurring defect)
# ---------------------------------------------------------------------------

class TestWiredEverywhere:
    def test_in_both_nightly_audit_variant_lists(self):
        """The gating audit omitted the LIVE SEAT once (2026-11-16). Every PAPER
        strategy must appear in both lists."""
        for rel in ("scripts/audit_fleet_correctness.py",
                    "scripts/audit_telemetry_health.py"):
            t = (ROOT / rel).read_text()
            assert '"gf"' in t, f"{rel} does not audit variant gf"

    def test_every_paper_strategy_is_in_both_audit_lists(self):
        """Derived from the taxonomy, so the NEXT variant fails this too."""
        import re
        for rel in ("scripts/audit_fleet_correctness.py",
                    "scripts/audit_telemetry_health.py"):
            t = (ROOT / rel).read_text()
            m = re.search(r"^VARIANTS = \[(.*?)\]", t, re.M)
            assert m, rel
            listed = set(re.findall(r'"([a-z]*)"', m.group(1)))
            for vid in tax.ids_for_account_kind(tax.PAPER):
                token = "" if vid == "a" else vid
                assert token in listed, f"{rel}: missing variant {vid!r}"

    def test_argus_watches_every_non_a_paper_variant(self):
        """🔴 ARGUS's VARIANT_IDS was ("b" "c" "d" "e" "f" "g") until 2026-12-07
        — no "bl" (THE LIVE SEAT since 2026-10-09) and no "h". The HEALTH
        MONITOR was watching a dry-run shadow and not the bot placing real
        paper orders, for about two months.

        Fifth recorded instance of one defect: a fleet list written against the
        variants that existed when the line was authored. Derived from the
        taxonomy so the NEXT variant fails this too. Variant A is excluded —
        it is covered by ARGUS's inline CHECKs, not by check_variant_health().
        """
        import re
        t = (ROOT / "services" / "argus" / "health_check.sh").read_text()
        m = re.search(r"^VARIANT_IDS=\((.*?)\)", t, re.M)
        assert m, "VARIANT_IDS not found in ARGUS"
        listed = set(re.findall(r'"([a-z]+)"', m.group(1)))
        expected = {v for v in tax.ids_for_account_kind(tax.PAPER) if v != "a"}
        missing = expected - listed
        assert not missing, (
            f"ARGUS does not health-check {sorted(missing)} — a freeze or "
            f"stale state on those variants would report PASS"
        )

    def test_argus_watches_the_declared_live_seat_specifically(self):
        """The one that costs money if it is missing."""
        import re
        t = (ROOT / "services" / "argus" / "health_check.sh").read_text()
        m = re.search(r"^VARIANT_IDS=\((.*?)\)", t, re.M)
        listed = set(re.findall(r'"([a-z]+)"', m.group(1)))
        seat = [k for k, v in tax.STRATEGIES.items()
                if v.account_kind == tax.PAPER and v.status == "live"]
        assert len(seat) == 1
        assert seat[0] in listed, (
            f"ARGUS does not watch the live paper seat {seat[0]!r}"
        )

    def test_in_the_dashboard_settings(self):
        from dashboard.backend.config import settings
        for attr in ("variant_gf_config_file", "variant_gf_backtesting_db",
                     "variant_gf_state_file", "variant_gf_log_file",
                     "variant_gf_label"):
            assert getattr(settings, attr, None) is not None, attr

    def test_in_every_claude_md_fleet_command(self):
        """Including the EMERGENCY STOP — a command labelled 'stop everything'
        that silently leaves a variant running is this repo's recorded defect."""
        md = (ROOT / "CLAUDE.md").read_text()
        fleet = [ln for ln in md.splitlines()
                 if "systemctl" in ln and "hydra_variant_h" in ln]
        assert fleet, "no fleet-wide systemctl commands found in CLAUDE.md"
        for ln in fleet:
            assert "hydra_variant_gf" in ln, (
                f"fleet command omits variant gf: {ln[:120]}..."
            )

    def test_the_unit_file_exists(self):
        assert UNIT_GF.exists()


# ---------------------------------------------------------------------------
# 6. REAL construction through the real registry path
# ---------------------------------------------------------------------------

class TestRealConstructionSmoke:
    """Constructs GF through build_strategy with the ACTUAL shipped config — no
    monkeypatched __init__, no __new__ bypass.

    This category of gap let a real bug ship undetected in a sibling variant:
    GhauriMeanReversionStrategy crashed on EVERY real construction (2026-08-27)
    while its unit-tested internals all passed. A config that cannot start is
    indistinguishable from a config that was never deployed, and on a dry-run
    shadow nobody would notice for weeks.
    """

    def test_gf_config_constructs_through_build_strategy(self):
        from unittest.mock import MagicMock
        from bots.hydra.registry import build_strategy
        s = build_strategy(cfg(CFG_GF), MagicMock(), MagicMock(), dry_run=True)
        assert isinstance(s, StrangleStrategy)
        assert s.dry_run is True

    def test_the_constructed_instance_has_the_shadow_s_defining_setting(self):
        """The one flag must survive config load, not just sit in the JSON."""
        from unittest.mock import MagicMock
        from bots.hydra.registry import build_strategy
        s = build_strategy(cfg(CFG_GF), MagicMock(), MagicMock(), dry_run=True)
        assert s.strategy_config.get("fomc_announcement_skip") is False
        assert s.fomc_t1_skip_enabled is True

    def test_the_constructed_instance_is_wingless_and_single_contract(self):
        from unittest.mock import MagicMock
        from bots.hydra.registry import build_strategy
        s = build_strategy(cfg(CFG_GF), MagicMock(), MagicMock(), dry_run=True)
        assert s.requires_protective_wings is False
        assert s.contracts_per_entry == 1

    def test_gh3_is_armed_on_the_shadow_too(self):
        """The shadow logs GH3-DRYRUN rather than alerting, but the detector must
        still be present — it is the only place GH3 gets exercised before the
        live seat ever needs it."""
        from unittest.mock import MagicMock
        from bots.hydra.registry import build_strategy
        s = build_strategy(cfg(CFG_GF), MagicMock(), MagicMock(), dry_run=True)
        assert s.GH3_LOSS_PER_CONTRACT == 1000.0
        assert hasattr(s, "_check_gh3_naked_exposure")
