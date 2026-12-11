"""Guard 8 of flip_g_live.sh — settlement must have COMPLETED, not just gone flat.

Why this guard exists
---------------------
Guard 7 proves the shared paper account is FLAT. On a 0DTE fleet that is true
from ~16:00 ET, the moment positions expire. Settlement — the step that resolves
expiries against the true settlement price and writes the day's books — runs
hours later, ~21:45-22:37 ET.

Restarting a strategy in that gap is a known, expensive bug: a post-close
restart left a stale SPX price in state and booked a phantom -$6,036.92
(CLAUDE.md "Stale-SPX settlement bug"; memory settlement_stale_spx_bug). The
flip script RESTARTS both bl and g, so before Guard 8 a 16:30 run passed every
check green and walked straight into it. The script's header said "run AFTER the
close + settlement" — prose, not a control.

What is pinned
--------------
1. The guard exists, reads the right signal, and runs BEFORE any mutation.
2. It fails CLOSED on an unreadable database (the 2026-11-16 lesson: a reader
   that cannot open a WAL database must say so, never read as routine).
3. It probes with an EXECUTE, because sqlite3.connect is lazy.
4. SETTLE_IDS covers every unit the script actually restarts — parsed from the
   script, so adding a restart without extending the list FAILS here. That
   "fleet list written against what existed then" defect has shipped five times
   in this repo; a derived test is the only thing that has ever caught it.
5. The embedded python is syntactically valid and returns the three documented
   verdicts against REAL sqlite databases — including a genuinely empty one.
"""

from __future__ import annotations

import ast
import re
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FLIP = REPO / "scripts" / "flip_g_live.sh"


@pytest.fixture(scope="module")
def src() -> str:
    return FLIP.read_text()


@pytest.fixture(scope="module")
def guard8(src: str) -> str:
    """The Guard 8 block only, up to the config-edit helper that follows it."""
    start = src.index("# ── Guard 8")
    end = src.index("# ── Config edit helper", start)
    return src[start:end]


@pytest.fixture(scope="module")
def embedded_py(guard8: str) -> str:
    """The python heredoc inside Guard 8."""
    # NOTE the [^\n]* — the heredoc line carries `2>/dev/null || echo ...` after
    # the delimiter. A regex demanding a newline right after <<'SETTLEPY' matched
    # nothing, and the assert below is the only reason that surfaced as an error
    # instead of an empty string every downstream test would have passed against.
    m = re.search(r"<<'SETTLEPY'[^\n]*\n(.*?)\nSETTLEPY\n", guard8, re.S)
    assert m, "Guard 8 no longer contains a SETTLEPY heredoc"
    body = m.group(1)
    assert "daily_summaries" in body and len(body.splitlines()) > 5, (
        f"extracted heredoc looks wrong ({len(body.splitlines())} lines)")
    return body


# ─────────────────────────────── existence + placement ───────────────────────

class TestGuardExistsAndRunsFirst:
    def test_guard_8_exists(self, src: str):
        assert "# ── Guard 8" in src, "Guard 8 is gone — the settlement gap is reopened"

    def test_guard_runs_before_any_config_mutation(self, src: str):
        """A guard after the first set_key cannot prevent anything."""
        g8 = src.index("# ── Guard 8")
        first_mutation = min(
            i for i in (
                src.index('set_key "bl"'),
                src.index('set_key "G"'),
                src.index("systemctl restart hydra_variant"),
            )
        )
        assert g8 < first_mutation, (
            "Guard 8 runs AFTER the script has already started changing things")

    def test_guard_runs_after_the_flat_check(self, src: str):
        """Ordering is deliberate: cheap/local checks before the broker read is
        not the point here — Guard 8 is the LAST gate, so its abort message can
        say "Guard 7 saw a flat account", which is the confusing part."""
        assert src.index("# ── Guard 7") < src.index("# ── Guard 8")

    def test_guard_exits_without_touching_anything_when_pending(self, guard8: str):
        pending = guard8[guard8.index("        PENDING)"):guard8.index("        *)")]
        # A guard terminates EITHER with a bare `exit` or, since 2026-12-08, via
        # `check_or_exit "<label>"` — which exits identically in a real run and
        # only defers under --check (the read-only rehearsal). Both are
        # fail-closed; see tests/test_flip_g_check_mode_2026_12_08.py, which
        # EXECUTES the shim in both modes to prove it.
        assert re.search(r"\bexit 0\b|check_or_exit \"", pending), (
            f"the PENDING branch does not exit:\n{pending}")
        assert "set_key" not in pending and "systemctl" not in pending, (
            "the PENDING branch mutates state before exiting")

    def test_pending_message_says_nothing_has_changed(self, guard8: str):
        """Operator-facing: an abort that leaves no trace must SAY so, or the
        next step is someone hand-checking configs at 22:00."""
        assert "nothing has been changed" in guard8


# ─────────────────────────────── the right signal ────────────────────────────

