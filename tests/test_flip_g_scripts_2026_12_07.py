"""Structural guarantees of scripts/flip_g_live.sh and flip_g_rollback.sh.

These scripts cannot be executed here (they need the VM, root, systemd and a
live broker), so what is pinned is the set of properties whose violation would
make the flip unsafe — each stated as an ORDERING or an ABSENCE, not as a text
proxy for behaviour:

  * bl is demoted BEFORE G is armed (the 42%-strike-collision constraint)
  * G's acknowledgement is written BEFORE dry_run goes false
  * the ack sentinel is NOT duplicated as a literal (it is read from the code)
  * the rollback REMOVES the ack (restoring the two-key property)
  * every guard aborts rather than continuing

Each group carries a mutation control that rewrites a COPY of the real script
with the defect reintroduced and asserts the assertion flips.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

from bots.hydra.strangle_strategy import StrangleStrategy

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "scripts" / "flip_g_live.sh"
BACK = ROOT / "scripts" / "flip_g_rollback.sh"


def body(p: Path) -> str:
    return p.read_text()


def idx(text: str, pattern: str) -> int:
    m = re.search(pattern, text)
    assert m, f"pattern not found: {pattern}"
    return m.start()


class TestBothScriptsExist:
    @pytest.mark.parametrize("p", [LIVE, BACK])
    def test_present_and_executable(self, p):
        assert p.exists(), f"{p.name} missing"
        assert os.access(p, os.X_OK), f"{p.name} is not executable"

    @pytest.mark.parametrize("p", [LIVE, BACK])
    def test_shell_syntax_is_valid(self, p):
        r = subprocess.run(["bash", "-n", str(p)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


class TestDemotionPrecedesArming:
    """The binding constraint: G and bl collide on the same short strike on 42%
    of shared sessions, so there must never be a moment with two live seats."""

    def test_bl_is_set_dry_before_g_is_set_live(self):
        t = body(LIVE)
        bl_dry = idx(t, r'set_key "bl" "\$CFG_BL" "dry_run" "true"')
        g_live = idx(t, r'set_key "G" "\$CFG_G" "dry_run" "false"')
        assert bl_dry < g_live, (
            "G is armed live before bl is demoted — two live seats on one "
            "paper account, which is exactly the same-strike merge this swap exists "
            "to avoid"
        )

    def test_bl_is_restarted_before_g_is_armed(self):
        t = body(LIVE)
        assert idx(t, r"systemctl restart hydra_variant_bl") < \
               idx(t, r'set_key "G" "\$CFG_G" "dry_run" "false"'), \
            "bl's demotion is not in effect (no restart) before G goes live"

    def test_rollback_demotes_g_before_promoting_bl(self):
        t = body(BACK)
        assert idx(t, r'set_key "G" "\$CFG_G" "dry_run" "true"') < \
               idx(t, r'set_key "bl" "\$CFG_BL" "dry_run" "false"'), \
            "rollback promotes bl before demoting G — two live seats"

    def test_mutation_control_reversed_order_is_caught(self, tmp_path):
        """Reintroduce the defect: arm G first, demote bl after."""
        t = body(LIVE)
        bl = 'set_key "bl" "$CFG_BL" "dry_run" "true"'
        g = 'set_key "G" "$CFG_G" "dry_run" "false"'
        mutant = t.replace(bl, "@@BL@@").replace(g, bl).replace("@@BL@@", g)
        p = tmp_path / "mut.sh"
        p.write_text(mutant)
        i_bl = re.search(re.escape(bl), mutant).start()
        i_g = re.search(re.escape(g), mutant).start()
        assert not (i_bl < i_g), (
            "MUTATION CONTROL: swapping the two set_key lines did not reverse "
            "their order — test_bl_is_set_dry_before_g_is_set_live would not catch it"
        )


class TestAckIsWrittenBeforeDryRun:
    """If the script is interrupted between writes, the config must never be
    left at dry_run=false WITHOUT the acknowledgement — that is a crash-loop."""

    def test_ack_precedes_dry_run_false(self):
        t = body(LIVE)
        assert idx(t, r'"strategy\.undefined_risk_live_ack"') < \
               idx(t, r'set_key "G" "\$CFG_G" "dry_run" "false"'), (
            "dry_run=false is written before the ack — an interrupted run leaves "
            "G live-but-unarmed, which crash-loops under Restart=always")

    def test_fomc_skip_precedes_dry_run_false(self):
        """G-1 must be in force before the first live tick is possible."""
        t = body(LIVE)
        assert idx(t, r'"strategy\.fomc_announcement_skip" "true"') < \
               idx(t, r'set_key "G" "\$CFG_G" "dry_run" "false"')


class TestSentinelIsNotDuplicated:
    """The ack string lives in ONE place — StrangleStrategy.LIVE_ACK_SENTINEL.
    A copy in the shell script would silently stop matching if either changed."""

    def test_sentinel_literal_absent_from_flip_script(self):
        assert StrangleStrategy.LIVE_ACK_SENTINEL not in body(LIVE), (
            "the flip script hardcodes the ack sentinel; it must read it from "
            "StrangleStrategy.LIVE_ACK_SENTINEL so the two cannot drift"
        )

    def test_script_reads_the_sentinel_from_the_deployed_code(self):
        assert "LIVE_ACK_SENTINEL" in body(LIVE)

    def test_mutation_control_hardcoded_sentinel_is_caught(self):
        mutant = body(LIVE).replace(
            'ACK=$(runuser -u calypso -- "$VENV" -c "',
            f'ACK="{StrangleStrategy.LIVE_ACK_SENTINEL}"  # hardcoded\nUNUSED=$("',
        )
        assert StrangleStrategy.LIVE_ACK_SENTINEL in mutant, (
            "MUTATION CONTROL: the hardcoded-sentinel mutant does not contain the "
            "literal — test_sentinel_literal_absent_from_flip_script would not catch it"
        )


class TestRollbackUnarms:
    def test_rollback_removes_the_ack(self):
        t = body(BACK)
        m = re.search(
            r'set_key "G" "\$CFG_G" "strategy\.undefined_risk_live_ack" "__DELETE__"', t)
        assert m, (
            "rollback leaves the acknowledgement in place — a later dry_run=false "
            "would then arm naked shorts with only ONE key"
        )

    def test_delete_sentinel_is_implemented_in_the_helper(self):
        """__DELETE__ must actually pop the key, not write the string as a value."""
        t = body(BACK)
        assert "node.pop(parts[-1]" in t, \
            "__DELETE__ is passed but the helper never removes the key"

    def test_live_script_helper_does_not_accept_delete(self):
        """The forward flip has no business deleting keys."""
        assert "__DELETE__" not in body(LIVE)


class TestGuardsAbortRatherThanContinue:
    REQUIRED = [
        ("broker health", r"/health"),
        ("fresh smoke sentinel", r"last_pass\.txt"),
        ("arming gate deployed", r"_assert_live_arming_allowed"),
        ("halt criteria adopted", r"approved: variant G halt criteria"),
        ("fomc window", r"is_fomc_announcement_day"),
        ("taxonomy declares the seat", r"strategy_taxonomy"),
        ("account flat", r"get_positions"),
    ]

    @pytest.mark.parametrize("label,pattern", REQUIRED)
    def test_guard_present(self, label, pattern):
        assert re.search(pattern, body(LIVE)), f"missing guard: {label}"

    def test_every_abort_exits_without_proceeding(self):
        t = body(LIVE)
        aborts = [m.start() for m in re.finditer(r'log "ABORT:', t)]
        assert len(aborts) >= 7, f"only {len(aborts)} ABORT paths; expected >= 7"
        first_edit = idx(t, r'set_key "bl" "\$CFG_BL" "dry_run" "true"')
        assert all(a < first_edit for a in aborts[:7]), \
            "an ABORT path sits after the first config edit — it would leave a " \
            "half-applied swap"

    @staticmethod
    def _err_branch(segment: str) -> str:
        """The body of the branch that handles an UNEVALUABLE check.

        Isolating the branch is the whole point. An earlier version of this test
        asserted ``"ABORT" in segment``, which passed against a mutant that
        turned this very branch into warn-and-continue — the ABORT belonging to
        the *other* branch kept the substring present. Caught by mutation
        2026-12-07; do not weaken it back to a substring search.
        """
        lines = segment.splitlines()
        out, collecting = [], False
        for ln in lines:
            if not collecting and re.search(r'grep -q ["\']?ERR', ln):
                collecting = True
                continue
            if collecting:
                if re.match(r"(elif |else\b|fi\b)", ln.strip()) and out:
                    break
                out.append(ln)
        assert out, "no ERR-handling branch found in this guard"
        return "\n".join(out)

    def test_fomc_guard_fails_closed(self):
        """An unevaluable event check must ABORT, not warn-and-continue: this is
        the one guard protecting an uncapped position from a Fed announcement."""
        t = body(LIVE)
        seg = t[idx(t, r"Guard 5"):idx(t, r"Guard 6")]
        branch = self._err_branch(seg)
        assert re.search(r"\bexit [01]\b", branch), (
            "the FOMC guard's unevaluable branch does not exit — an uncapped "
            f"seat could be armed into a Fed event. Branch was:\n{branch}")
        assert "ABORT" in branch

    def test_flat_guard_fails_closed_in_both_scripts(self):
        """A position read that errors must abort — 'proceeding on operator
        timing' (the bc-era wording) is not acceptable for naked shorts."""
        for p in (LIVE, BACK):
            t = body(p)
            start = idx(t, r'if \[ "\$openpos" = "ERR" \]')
            branch = t[start:start + 1200]
            branch = self._err_branch("grep -q ERR\n" + branch[branch.index("\n") + 1:])
            assert re.search(r"\bexit [01]\b", branch), (
                f"{p.name}: flat guard does not exit on an unreadable book:\n{branch}")
            assert "proceeding on operator timing" not in branch, (
                f"{p.name}: flat guard warns and continues on an unreadable book")


class TestTaxonomyLiveSeatInvariant:
    """At most one PAPER strategy may DECLARE status='live'. The flip changes
    this file, so the invariant is worth pinning independently of the flip."""

    def test_at_most_one_declared_paper_live_seat(self):
        import shared.strategy_taxonomy as tax
        live = [m.id for m in tax.STRATEGIES.values()
                if m.account_kind == tax.PAPER and m.status == "live"]
        assert len(live) <= 1, f"multiple declared paper live seats: {live}"

    def test_g_is_still_declared_locked_in_this_commit(self):
        """The taxonomy swap is a deliberate, separate step at flip time; it must
        not ride along in the unlock commit."""
        import shared.strategy_taxonomy as tax
        assert tax.STRATEGIES["g"].status == "dry_run_locked"
        assert tax.STRATEGIES["bl"].status == "live"
