"""ARGUS was being KILLED mid-check, and nothing anywhere reported it.

THE DEFECT. ``argus.service`` is ``Type=oneshot`` with ``TimeoutStartSec=60``.
A run that crosses that is SIGTERMed, and a killed health check writes no
``health_log.jsonl`` line, no incident file and sends no alert -- it reports
nothing at all. The only trace was ``argus.service: Failed with result
'timeout'`` in the journal, and because the next tick normally succeeds,
``systemctl --failed`` is clean again within 15 minutes. So the fleet's health
monitor could be blind and look perfectly healthy.

THE MEASUREMENT that makes it a defect rather than a theory (2026-12-09, live
VM): 33 kills in the 10 days to 12-09 -- 1-2/day through 12-05, then 11 on
12-08 and 5 by midday 12-09 -- and **20 of the 33 landed in the UTC-14 hour,
the market open**, with all but one inside RTH. A clean run measured 24s
against the 60s budget; RTH contention (1.9 GB / 2 vCPU, ~1.1 GB parked in
swap, 30-51% iowait) pushed it over. The monitor was blind precisely when the
fleet was busiest, and this was five days before variant G takes the live seat
with undefined-risk naked shorts.

FOUR FIXES, each with its own class below:

1. A run marker that SURVIVES being killed, so the NEXT run reports the gap.
2. Check 8's ``gsutil`` probe -- the script's only network call, measured at
   2.1-2.5s and made ~96 times a day to answer a once-a-day question -- is
   memoized on SUCCESS only.
3. That probe is BOUNDED by ``timeout``, and a probe that is killed reports
   ``unchecked``: not ``ok`` (which would invent an all-clear) and not
   ``missing`` (which would invent an incident).
4. The run times itself and warns at half the budget -- the early signal that
   was missing, since a merely-slow run is invisible until the day it is killed.

HOW THIS IS TESTED. The script needs ``declare -A`` (bash 4+), and macOS ships
bash 3.2, so the whole-script tests SKIP locally and run in CI. They are not
the only coverage: the three new decision blocks are EXTRACTED FROM THE SCRIPT
ITSELF and executed, which runs the real code everywhere. That is deliberate
and it is yesterday's lesson applied -- ``bash -n`` accepted a line of bare
box-drawing characters that bash was executing, and 25 parse-only tests passed
against it. Nothing here asserts on source text where behaviour can be run.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

SCRIPT = ROOT / "services" / "argus" / "health_check.sh"
UNIT = ROOT / "deploy" / "argus.service"


def _src() -> str:
    return SCRIPT.read_text()


# ───────────────────────── block extraction + execution ─────────────────────

def _extract(start: str, end: str, *, include_end: bool = True) -> str:
    """A slice of the REAL script, so an edit to it reaches these tests."""
    s = _src()
    i = s.index(start)
    j = s.index(end, i)
    return s[i : j + (len(end) if include_end else 0)]


def marker_block() -> str:
    return _extract(
        "RUN_STARTED_EPOCH=$(date +%s)",
        'echo "${RUN_STARTED_EPOCH}" > "${RUN_MARKER}" 2>/dev/null || true',
    )


def check8_block() -> str:
    return _extract(
        'if [[ -z "${expected_date}" ]]; then',
        "\n# =====",
        include_end=False,
    )


def swap_block() -> str:
    return _extract(
        'swap_pct="N/A"',
        'echo "${_now_epoch} ${_pswpin} ${_pswpout}" > "${SWAP_PREV_FILE}"'
        ' 2>/dev/null || true\n    fi\nfi',
    )


def elapsed_block() -> str:
    return _extract(
        "ARGUS_RUN_ELAPSED_S=$(( $(date +%s) - RUN_STARTED_EPOCH ))",
        'treat this as the warning before blindness")\nfi',
    )


def run_block(block: str, prelude: str = "", epilogue: str = "", env=None):
    """Execute a real slice of the script and report what it decided."""
    script = textwrap.dedent(prelude) + "\n" + block + "\n" + textwrap.dedent(epilogue)
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=120, env=e
    )


# `set +u` first: bash 3.2 (macOS) errors on ${arr[@]} for an EMPTY array under
# `set -u`, which is a quirk of the harness, not of the code under test.
WARN_DUMP = '''
set +u
if [ ${#WARNINGS[@]} -gt 0 ]; then printf '%s\\n' "${WARNINGS[@]}"; fi
echo "STATUS=${backup_status:-<unset>}"
'''


# ───────────────────── 4. the budget, and its coupling ──────────────────────

class TestBudgetCoupling:
    """The script mirrors a number that lives in the unit file. Two files, one
    value -- which is exactly how db_backup.timer and Check 8's expected date
    drifted apart on 2026-12-03."""

    def _const(self, name: str) -> int:
        m = re.search(r"^%s=(\d+)\s*$" % name, _src(), re.M)
        assert m, f"{name} not found in health_check.sh"
        return int(m.group(1))

    def _unit_timeout(self) -> int:
        m = re.search(r"^TimeoutStartSec=(\d+)\s*$", UNIT.read_text(), re.M)
        assert m, "TimeoutStartSec not found in argus.service"
        return int(m.group(1))

    def test_the_script_budget_equals_the_unit_timeout(self):
        assert self._const("ARGUS_TIMEOUT_BUDGET_S") == self._unit_timeout()

    def test_the_unit_timeout_actually_went_up(self):
        """60s was the value being exceeded. Anything <= it reopens the defect."""
        assert self._unit_timeout() > 60

    def test_the_budget_stays_inside_the_timer_period(self):
        """ARGUS ticks every 15 min; a budget past that would let runs stack."""
        assert self._unit_timeout() < 15 * 60

    def test_the_warning_threshold_is_below_the_budget(self):
        """Otherwise the 'you are getting slow' warning can never be emitted --
        the run is killed first, which is the original blindness."""
        assert self._const("ARGUS_SLOW_RUN_WARN_S") < self._const("ARGUS_TIMEOUT_BUDGET_S")

    def test_the_warning_threshold_is_above_the_clean_baseline(self):
        """A clean run measured ~24s. Warning below that would fire always and
        mean nothing."""
        assert self._const("ARGUS_SLOW_RUN_WARN_S") > 24

    def test_the_network_probe_cannot_consume_the_warning_margin(self):
        assert self._const("BACKUP_PROBE_TIMEOUT_S") < self._const("ARGUS_SLOW_RUN_WARN_S")


# ───────────────── 1. the marker survives being killed ──────────────────────

class TestRunMarker:

    PRELUDE = '''
        set -u
        RUN_MARKER="{marker}"
        WARNINGS=()
    '''

    def test_a_clean_slate_produces_no_warning(self, tmp_path):
        r = run_block(
            marker_block(),
            self.PRELUDE.format(marker=tmp_path / "m"),
            WARN_DUMP,
        )
        assert r.returncode == 0, r.stderr
        assert "never completed" not in r.stdout

    def test_the_marker_is_written(self, tmp_path):
        m = tmp_path / "m"
        r = run_block(marker_block(), self.PRELUDE.format(marker=m), WARN_DUMP)
        assert r.returncode == 0, r.stderr
        assert m.exists()
        assert m.read_text().strip().isdigit()

    def test_a_leftover_marker_warns(self, tmp_path):
        m = tmp_path / "m"
        m.write_text(str(int(time.time()) - 17 * 60))
        r = run_block(marker_block(), self.PRELUDE.format(marker=m), WARN_DUMP)
        assert "never completed" in r.stdout, r.stdout

    def test_the_warning_says_UNKNOWN_not_healthy(self, tmp_path):
        """The whole point. A cycle that was killed is unexamined, and
        reporting an unexamined cycle as healthy is how this survived."""
        m = tmp_path / "m"
        m.write_text(str(int(time.time()) - 900))
        r = run_block(marker_block(), self.PRELUDE.format(marker=m), WARN_DUMP)
        assert "UNKNOWN" in r.stdout
        assert "not healthy" in r.stdout

    def test_the_warning_names_how_long_ago(self, tmp_path):
        m = tmp_path / "m"
        m.write_text(str(int(time.time()) - 20 * 60))
        r = run_block(marker_block(), self.PRELUDE.format(marker=m), WARN_DUMP)
        assert "20 min ago" in r.stdout, r.stdout

    def test_an_unreadable_marker_still_warns(self, tmp_path):
        """A corrupt marker must not silently mean 'all fine'."""
        m = tmp_path / "m"
        m.write_text("not-a-timestamp")
        r = run_block(marker_block(), self.PRELUDE.format(marker=m), WARN_DUMP)
        assert "never completed" in r.stdout
        assert "unreadable" in r.stdout

    def test_the_script_has_no_trap_that_would_erase_the_evidence(self):
        """This one IS a source assertion, because the property is the ABSENCE
        of a construct -- a trap on TERM/EXIT would delete the marker on the
        exact event it exists to record, and no run of the passing code can
        demonstrate that a future trap is missing."""
        traps = re.findall(r"^\s*trap\b.*$", _src(), re.M)
        offenders = [t for t in traps if re.search(r"\b(EXIT|TERM|SIGTERM|INT)\b", t)]
        assert not offenders, f"a trap would erase the kill evidence: {offenders}"

    def test_the_marker_is_removed_on_both_normal_exit_paths(self):
        """PASS and FAIL both complete normally, so neither may leave a marker
        that makes the NEXT run cry wolf."""
        s = _src()
        fail_tail = s[s.index('echo "ARGUS: FAIL') :]
        assert 'rm -f "${RUN_MARKER}"' in fail_tail
        pass_tail = s[s.index("echo \"ARGUS: PASS") :]
        # the PASS path removes it just before the echo
        assert s.count('rm -f "${RUN_MARKER}"') >= 2, (
            "both the FAIL and the PASS exit path must clear the marker"
        )


# ────────────── 2 + 3. the one network call: memo and bound ─────────────────

def _write_timeout_impl(path: Path) -> None:
    """A portable `timeout` in bash, under whatever name is asked for.

    Reproduces the only two behaviours the script reads: pass the command's own
    exit code through, and exit 124 when IT did the killing.
    """
    path.write_text(
        "#!/bin/bash\n"
        'dur="$1"; shift\n'
        '"$@" & cmd=$!\n'
        '( sleep "$dur"; kill -TERM $cmd 2>/dev/null ) & killer=$!\n'
        "wait $cmd; rc=$?\n"
        "kill $killer 2>/dev/null; wait $killer 2>/dev/null\n"
        "if [ $rc -ge 128 ]; then exit 124; fi\n"
        "exit $rc\n"
    )
    path.chmod(0o755)


def _install_timeout_shim(bindir: Path) -> None:
    """Provide `timeout` when the platform has none.

    macOS ships no `timeout` (coreutils calls it `gtimeout`), so without this
    the bounded-probe tests would exercise the script's unbounded FALLBACK
    branch instead of the branch that matters -- and a 60s stub would really
    sleep 60s. The shim reproduces the only two behaviours the script reads:
    pass the command's own exit code through, and exit 124 when IT did the
    killing.
    """
    if shutil.which("timeout") or shutil.which("gtimeout"):
        return
    _write_timeout_impl(bindir / "timeout")


class TestBackupProbe:

    PRELUDE = '''
        set -u
        PATH="{bindir}:$PATH"
        GCS_BACKUPS="gs://calypso-backups"
        BACKUP_PROBE_MEMO="{memo}"
        BACKUP_PROBE_TIMEOUT_S={probe_timeout}
        expected_date="{date}"
        backup_status="ok"
        WARNINGS=()
    '''

    @staticmethod
    def _stub(tmp_path, body: str) -> Path:
        d = tmp_path / "bin"
        d.mkdir(exist_ok=True)
        g = d / "gsutil"
        g.write_text("#!/bin/bash\n" + body)
        g.chmod(0o755)
        _install_timeout_shim(d)
        return d

    def _run(self, tmp_path, *, stub_body, date="20261208", probe_timeout=3, memo=None):
        bindir = self._stub(tmp_path, stub_body)
        memo = memo if memo is not None else (tmp_path / "memo")
        return run_block(
            check8_block(),
            self.PRELUDE.format(
                bindir=bindir, memo=memo, date=date, probe_timeout=probe_timeout
            ),
            WARN_DUMP,
        ), Path(memo), bindir

    # --- success is memoized ------------------------------------------------

    def test_a_present_object_reports_ok(self, tmp_path):
        r, memo, _ = self._run(
            tmp_path, stub_body='echo "$@" >> "%s"\nexit 0\n' % (tmp_path / "calls")
        )
        assert "STATUS=ok" in r.stdout, r.stdout + r.stderr

    def test_a_present_object_is_recorded_in_the_memo(self, tmp_path):
        r, memo, _ = self._run(tmp_path, stub_body="exit 0\n")
        assert memo.read_text().strip() == "20261208"

    def test_the_memo_skips_the_network_call_entirely(self, tmp_path):
        """The reduction: ~96 calls/day becomes 1. The stub FAILS the test if
        it is invoked, so this cannot pass by accident."""
        memo = tmp_path / "memo"
        memo.write_text("20261208\n")
        calls = tmp_path / "calls"
        r, _, _ = self._run(
            tmp_path,
            stub_body='echo called >> "%s"\nexit 0\n' % calls,
            memo=memo,
        )
        assert "STATUS=ok" in r.stdout
        assert not calls.exists(), "gsutil was invoked despite a valid memo"

    def test_a_memo_for_another_date_is_not_trusted(self, tmp_path):
        """The memo self-invalidates at the ET day roll-over, which is the only
        thing that keeps it from going permanently stale."""
        memo = tmp_path / "memo"
        memo.write_text("20261101\n")
        calls = tmp_path / "calls"
        r, _, _ = self._run(
            tmp_path, stub_body='echo called >> "%s"\nexit 0\n' % calls, memo=memo
        )
        assert calls.exists(), "a memo for a different date must trigger a real probe"

    # --- failure is NOT memoized -------------------------------------------

    def test_a_missing_object_reports_missing_and_warns(self, tmp_path):
        r, memo, _ = self._run(tmp_path, stub_body="exit 1\n")
        assert "STATUS=missing" in r.stdout
        assert "GCS backup missing" in r.stdout

    def test_a_missing_object_is_never_memoized(self, tmp_path):
        """Memoizing a failure would silence the alarm until midnight AND stop
        it clearing by itself once the backup appears."""
        r, memo, _ = self._run(tmp_path, stub_body="exit 1\n")
        assert not memo.exists() or memo.read_text().strip() != "20261208"

    # --- a killed probe has learned NOTHING --------------------------------

    def test_a_hanging_probe_is_bounded(self, tmp_path):
        t0 = time.time()
        r, _, _ = self._run(tmp_path, stub_body="sleep 60\n", probe_timeout=2)
        assert time.time() - t0 < 30, "the probe was not bounded by timeout"

    def test_a_hanging_probe_reports_unchecked(self, tmp_path):
        r, _, _ = self._run(tmp_path, stub_body="sleep 60\n", probe_timeout=2)
        assert "STATUS=unchecked" in r.stdout, r.stdout

    def test_a_hanging_probe_is_not_reported_as_missing(self, tmp_path):
        """It would invent an incident: paging someone about a backup that is
        probably sitting in the bucket."""
        r, _, _ = self._run(tmp_path, stub_body="sleep 60\n", probe_timeout=2)
        assert "STATUS=missing" not in r.stdout
        assert "GCS backup missing" not in r.stdout

    def test_a_hanging_probe_is_not_reported_as_ok(self, tmp_path):
        """And it must not invent an all-clear either -- the FEED_DELAYED rule:
        a zero nobody measured is not a healthy zero."""
        r, _, _ = self._run(tmp_path, stub_body="sleep 60\n", probe_timeout=2)
        assert "STATUS=ok" not in r.stdout

    def test_the_unchecked_warning_states_both_unknowns(self, tmp_path):
        r, _, _ = self._run(tmp_path, stub_body="sleep 60\n", probe_timeout=2)
        assert "NOT known missing" in r.stdout
        assert "NOT known present" in r.stdout

    def test_a_timed_out_probe_is_not_memoized(self, tmp_path):
        r, memo, _ = self._run(tmp_path, stub_body="sleep 60\n", probe_timeout=2)
        assert not memo.exists(), "an unchecked probe must not record success"

    # --- environments without gsutil ---------------------------------------

    def test_a_missing_gsutil_is_not_a_failure(self, tmp_path):
        """Dev machines have no gsutil; that must not read as a bad backup."""
        bindir = tmp_path / "empty"
        bindir.mkdir()
        _install_timeout_shim(bindir)
        r = run_block(
            check8_block(),
            '''
            set -u
            PATH="%s"
            GCS_BACKUPS="gs://calypso-backups"
            BACKUP_PROBE_MEMO="%s"
            BACKUP_PROBE_TIMEOUT_S=3
            expected_date="20261208"
            backup_status="ok"
            WARNINGS=()
            ''' % (bindir, tmp_path / "memo"),
            WARN_DUMP,
        )
        assert "STATUS=no_gsutil" in r.stdout, r.stdout + r.stderr

    def test_a_missing_timeout_binary_does_not_fabricate_a_missing_backup(self, tmp_path):
        """FOUND BY THIS SUITE, 2026-12-09.

        The first version of the fix ran `timeout ... gsutil ...` with no
        fallback. On a platform without `timeout` the whole pipeline exits 127,
        which is neither 0 nor 124 -- so it landed in the `missing` branch and
        the script reported a backup incident caused entirely by an absent
        TOOL. A monitor must not invent an incident out of its own missing
        dependency.
        """
        bindir = tmp_path / "bare"
        bindir.mkdir()
        g = bindir / "gsutil"
        g.write_text("#!/bin/bash\nexit 0\n")
        g.chmod(0o755)
        # `cat` is the only external the memo branch needs; everything else the
        # block uses is a bash builtin. Deliberately NO timeout/gtimeout here.
        (bindir / "cat").symlink_to(shutil.which("cat"))
        r = run_block(
            check8_block(),
            '''
            set -u
            PATH="%s"
            GCS_BACKUPS="gs://calypso-backups"
            BACKUP_PROBE_MEMO="%s"
            BACKUP_PROBE_TIMEOUT_S=3
            expected_date="20261208"
            backup_status="ok"
            WARNINGS=()
            ''' % (bindir, tmp_path / "memo"),
            WARN_DUMP,
        )
        assert "STATUS=ok" in r.stdout, r.stdout + r.stderr
        assert "missing" not in r.stdout

    def test_gtimeout_is_accepted_as_the_bound(self, tmp_path):
        """macOS coreutils installs it under that name; the script must use it
        rather than silently falling back to an unbounded probe.

        The first version of this test tried to BORROW the platform's real
        `timeout` binary and `read_text()` it into a shim -- which works on
        macOS (where there is none, so the bash shim was used) and fails on
        Linux (where it read an ELF binary as text). CI caught it. A portable
        bash implementation under both names is the whole point of the shim.
        """
        bindir = tmp_path / "gt"
        bindir.mkdir()
        g = bindir / "gsutil"
        g.write_text("#!/bin/bash\nsleep 60\n")
        g.chmod(0o755)
        (bindir / "cat").symlink_to(shutil.which("cat"))
        # Write the bash implementation as `gtimeout`, and DELIBERATELY provide
        # no `timeout`, so only the gtimeout branch can bound this probe.
        _write_timeout_impl(bindir / "gtimeout")
        t0 = time.time()
        r = run_block(
            check8_block(),
            '''
            set -u
            PATH="%s"
            GCS_BACKUPS="gs://calypso-backups"
            BACKUP_PROBE_MEMO="%s"
            BACKUP_PROBE_TIMEOUT_S=2
            expected_date="20261208"
            backup_status="ok"
            WARNINGS=()
            ''' % (bindir, tmp_path / "memo"),
            WARN_DUMP,
        )
        assert time.time() - t0 < 30, "gtimeout was not used as the bound"
        assert "STATUS=unchecked" in r.stdout, r.stdout + r.stderr

    def test_an_empty_expected_date_probes_nothing(self, tmp_path):
        calls = tmp_path / "calls"
        r, _, _ = self._run(
            tmp_path, stub_body='echo called >> "%s"\nexit 0\n' % calls, date=""
        )
        assert not calls.exists()
        assert "STATUS=ok" in r.stdout


# ──────────────────── 4. the run times itself ───────────────────────────────

class TestSlowRunWarning:

    def _run_with(self, threshold: int, elapsed_ago: int):
        return run_block(
            elapsed_block(),
            f'''
            set -u
            ARGUS_SLOW_RUN_WARN_S={threshold}
            ARGUS_TIMEOUT_BUDGET_S=180
            RUN_STARTED_EPOCH=$(( $(date +%s) - {elapsed_ago} ))
            WARNINGS=()
            ''',
            WARN_DUMP,
        )

    def test_a_fast_run_says_nothing(self):
        r = self._run_with(threshold=90, elapsed_ago=5)
        assert "budget" not in r.stdout, r.stdout

    def test_a_slow_run_warns(self):
        r = self._run_with(threshold=90, elapsed_ago=120)
        assert "120s of its 180s budget" in r.stdout, r.stdout

    def test_the_warning_names_the_consequence(self):
        """'Slow' on its own is a shrug. The operator needs to know that the
        next step is a run that reports nothing."""
        r = self._run_with(threshold=90, elapsed_ago=120)
        assert "KILLED" in r.stdout
        assert "reports nothing" in r.stdout

    def test_exactly_at_the_threshold_warns(self):
        r = self._run_with(threshold=90, elapsed_ago=90)
        assert "budget" in r.stdout

    def test_the_elapsed_time_reaches_the_health_log(self):
        """So the degradation is a time SERIES, not one warning you had to be
        watching for."""
        s = _src()
        i = s.index('{"timestamp":"${TIMESTAMP}"')
        line = s[i : s.index("\n", i)]
        assert '"run_elapsed_s":${ARGUS_RUN_ELAPSED_S}' in line
        assert '"run_budget_s":${ARGUS_TIMEOUT_BUDGET_S}' in line

    def test_elapsed_is_computed_before_the_warning_count_is_frozen(self):
        """A warning appended after the JSON is built is a warning nobody
        counts."""
        s = _src()
        assert s.index("ARGUS_RUN_ELAPSED_S=$((") < s.index('overall="PASS"')
        assert s.index('overall="PASS"') < s.index('{"timestamp":"${TIMESTAMP}"')


# ─────────── swap: the health monitor could not see it at all ──────────────

class TestSwapInstrument:
    """ARGUS's memory check reads `free`'s Mem: row only, so swap was invisible.

    That is not cosmetic: the kernel evicts cold pages precisely IN ORDER to
    keep RAM available, so a filling swap makes the RAM figure look BETTER.
    Measured 2026-12-09: 1,128 MB of 2,047 MB swap in use, 94 MB of it the
    live paper seat's, while ARGUS reported memory ok.

    The matching measurement is why there is no threshold on swap USAGE: the
    live seat was not stalling (RTH heartbeat mean 27.3s against an expected
    25s; variant G, the incoming seat, mean 12.9s with zero gaps over 60s).
    Parked pages cost nothing, so only ACTIVE paging warns.
    """

    PRELUDE = (
        "\nset +u\n"
        'PATH="{bindir}:$PATH"\n'
        'VMSTAT_FILE="{vmstat}"\n'
        'SWAP_PREV_FILE="{prev}"\n'
        "SWAP_THRASH_PAGES_PER_S={thresh}\n"
        'memory_status="ok"\n'
        "WARNINGS=()\n"
    )

    EPILOGUE = (
        "\nset +u\n"
        "if [ ${#WARNINGS[@]} -gt 0 ]; then printf '%s\\n' \"${WARNINGS[@]}\"; fi\n"
        'echo "SWAP_PCT=${swap_pct}"\n'
        'echo "IN_PPS=${swap_in_pps}"\n'
        'echo "OUT_PPS=${swap_out_pps}"\n'
        'echo "MEM_STATUS=${memory_status}"\n'
    )

    @staticmethod
    def _freeze_clock(bindir, epoch: int) -> None:
        """Stub `date` so `_now_epoch` is deterministic.

        WHY THIS EXISTS: the first version of the same-second test set the
        previous timestamp to `int(time.time())` and trusted the block to run
        inside the same second. It usually did not -- the clock ticked, dt
        became 1, and the division-by-zero path was never executed. The
        mutation sweep caught it: removing the dt guard left all 52 tests
        green. A timing-dependent test of a timing guard is no test at all.
        """
        d = bindir / "date"
        # No %-formatting here: the stub's own text contains "+%s", which
        # python would read as a format spec (it did, first time round).
        d.write_text(
            "#!/bin/bash\n"
            "# Only the seconds-epoch form is stubbed; every other invocation\n"
            "# delegates to the real binary.\n"
            'if [ "$1" = "+' + "%s" + '" ]; then echo ' + str(epoch) + '; exit 0; fi\n'
            'exec /bin/date "$@"\n'
        )
        d.chmod(0o755)

    @staticmethod
    def _free_stub(tmp_path, swap_total=2097148, swap_used=1155492):
        d = tmp_path / "bin"
        d.mkdir(exist_ok=True)
        f = d / "free"
        f.write_text(
            "#!/bin/bash\n"
            "echo '              total        used        free'\n"
            "echo 'Mem:        1986416      766000      800000'\n"
            "echo 'Swap:       %d     %d      941656'\n" % (swap_total, swap_used)
        )
        f.chmod(0o755)
        return d

    def _vmstat(self, tmp_path, pswpin, pswpout, name="vmstat"):
        p = tmp_path / name
        p.write_text(
            "nr_free_pages 200000\npswpin %d\npswpout %d\npgfault 9\n"
            % (pswpin, pswpout)
        )
        return p

    def _run(self, tmp_path, *, pswpin, pswpout, prev=None, thresh=100,
             vmstat=None, swap_total=2097148, swap_used=1155492, freeze_at=None):
        bindir = self._free_stub(tmp_path, swap_total, swap_used)
        if freeze_at is not None:
            self._freeze_clock(bindir, freeze_at)
        v = vmstat if vmstat is not None else self._vmstat(tmp_path, pswpin, pswpout)
        prevf = tmp_path / "prev"
        if prev is not None:
            prevf.write_text(prev)
        return run_block(
            swap_block(),
            self.PRELUDE.format(bindir=bindir, vmstat=v, prev=prevf, thresh=thresh),
            self.EPILOGUE,
        ), prevf

    def test_swap_usage_is_recorded(self, tmp_path):
        r, _ = self._run(tmp_path, pswpin=1000, pswpout=2000)
        assert "SWAP_PCT=55" in r.stdout, r.stdout + r.stderr

    def test_the_first_run_has_no_rate_but_stores_the_counters(self, tmp_path):
        """A rate needs two samples; the first run must not invent one."""
        r, prevf = self._run(tmp_path, pswpin=1000, pswpout=2000)
        assert "IN_PPS=N/A" in r.stdout
        assert prevf.read_text().split()[1:] == ["1000", "2000"]

    def test_the_rate_is_computed_between_runs(self, tmp_path):
        """600 pages in over 60s = 10/s; 1100 out = 18/s (integer division).

        Clock FROZEN. With the real clock this asserted 10 and got 9: the block
        runs a second or so after the fixture writes the previous timestamp, so
        dt was 61, not 60. Same flaw as the same-second test below -- an
        arithmetic assertion must not depend on how fast the test machine is.
        """
        FIXED = 1796840000
        prev = "%d 400 900\n" % (FIXED - 60)
        r, _ = self._run(
            tmp_path, pswpin=1000, pswpout=2000, prev=prev, freeze_at=FIXED
        )
        assert "IN_PPS=10" in r.stdout, r.stdout
        assert "OUT_PPS=18" in r.stdout, r.stdout

    def test_parked_swap_does_not_warn(self, tmp_path):
        """THE DESIGN DECISION. 55% of swap used with a zero paging rate is the
        measured production state and costs nothing. Warning on it would be an
        alert that says the system is working."""
        prev = "%d 1000 2000\n" % (int(time.time()) - 900)
        r, _ = self._run(tmp_path, pswpin=1000, pswpout=2000, prev=prev)
        assert "IN_PPS=0" in r.stdout
        assert "MEM_STATUS=ok" in r.stdout
        assert "thrash" not in r.stdout

    def test_active_thrash_warns(self, tmp_path):
        prev = "%d 0 0\n" % (int(time.time()) - 60)
        r, _ = self._run(tmp_path, pswpin=60000, pswpout=0, prev=prev, thresh=100)
        assert "ACTIVE swap thrash" in r.stdout, r.stdout
        assert "MEM_STATUS=warning" in r.stdout

    def test_the_thrash_warning_names_the_consequence(self, tmp_path):
        """Not 'swap is high' -- what it costs: latency where latency is the
        hazard."""
        prev = "%d 0 0\n" % (int(time.time()) - 60)
        r, _ = self._run(tmp_path, pswpin=60000, pswpout=0, prev=prev)
        assert "stop monitor" in r.stdout

    def test_a_counter_that_went_backwards_is_not_a_rate(self, tmp_path):
        """Cumulative counters reset on reboot. A naive subtraction there gives
        a negative or an enormous number and would fire a false thrash alarm."""
        prev = "%d 999999 999999\n" % (int(time.time()) - 60)
        r, _ = self._run(tmp_path, pswpin=10, pswpout=10, prev=prev)
        assert "IN_PPS=N/A" in r.stdout, r.stdout
        assert "thrash" not in r.stdout

    def test_a_corrupt_previous_file_is_ignored(self, tmp_path):
        r, _ = self._run(tmp_path, pswpin=1000, pswpout=2000, prev="garbage\n")
        assert "IN_PPS=N/A" in r.stdout
        assert "thrash" not in r.stdout

    def test_a_same_second_rerun_does_not_divide_by_zero(self, tmp_path):
        """Two runs inside the same second make dt=0 -> a bash arithmetic fault.

        The clock is FROZEN here. See _freeze_clock: the version of this test
        that used the real clock passed against a mutant with the dt guard
        removed, because the second had ticked over by the time the block ran.
        """
        FIXED = 1796840000
        prev = "%d 400 900\n" % FIXED
        r, _ = self._run(
            tmp_path, pswpin=1000, pswpout=2000, prev=prev, freeze_at=FIXED
        )
        combined = (r.stdout + r.stderr).lower()
        assert "division by 0" not in combined, combined
        assert "IN_PPS=N/A" in r.stdout, r.stdout
        assert "thrash" not in r.stdout

    def test_a_previous_timestamp_in_the_FUTURE_is_not_a_rate(self, tmp_path):
        """NTP steps the clock backwards; the stored epoch is then ahead of now.

        A naive subtraction gives a negative dt and integer division then
        yields a plausible-looking rate (600 / -3600 == 0) -- a fabricated
        measurement rather than an error, which is the worse failure.
        """
        FIXED = 1796840000
        prev = "%d 400 900\n" % (FIXED + 3600)
        r, _ = self._run(
            tmp_path, pswpin=1000, pswpout=2000, prev=prev, freeze_at=FIXED
        )
        assert "IN_PPS=N/A" in r.stdout, r.stdout
        assert "thrash" not in r.stdout

    def test_the_frozen_clock_fixture_actually_freezes(self, tmp_path):
        """A control on the fixture: if the `date` stub stopped taking effect,
        both tests above would silently go back to being timing-dependent."""
        FIXED = 1796840000
        prev = "%d 400 900\n" % (FIXED - 60)
        r, _ = self._run(
            tmp_path, pswpin=1000, pswpout=2000, prev=prev, freeze_at=FIXED
        )
        # 600 pages / 60s == 10/s, computable only if `date` returned FIXED
        assert "IN_PPS=10" in r.stdout, r.stdout

    def test_no_vmstat_is_not_a_failure(self, tmp_path):
        """macOS has no /proc. Absence must read as unknown, not as a problem."""
        r, _ = self._run(
            tmp_path, pswpin=0, pswpout=0, vmstat=tmp_path / "does_not_exist"
        )
        assert "SWAP_PCT=N/A" in r.stdout
        assert "MEM_STATUS=ok" in r.stdout

    def test_a_machine_with_no_swap_reports_zero_not_an_error(self, tmp_path):
        r, _ = self._run(tmp_path, pswpin=1000, pswpout=2000, swap_total=0, swap_used=0)
        assert "SWAP_PCT=0" in r.stdout, r.stdout + r.stderr

    def test_the_swap_fields_reach_the_health_log(self):
        s = _src()
        i = s.index('{"timestamp":"${TIMESTAMP}"')
        line = s[i : s.index("\n", i)]
        for f in ("swap_pct", "swap_in_pps", "swap_out_pps"):
            assert '"%s":"${%s}"' % (f, f) in line, "%s missing from health log" % f

    def test_the_ram_check_alone_could_not_have_seen_this(self):
        """A control on the PREMISE: ARGUS's pre-existing check reads Mem:, and
        the production figures that hid the problem pass it comfortably."""
        mem_total, mem_used = 1986416, 766000
        assert round(mem_used / mem_total * 100) == 39
        warn = int(re.search(r"^MEMORY_WARN_PCT=(\d+)", _src(), re.M).group(1))
        assert 39 < warn, "the RAM check would have fired, so swap was not blind"


# ────── every state file the script writes must be inside the sandbox ──────

class TestEveryWriteTargetIsGranted:
    """DERIVED from the script, not listed by hand.

    `tests/test_argus_state_is_writable_2026_11_23.py` pins ONE path --
    notify.py's `argus_alert_state.json` -- because that was the file that had
    silently failed. This fix adds THREE more state files, and a hand-listed
    test would not have covered any of them. That is the defect class this repo
    has now recorded six times: a list written against what existed when the
    line was authored (the emergency stop missing D/E/F/G, the GCS backup
    covering a shadow instead of the seat, the gating audit missing the live
    seat, eight runbook commands naming a retired seat, ARGUS's own VARIANT_IDS
    missing `bl` and `h`).

    So this test EXTRACTS every `${CALYPSO_DIR}/...` write target from the
    script and checks each one against the unit's grants. A future state file
    fails this test until argus.service is updated to allow it.
    """

    @staticmethod
    def _unit_paths(key: str) -> list[str]:
        out: list[str] = []
        for line in UNIT.read_text().splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip() == key:
                out.extend(p for p in v.split() if p.startswith("/"))
        return out

    def _write_targets(self) -> list[str]:
        """Shell variables assigned a ${CALYPSO_DIR}-rooted path that the script
        then REDIRECTS INTO (`> "${VAR}"`) or appends to (`>> "${VAR}"`)."""
        s = _src()
        assigned = dict(
            re.findall(r'^([A-Z_]+)="\$\{CALYPSO_DIR\}(/[^"]*)"', s, re.M)
        )
        written = set(re.findall(r'>>?\s*"\$\{([A-Z_]+)\}"', s))
        # the incident file is built from INCIDENT_DIR at write time
        written |= {"INCIDENT_DIR"} if "INCIDENT_DIR" in assigned else set()
        return sorted(
            "/opt/calypso" + assigned[v] for v in written if v in assigned
        )

    def test_the_extraction_found_the_new_state_files(self):
        """A control on the test itself: if the regex stops matching, the
        checks below pass vacuously."""
        targets = self._write_targets()
        for expected in (
            "/opt/calypso/intel/argus/run_in_progress",
            "/opt/calypso/intel/argus/backup_verified_date",
            "/opt/calypso/intel/argus/vmstat_swap_prev",
            "/opt/calypso/intel/argus/health_log.jsonl",
        ):
            assert expected in targets, f"{expected} not extracted; got {targets}"

    def test_every_write_target_is_under_a_ReadWritePaths_grant(self):
        granted = self._unit_paths("ReadWritePaths")
        assert granted, "the unit grants nothing writable"
        for t in self._write_targets():
            assert any(t.startswith(g.rstrip("/") + "/") for g in granted), (
                f"{t} is written by the script but is not under any "
                f"ReadWritePaths= {granted} — under ProtectSystem=strict that "
                f"write fails with EROFS, and ARGUS swallows it (fail-open), "
                f"so the feature would be silently inert. This is exactly how "
                f"the alert dedup never worked for months."
            )

    def test_no_write_target_is_under_a_ReadOnlyPaths_entry(self):
        ro = self._unit_paths("ReadOnlyPaths")
        for t in self._write_targets():
            bad = [r for r in ro if t.startswith(r.rstrip("/") + "/")]
            assert not bad, f"{t} is written but sits under ReadOnlyPaths {bad}"

    def test_the_data_dir_is_still_read_only(self):
        """The wrong fix for all of the above is granting `data/`. A health
        checker must not have write access to the trading data directory."""
        rw = self._unit_paths("ReadWritePaths")
        assert not any(r.rstrip("/") == "/opt/calypso/data" for r in rw), (
            "data/ became writable for ARGUS — that is the fix this repo "
            "explicitly rejected on 2026-11-23"
        )

    def test_CONTROL_a_state_file_in_data_would_be_rejected(self):
        """Reproduces the 2026-11-23 defect against the CURRENT unit."""
        bad = "/opt/calypso/data/some_new_state.json"
        granted = self._unit_paths("ReadWritePaths")
        ro = self._unit_paths("ReadOnlyPaths")
        assert not any(bad.startswith(g.rstrip("/") + "/") for g in granted)
        assert any(bad.startswith(r.rstrip("/") + "/") for r in ro)

    def test_the_sandbox_does_not_hide_proc(self):
        """The swap check reads /proc/vmstat. `ProcSubset=pid` or
        `ProtectProc=` would hide it and the check would silently never run --
        reporting N/A forever, which looks identical to a machine without swap.
        """
        text = UNIT.read_text()
        for directive in ("ProcSubset=", "ProtectProc="):
            offenders = [
                l for l in text.splitlines()
                if l.strip().startswith(directive)
                and not l.strip().startswith("#")
            ]
            assert not offenders, (
                f"{directive} would hide /proc/vmstat from the swap check: "
                f"{offenders}"
            )


# ───────────────────────────── CONTROLS ─────────────────────────────────────

class TestControls:
    """Each reproduces the pre-fix behaviour, so nothing above can pass
    vacuously."""

    def test_the_old_unconditional_probe_called_gsutil_every_single_run(self, tmp_path):
        """The pre-fix Check 8, verbatim, executed twice: two network calls for
        a fact that changes once a day."""
        bindir = tmp_path / "bin"
        bindir.mkdir()
        calls = tmp_path / "calls"
        g = bindir / "gsutil"
        g.write_text('#!/bin/bash\necho called >> "%s"\nexit 0\n' % calls)
        g.chmod(0o755)
        old_block = '''
if [[ -n "${expected_date}" ]] && command -v gsutil >/dev/null 2>&1; then
    if gsutil -q stat "${GCS_BACKUPS}/hydra_state_${expected_date}.json" 2>/dev/null; then
        backup_status="ok"
    else
        backup_status="missing"
    fi
fi
'''
        prelude = '''
            set -u
            PATH="%s:$PATH"
            GCS_BACKUPS="gs://x"
            expected_date="20261208"
            backup_status="ok"
        ''' % bindir
        for _ in range(2):
            run_block(old_block, prelude)
        assert calls.read_text().count("called") == 2
        # ...and the new one, with a memo in place, makes ZERO.
        memo = tmp_path / "memo"
        memo.write_text("20261208\n")
        calls.unlink()
        for _ in range(2):
            run_block(
                check8_block(),
                '''
                set -u
                PATH="%s:$PATH"
                GCS_BACKUPS="gs://x"
                BACKUP_PROBE_MEMO="%s"
                BACKUP_PROBE_TIMEOUT_S=3
                expected_date="20261208"
                backup_status="ok"
                WARNINGS=()
                ''' % (bindir, memo),
            )
        assert not calls.exists()

    def test_the_old_probe_was_unbounded(self, tmp_path):
        """Without `timeout`, a hung gsutil runs as long as it likes -- which is
        how a 24s script got killed at 60s."""
        bindir = tmp_path / "bin"
        bindir.mkdir()
        g = bindir / "gsutil"
        g.write_text("#!/bin/bash\nsleep 8\nexit 0\n")
        g.chmod(0o755)
        t0 = time.time()
        run_block(
            'gsutil -q stat "gs://x/y" 2>/dev/null; echo rc=$?',
            'set -u\nPATH="%s:$PATH"' % bindir,
        )
        unbounded = time.time() - t0
        assert unbounded >= 7, "the control did not actually hang"

        # the new block bounds the same stub
        t0 = time.time()
        run_block(
            check8_block(),
            '''
            set -u
            PATH="%s:$PATH"
            GCS_BACKUPS="gs://x"
            BACKUP_PROBE_MEMO="%s"
            BACKUP_PROBE_TIMEOUT_S=2
            expected_date="20261208"
            backup_status="ok"
            WARNINGS=()
            ''' % (bindir, tmp_path / "memo"),
        )
        assert time.time() - t0 < unbounded

    def test_a_60_second_budget_would_reopen_the_defect(self):
        """Stated as an executable fact: 24s baseline x the observed RTH
        slowdown exceeds 60s, which is why the unit value had to move."""
        m = re.search(r"^TimeoutStartSec=(\d+)", UNIT.read_text(), re.M)
        assert int(m.group(1)) >= 24 * 3


# ──────────────── whole-script execution (CI; needs bash 4+) ────────────────

def _modern_bash() -> str | None:
    for cand in ("/opt/homebrew/bin/bash", "/usr/local/bin/bash", shutil.which("bash")):
        if not cand:
            continue
        try:
            out = subprocess.run([cand, "--version"], capture_output=True, text=True).stdout
        except OSError:
            continue
        m = re.search(r"version (\d+)\.", out)
        if m and int(m.group(1)) >= 4:
            return cand
    return None


@pytest.mark.skipif(
    _modern_bash() is None,
    reason="health_check.sh needs bash 4+ (declare -A); macOS ships 3.2",
)
class TestWholeScript:
    """The strongest coverage available: run the real script end to end."""

    def _tree(self, tmp_path):
        root = tmp_path / "calypso"
        for d in ("intel/argus", "data", "logs/hydra", "bots/hydra/config", ".venv/bin"):
            (root / d).mkdir(parents=True, exist_ok=True)
        (root / ".venv/bin/python").symlink_to(sys.executable)
        (root / "data/hydra_state.json").write_text("{}")
        bindir = tmp_path / "bin"
        bindir.mkdir(exist_ok=True)
        for name, body in (
            ("systemctl", "echo active\nexit 0\n"),
            ("journalctl", "exit 0\n"),
            ("gsutil", 'echo called >> "$GSUTIL_CALLS"\nexit 0\n'),
        ):
            p = bindir / name
            p.write_text("#!/bin/bash\n" + body)
            p.chmod(0o755)
        _install_timeout_shim(bindir)
        return root, bindir

    def _run(self, tmp_path, root, bindir):
        env = dict(os.environ)
        env.update(
            CALYPSO_DIR=str(root),
            PATH=f"{bindir}:{env['PATH']}",
            GSUTIL_CALLS=str(tmp_path / "calls"),
        )
        return subprocess.run(
            [_modern_bash(), str(SCRIPT)],
            capture_output=True, text=True, timeout=300, env=env,
        )

    def test_it_completes_and_clears_its_marker(self, tmp_path):
        root, bindir = self._tree(tmp_path)
        r = self._run(tmp_path, root, bindir)
        assert r.returncode in (0, 1), r.stdout + r.stderr
        assert not (root / "intel/argus/run_in_progress").exists(), (
            "a completed run left its marker, so the next run will cry wolf"
        )

    def test_no_stray_shell_errors(self, tmp_path):
        """Yesterday a line of bare box-drawing characters was being EXECUTED
        in a sibling script and `bash -n` accepted it. Only running catches it."""
        root, bindir = self._tree(tmp_path)
        r = self._run(tmp_path, root, bindir)
        for bad in ("command not found", "unbound variable", "syntax error"):
            assert bad not in r.stderr, r.stderr

    def test_the_health_log_carries_the_elapsed_fields(self, tmp_path):
        root, bindir = self._tree(tmp_path)
        self._run(tmp_path, root, bindir)
        import json
        line = (root / "intel/argus/health_log.jsonl").read_text().strip().splitlines()[-1]
        rec = json.loads(line)
        assert isinstance(rec["run_elapsed_s"], int)
        assert rec["run_budget_s"] == 180

    def test_a_second_run_makes_no_network_call(self, tmp_path):
        root, bindir = self._tree(tmp_path)
        self._run(tmp_path, root, bindir)
        calls = tmp_path / "calls"
        first = calls.read_text().count("called") if calls.exists() else 0
        self._run(tmp_path, root, bindir)
        second = calls.read_text().count("called") if calls.exists() else 0
        assert second == first, (
            f"the second run re-probed GCS ({first} -> {second}); the memo did not hold"
        )

    def test_a_killed_run_is_reported_by_the_next_one(self, tmp_path):
        """End to end: SIGTERM mid-run, exactly as systemd does at the budget,
        then assert the NEXT run says that cycle is unknown."""
        root, bindir = self._tree(tmp_path)
        slow = bindir / "systemctl"
        slow.write_text("#!/bin/bash\nsleep 30\necho active\n")
        slow.chmod(0o755)
        env = dict(os.environ)
        env.update(
            CALYPSO_DIR=str(root),
            PATH=f"{bindir}:{env['PATH']}",
            GSUTIL_CALLS=str(tmp_path / "calls"),
        )
        p = subprocess.Popen(
            [_modern_bash(), str(SCRIPT)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        time.sleep(3)
        p.terminate()
        p.wait(timeout=30)
        assert (root / "intel/argus/run_in_progress").exists(), (
            "SIGTERM erased the marker -- the kill evidence must survive"
        )
        fast = bindir / "systemctl"
        fast.write_text("#!/bin/bash\necho active\nexit 0\n")
        fast.chmod(0o755)
        r = self._run(tmp_path, root, bindir)
        assert "never completed" in (r.stdout + r.stderr), r.stdout