class TestReadsTheRightSignal:
    def test_reads_daily_summaries_for_today_et(self, embedded_py: str):
        assert "daily_summaries" in embedded_py
        assert "WHERE date = ?" in embedded_py, (
            "the count is not scoped to a date — any historical row would pass")

    def test_today_is_computed_in_EASTERN_not_utc(self, guard8: str):
        """journalctl is UTC and ET is the trading day. A UTC date past 00:00 UTC
        (19:00 ET) is TOMORROW, so a UTC `date +%F` would demand a row that
        cannot exist yet and abort forever — in exactly the 21:45-22:37 ET
        window this guard is meant to allow."""
        assert "TZ=America/New_York date +%F" in guard8
        assert re.search(r"date -u\b", guard8) is None, (
            "Guard 8 computes the day in UTC — see CLAUDE.md on the db_backup "
            "timer, which shipped this exact defect")

    def test_opens_the_database_read_only(self, embedded_py: str):
        assert "mode=ro" in embedded_py, (
            "the guard could write to a live trading database")

    def test_probes_with_an_execute_because_connect_is_lazy(self, embedded_py: str):
        """sqlite3.connect returns a handle it has not proven usable; a WAL
        database whose -shm sidecar cannot be created fails on first execute.
        That is the 2026-11-16 gating-audit finding, which made 8 of 13 runs
        crash and read as P&L identity breaks."""
        tree = ast.parse(embedded_py)
        executes = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "execute"
        ]
        assert len(executes) >= 2, (
            "expected a probe execute plus the real query; found "
            f"{len(executes)} execute call(s)")
        probe = executes[0]
        assert probe.args and isinstance(probe.args[0], ast.Constant), (
            "the first execute is not a literal probe")
        assert "SELECT 1" in probe.args[0].value.upper(), (
            f"first execute is not a cheap probe: {probe.args[0].value!r}")


# ─────────────────────────────── fails closed ────────────────────────────────

class TestFailsClosed:
    def test_unreadable_db_aborts_rather_than_proceeding(self, guard8: str):
        catchall = guard8[guard8.index("        *)"):]
        # A guard terminates EITHER with a bare `exit` or, since 2026-12-08, via
        # `check_or_exit "<label>"` — which exits identically in a real run and
        # only defers under --check (the read-only rehearsal). Both are
        # fail-closed; see tests/test_flip_g_check_mode_2026_12_08.py, which
        # EXECUTES the shim in both modes to prove it.
        assert re.search(r"\bexit 0\b|check_or_exit \"", catchall), (
            f"the error branch does not exit:\n{catchall}")
        assert "SKIP" not in catchall.upper(), (
            "an unreadable database must not be reported as a skip — SKIP does "
            "not gate (the 2026-11-16 UNAUDITABLE lesson)")

    def test_a_python_crash_becomes_an_abort_not_an_empty_pass(self, guard8: str):
        """`|| echo "ERR:python"` is load-bearing: without it a crashed
        interpreter yields an EMPTY res, which matches no case arm cleanly."""
        assert 'echo "ERR:python"' in guard8

    def test_empty_result_is_not_treated_as_ok(self, guard8: str):
        """The case arms must not have a wildcard that swallows "" into OK."""
        arms = re.findall(r"^        (\S+)\)", guard8, re.M)
        assert arms[0] == "OK", f"first case arm is not the explicit OK: {arms}"
        assert arms[-1] == "*)" or arms[-1] == "*", (
            f"no catch-all arm — an unexpected value would fall through: {arms}")


# ───────────────────── SETTLE_IDS covers what the script restarts ────────────

class TestSettleIdsCoversEveryRestartedUnit:
    @staticmethod
    def _restarted(src: str) -> set:
        return set(re.findall(r"systemctl restart hydra_variant_(\w+)", src))

    @staticmethod
    def _settle_ids(src: str) -> set:
        m = re.search(r'^SETTLE_IDS="([^"]*)"', src, re.M)
        assert m, "SETTLE_IDS is gone"
        return set(m.group(1).split())

    def test_every_restarted_variant_is_settlement_checked(self, src: str):
        restarted = self._restarted(src)
        checked = self._settle_ids(src)
        assert restarted, "no restarts found — selector is broken, test is vacuous"
        missing = restarted - checked
        assert not missing, (
            f"flip_g_live.sh restarts {sorted(missing)} but Guard 8 does not check "
            f"them for settlement. Add them to SETTLE_IDS. This is the "
            f"'fleet list written against what existed then' defect — it has "
            f"shipped five times in this repo (ARGUS, the gating audit, the "
            f"emergency stop, the GCS backup, the runbook stop commands).")

    def test_the_selector_actually_matches_the_real_script(self, src: str):
        """Guards the guard: a regex that matched nothing would make the test
        above pass vacuously."""
        assert self._restarted(src) == {"bl", "g"}, (
            f"unexpected restart set {self._restarted(src)} — if the script "
            f"legitimately changed, update this expectation deliberately")

    def test_settle_ids_does_not_check_variants_it_need_not(self, src: str):
        """Not a correctness issue, but an over-broad list costs an abort on a
        variant this script never touches. Breadth is not free safety."""
        extra = self._settle_ids(src) - self._restarted(src)
        assert not extra, f"SETTLE_IDS checks un-restarted variants: {sorted(extra)}"


