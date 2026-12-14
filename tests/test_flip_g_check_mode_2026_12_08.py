"""`flip_g_live.sh --check` — the read-only rehearsal of Friday's flip.

WHY THIS EXISTS. Until 2026-12-08 there was no way to learn that a guard would
abort except by running the real flip at 22:45 on flip night. Two guards had
already needed correcting for exactly that failure mode (Guard 2's RTH
sequencing trap, Guard 6's missing taxonomy row), and both were found by
reading, not by running. ``--check`` runs all eight guards read-only, reports a
per-guard verdict, and returns BEFORE the first mutation.

WHY THESE TESTS EXECUTE THE REAL SCRIPT. The Guard 8 suite
(test_flip_g_settlement_guard_2026_12_08.py) parses the script, and parsing is
blind in a specific way that bit immediately: inserting Guard 8 split the
``# -- Config edit helper ----`` comment across two lines, leaving a line of
bare box-drawing characters that **bash executes**. ``bash -n`` accepts it (a
stray command is valid syntax) and 25 parse-based tests passed against it. Only
running the script surfaced ``line 290: ----: command not found``. So the tests
below actually run it: ``--help``, an unknown argument, and a full ``--check``
all terminate before touching anything, so they are safe anywhere.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "flip_g_live.sh"


@pytest.fixture(scope="module")
def src() -> str:
    return SCRIPT.read_text()


@pytest.fixture(scope="module")
def lines(src: str) -> list[str]:
    return src.splitlines()


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        capture_output=True, text=True, timeout=180, cwd=str(REPO),
    )


# ───────────────────────── it really runs, and stops ────────────────────────

class TestRealExecution:
    """The three argument paths, executed. None of them can mutate anything."""

    def test_help_exits_zero_and_documents_check(self):
        p = _run("--help")
        assert p.returncode == 0, p.stderr
        assert "--check" in p.stdout
        # The usage line must say --check is harmless; an operator reading only
        # `--help` at 22:45 should not have to infer it.
        assert "change nothing" in p.stdout, p.stdout
        assert "READ-ONLY" in p.stdout, p.stdout

    def test_an_unknown_argument_refuses_instead_of_flipping(self):
        """`flip_g_live.sh --dry-run` is a typo for a flag that does not exist.

        Before the mode block, an unrecognised argument was IGNORED and the
        script armed an undefined-risk strategy anyway. It must now refuse, and
        with a code distinct from both "flip done" (0) and "guard aborted" (1).
        """
        p = _run("--dry-run")
        assert p.returncode == 2, (p.returncode, p.stdout, p.stderr)
        assert "unknown argument" in p.stdout
        # It must NOT have started the flip.
        assert "STEP 1:" not in p.stdout
        assert "STEP 2:" not in p.stdout

    def test_check_runs_every_guard_and_returns_before_step_1(self):
        p = _run("--check")
        out = p.stdout + p.stderr
        assert "READ-ONLY rehearsal" in out
        assert "CHECK RESULT" in out, out[-2000:]
        # Whatever the verdict, it must never reach a mutation.
        assert "STEP 1:" not in out
        assert "STEP 2:" not in out
        # And the verdict must match the exit code, both ways.
        assert p.returncode in (0, 1), (p.returncode, out[-2000:])
        if p.returncode == 1:
            assert "WOULD ABORT" in out and "blocking:" in out
        else:
            assert "ALL GUARDS CLEAR" in out

    def test_check_does_not_stop_at_the_first_failing_guard(self):
        """One rehearsal must name EVERY blocker, not just the first.

        This is the single behavioural difference from a real run, and it is the
        whole point: discovering blockers one flip-night at a time is what this
        mode exists to prevent. Skipped where the environment happens to satisfy
        the guards (i.e. on the VM after settlement), since there is then
        nothing to accumulate.
        """
        p = _run("--check")
        out = p.stdout + p.stderr
        if p.returncode == 0:
            pytest.skip("all guards pass in this environment — nothing to accumulate")
        blocking = [ln for ln in out.splitlines() if "blocking:" in ln]
        assert len(blocking) == 1
        named = blocking[0].split("blocking:", 1)[1]
        distinct = {g.strip() for g in named.split(",") if g.strip()}
        assert len(distinct) >= 2, (
            "check mode reported only %r — it appears to have exited at the "
            "first failing guard instead of continuing" % named
        )

    def test_execution_emits_no_stray_shell_errors(self):
        """The regression that parse-based tests could not see.

        A comment split across two lines leaves bare box-drawing characters
        that bash tries to EXECUTE. Harmless by luck (no `set -e`, and the
        characters are not a real command) but it meant a line of the flip
        script was being executed rather than read, and it printed a confusing
        error into the one log an operator reads while arming naked shorts.
        """
        p = _run("--check")
        out = p.stdout + p.stderr
        for bad in ("command not found", "syntax error", "unexpected token",
                    "unbound variable"):
            assert bad not in out, "%r in output:\n%s" % (bad, out[-2000:])


# ──────────────────────── no line is accidentally code ──────────────────────

class TestNoAccidentalCommands:

    def test_no_line_is_only_box_drawing_characters(self, lines):
        offenders = [
            (i + 1, ln) for i, ln in enumerate(lines)
            if re.fullmatch(r"[\s─━┄┅]+", ln) and ln.strip()
        ]
        assert not offenders, (
            "line(s) %r consist only of box-drawing characters and are OUTSIDE a "
            "comment, so bash executes them. This happens when an edit splits a "
            "`# -- Heading ----` banner. Re-join the banner onto one commented line."
            % offenders
        )

    def test_every_banner_line_is_commented(self, lines):
        """A banner must begin with `#`, wherever the box characters sit."""
        bad = [
            (i + 1, ln[:60]) for i, ln in enumerate(lines)
            if "───" in ln and not ln.lstrip().startswith("#")
        ]
        assert not bad, "un-commented banner line(s): %r" % bad

    @pytest.mark.parametrize("script", [
        "flip_g_live.sh", "flip_g_rollback.sh",
        "flip_bc_swap.sh", "flip_bc_rollback.sh",
    ])
    def test_the_sibling_flip_scripts_are_clean_too(self, script):
        """Same defect class, every script that can move the live seat."""
        p = REPO / "scripts" / script
        if not p.exists():
            pytest.skip("%s not present on this branch" % script)
        for i, ln in enumerate(p.read_text().splitlines(), 1):
            if "───" in ln:
                assert ln.lstrip().startswith("#"), \
                    "%s:%d is an un-commented banner: %r" % (script, i, ln[:60])


# ───────────────────── the early return precedes every mutation ─────────────

MUTATORS = (
    re.compile(r"^\s*set_key\s+\""),          # a CALL, not the `set_key() {` definition
    re.compile(r"^\s*systemctl\s+(restart|start|stop)\b"),
    re.compile(r"^\s*git\s+.*\bcommit\b"),
    re.compile(r"^\s*(cp|mv|rm|tee)\b"),
)


def _first_mutation_line(lines: list[str]) -> int:
    for i, ln in enumerate(lines, 1):
        if any(m.match(ln) for m in MUTATORS):
            return i
    raise AssertionError("found no mutating command at all — the regexes are stale")


def _check_exit_line(lines: list[str]) -> int:
    for i, ln in enumerate(lines, 1):
        if 'if [ "$CHECK" = 1 ]; then' in ln:
            return i
    raise AssertionError("the --check early-return block is gone")


class TestTheBoundaryHolds:

    def test_check_returns_before_anything_mutates(self, lines):
        gate = _check_exit_line(lines)
        first = _first_mutation_line(lines)
        assert gate < first, (
            "the --check early return is at line %d but a mutating command "
            "appears at line %d, ABOVE it — check mode would change the live "
            "seat" % (gate, first)
        )

    def test_the_gate_block_actually_exits(self, lines):
        gate = _check_exit_line(lines)
        block = "\n".join(lines[gate - 1: gate + 14])
        assert "exit 1" in block and "exit 0" in block, (
            "the --check block must exit on BOTH verdicts, or execution falls "
            "through into STEP 1:\n%s" % block
        )

    def test_the_first_mutation_is_still_step_1(self, lines):
        """Pins the boundary's meaning: if a mutation is ever added above
        STEP 1, this fails and the gate must move with it."""
        first = _first_mutation_line(lines)
        window = "\n".join(lines[max(0, first - 6): first])
        assert "STEP 1" in window, (
            "the first mutating command (line %d) is no longer inside STEP 1; "
            "re-check that the --check gate still precedes it:\n%s"
            % (first, window)
        )


# ──────────────────────── every guard routes through the shim ───────────────

EXPECTED_GUARD_LABELS = {
    "Guard 1 (broker session)",
    "Guard 2 (fresh paper-smoke PASS)",
    "Guard 3 (two-key arming gate deployed)",
    "Guard 4 (halt criteria approval commit)",
    "Guard 5 (FOMC window)",
    "Guard 5 (FOMC window unreadable)",
    "Guard 6 (taxonomy declares new seat)",
    "Guard 6 (taxonomy unreadable)",
    "Guard 7 (positions unreadable)",
    "Guard 7 (account not flat)",
    "Guard 8 (settlement pending)",
    "Guard 8 (settlement unconfirmable)",
    "ACK sentinel readable",
}


class TestGuardsUseTheShim:

    def test_all_thirteen_abort_sites_are_labelled(self, src):
        found = set(re.findall(r'check_or_exit "([^"]+)"', src))
        assert found == EXPECTED_GUARD_LABELS, (
            "missing: %r / unexpected: %r"
            % (sorted(EXPECTED_GUARD_LABELS - found), sorted(found - EXPECTED_GUARD_LABELS))
        )

    def test_every_guard_number_one_to_eight_is_represented(self, src):
        found = " ".join(re.findall(r'check_or_exit "([^"]+)"', src))
        for n in range(1, 9):
            assert "Guard %d " % n in found, "Guard %d has no abort site" % n

    def test_no_guard_still_exits_directly(self, lines):
        """A bare `exit 0` between the mode block and the gate would bypass the
        accumulator, so that guard would silently stop a rehearsal early."""
        start = next(i for i, ln in enumerate(lines, 1) if "check_or_exit() {" in ln)
        gate = _check_exit_line(lines)
        offenders = [
            (i, lines[i - 1].strip())
            for i in range(start, gate)
            if re.fullmatch(r"\s*exit\s+0\s*", lines[i - 1])
        ]
        assert not offenders, (
            "guard region holds a bare `exit 0` at %r — route it through "
            "check_or_exit so --check can report it" % offenders
        )

    def test_the_shim_preserves_a_real_runs_exit_code(self, src):
        """`exit "${2:-0}"` — default 0 (a guard abort, which is not a failure)
        while the ACK prerequisite keeps its own 1. Collapsing this to a literal
        would change what a real abort returns."""
        m = re.search(r"check_or_exit\(\) \{(.*?)\n\}", src, re.S)
        assert m, "check_or_exit is gone"
        body = m.group(1)
        assert 'exit "${2:-0}"' in body, body
        assert 'check_or_exit "ACK sentinel readable" 1' in src

    def test_the_shim_only_returns_in_check_mode(self, src):
        m = re.search(r"check_or_exit\(\) \{(.*?)\n\}", src, re.S)
        body = m.group(1)
        assert '[ "$CHECK" = 1 ] && return 0' in body, (
            "the shim must return ONLY under --check; in a real run it must "
            "still exit:\n%s" % body
        )


class TestTheShimBehavesAsClaimed:
    """Execute the shim itself, both modes, rather than trusting its text."""

    @staticmethod
    def _harness(src: str, check: str) -> subprocess.CompletedProcess:
        shim = re.search(r'FAILED=""\ncheck_or_exit\(\) \{.*?\n\}', src, re.S)
        assert shim, "could not isolate the shim"
        prog = "\n".join([
            "set -uo pipefail",
            'log() { echo "flip_g_live: $*"; }',
            "CHECK=%s" % check,
            shim.group(0),
            'check_or_exit "first"',
            'check_or_exit "second"',
            'echo "REACHED_END failed=[$FAILED]"',
        ])
        return subprocess.run(["bash", "-c", prog],
                              capture_output=True, text=True, timeout=30)

    def test_in_check_mode_it_accumulates_and_continues(self, src):
        p = self._harness(src, "1")
        assert p.returncode == 0, p.stderr
        assert "REACHED_END failed=[first, second]" in p.stdout, p.stdout

    def test_in_a_real_run_the_first_call_exits(self, src):
        p = self._harness(src, "0")
        assert p.returncode == 0           # default code for a guard abort
        assert "REACHED_END" not in p.stdout, (
            "a real run continued past a failed guard:\n%s" % p.stdout
        )

    def test_in_a_real_run_an_explicit_code_is_honoured(self, src):
        shim = re.search(r'FAILED=""\ncheck_or_exit\(\) \{.*?\n\}', src, re.S).group(0)
        prog = "\n".join([
            "set -uo pipefail", 'log() { echo "$*"; }', "CHECK=0", shim,
            'check_or_exit "ack" 1', 'echo REACHED_END',
        ])
        p = subprocess.run(["bash", "-c", prog], capture_output=True,
                           text=True, timeout=30)
        assert p.returncode == 1
        assert "REACHED_END" not in p.stdout


class TestDocumented:

    def test_the_header_explains_the_mode_and_its_exit_codes(self, src):
        head = src[:src.index("set -uo pipefail")]
        assert "--check" in head
        assert "exit 0" in head and "exit 1" in head, (
            "the header must state what each exit code means — an operator "
            "reads this at 22:45 on flip night"
        )

    def test_the_header_says_it_continues_past_a_failure(self, src):
        head = src[:src.index("set -uo pipefail")]
        assert "RECORDED" in head or "recorded" in head