# ─────────────────── the embedded python actually works ──────────────────────

class TestEmbeddedPythonBehaviour:
    """Run the REAL embedded source against real sqlite files."""

    def _run(self, embedded_py: str, db_dir: Path, vid: str, day: str):
        # The embedded source hardcodes /opt/calypso; rewrite only that prefix.
        code = embedded_py.replace("/opt/calypso/data", str(db_dir))
        p = subprocess.run(
            [sys.executable, "-c", code, vid, day],
            capture_output=True, text=True, timeout=60,
        )
        return p.stdout.strip(), p.stderr

    @staticmethod
    def _make_db(db_dir: Path, vid: str, dates):
        d = db_dir / f"variant_{vid}"
        d.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(d / "backtesting.db")
        con.execute("CREATE TABLE daily_summaries (date TEXT PRIMARY KEY, net_pnl REAL, entries_placed INT)")
        for dt in dates:
            con.execute("INSERT INTO daily_summaries VALUES (?,?,?)", (dt, 0.0, 0))
        con.commit()
        con.close()
        return d

    def test_it_is_valid_python(self, embedded_py: str):
        ast.parse(embedded_py)

    def test_row_present_reports_OK(self, embedded_py: str, tmp_path: Path):
        self._make_db(tmp_path, "bl", ["2026-12-11"])
        out, err = self._run(embedded_py, tmp_path, "bl", "2026-12-11")
        assert out == "OK", f"out={out!r} err={err}"

    def test_row_absent_reports_PENDING(self, embedded_py: str, tmp_path: Path):
        self._make_db(tmp_path, "bl", ["2026-12-10"])
        out, err = self._run(embedded_py, tmp_path, "bl", "2026-12-11")
        assert out == "PENDING", f"out={out!r} err={err}"

    def test_a_zero_entry_day_still_reports_OK(self, embedded_py: str, tmp_path: Path):
        """The whole reason daily_summaries is the right signal: the row is
        written even when the bot placed nothing (verified on bl 2026-12-03).
        If this were keyed on trade_entries, a quiet day would read as pending
        and the flip could never run on one."""
        self._make_db(tmp_path, "bl", ["2026-12-11"])  # net_pnl 0.0, entries 0
        out, _ = self._run(embedded_py, tmp_path, "bl", "2026-12-11")
        assert out == "OK"

    def test_missing_database_reports_ERR(self, embedded_py: str, tmp_path: Path):
        out, err = self._run(embedded_py, tmp_path, "nope", "2026-12-11")
        assert out.startswith("ERR:"), f"out={out!r} err={err}"

    def test_corrupt_database_reports_ERR_not_PENDING(self, embedded_py: str, tmp_path: Path):
        """A corrupt DB must not look like "settlement pending" — it is a
        different problem needing a different response."""
        d = tmp_path / "variant_bad"
        d.mkdir(parents=True)
        (d / "backtesting.db").write_bytes(b"this is not a database" * 50)
        out, err = self._run(embedded_py, tmp_path, "bad", "2026-12-11")
        assert out.startswith("ERR:"), f"out={out!r} err={err}"
        assert out != "PENDING"

    def test_missing_table_reports_ERR_not_PENDING(self, embedded_py: str, tmp_path: Path):
        d = tmp_path / "variant_notable"
        d.mkdir(parents=True)
        con = sqlite3.connect(d / "backtesting.db")
        con.execute("CREATE TABLE other (x INT)")
        con.commit(); con.close()
        out, _ = self._run(embedded_py, tmp_path, "notable", "2026-12-11")
        assert out.startswith("ERR:")

    def test_it_never_writes_to_the_database(self, embedded_py: str, tmp_path: Path):
        d = self._make_db(tmp_path, "bl", ["2026-12-11"])
        db = d / "backtesting.db"
        before = db.read_bytes()
        self._run(embedded_py, tmp_path, "bl", "2026-12-11")
        assert db.read_bytes() == before, "the guard modified the database"


# ─────────────────────────────── script integrity ────────────────────────────

class TestScriptStillValid:
    def test_bash_syntax_is_valid(self):
        p = subprocess.run(["bash", "-n", str(FLIP)], capture_output=True, text=True)
        assert p.returncode == 0, p.stderr

    def test_the_rollback_script_does_not_need_this_guard(self):
        """Documented asymmetry, so nobody "fixes" the rollback to match.

        flip_g_rollback.sh exists to get OFF an undefined-risk live seat. Making
        it wait for settlement would mean refusing to disarm naked shorts
        because the books are not closed — the wrong trade-off in the one
        direction that reduces risk.
        """
        rb = (REPO / "scripts" / "flip_g_rollback.sh").read_text()
        assert "Guard 8" not in rb
        assert "daily_summaries" not in rb
