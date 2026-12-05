"""Three self-reporting defects: a false alarm, a daily false notification,
and an ERROR line that asserted the opposite of what the module knows.

None of the three touched trading or money. All three degraded the operator's
ability to tell a real fault from a routine one, which is the failure mode this
repo has recorded most often.

1. ``LEG-FATE MISMATCH`` (bots/hydra/strategy.py) fired at ERROR saying "a
   non-empty set here is a real booking error, not noise" on both days it ever
   fired -- and was noise both times. A FAILED entry attempt buys legs and
   unwinds them, so IBKR realizes P&L at those conids, but the attempt never
   becomes a ``trade_entries`` row, so ``_classify_legs_vs_expiry`` cannot see
   it and classifies the strike from the SURVIVING entry that shares it:
       2026-11-30  1 failed attempt (leg 2, Long Put 7305) -> [('P', 7305.0)]
       2026-12-04  2 failed attempts, calls 7335/7340/7345 -> those three
   Exact strike-for-strike matches. The legs are in no table, so their strikes
   cannot be subtracted -- the claim is DOWNGRADED, never suppressed, because
   suppressing it would blind the only broker-sourced check of the 2026-10-14
   family (-$12,710 of phantom record).

2. The morning re-auth alert (bots/hydra/main.py) notified on the FIRST failed
   probe. Measured over 19 occurrences: 18 lasted 20-46 SECONDS (one
   re-check); the 19th, 2026-11-13, lasted 6,362s and was the only actionable
   one. The alert could not tell them apart at the moment it fired.

3. ``send_alert``'s exhaustion branch (shared/alert_service.py) logged ERROR
   "Failed to publish alert to Pub/Sub" for a ``TimeoutError`` -- while the
   module's own ALERT-DUP analysis establishes that a wait timeout means OUR
   WAIT expired, the publish is still in flight and uncancellable, and the
   message was most likely delivered. All 54 observed exhaustions were
   LOW/MEDIUM timeouts (LOW gets ONE 5s wait), 14 of them the first publish of
   a trading day. It also dumped the operator's email address into a rotating
   log on each one.

Every group below carries a mutation control that reproduces the original
defect, so none can go vacuously green.
"""
from __future__ import annotations

import ast
import inspect
import os
import re
import sys
import textwrap
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import shared.alert_service as als  # noqa: E402
from shared.alert_service import (  # noqa: E402
    AlertPriority,
    _CONTACT_KEYS,
    _redact_contact_details,
)

STRATEGY = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "bots", "hydra", "strategy.py")
MAIN = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "bots", "hydra", "main.py")


def _src(path: str) -> str:
    with open(path, encoding="utf-8") as fh:
        return fh.read()


# ───────────────────────── 1. LEG-FATE severity ─────────────────────────────

class _FakeLogger:
    """Records (level, rendered_message) so a test can assert on BOTH."""

    def __init__(self):
        self.calls = []

    def _rec(self, level, msg, *args):
        try:
            rendered = msg % args if args else msg
        except Exception:
            rendered = f"{msg!r} % {args!r}"
        self.calls.append((level, rendered))

    def error(self, msg, *a, **k):
        self._rec("ERROR", msg, *a)

    def warning(self, msg, *a, **k):
        self._rec("WARNING", msg, *a)

    def info(self, msg, *a, **k):
        self._rec("INFO", msg, *a)

    def debug(self, msg, *a, **k):
        self._rec("DEBUG", msg, *a)

    def levels(self):
        return [lv for lv, _ in self.calls]

    def text(self):
        return "\n".join(m for _, m in self.calls)


def _leg_fate_branch_source() -> str:
    """The alarm block, isolated from the enclosing settlement method.

    Extracted by locating the markers rather than by line number so the test
    does not rot the next time this file is edited above it.
    """
    src = _src(STRATEGY)
    assert "n_failed = int(getattr(" in src, (
        "the LEG-FATE alarm no longer reads the failed-attempt count, so "
        "every mismatch is being judged without the confound that made both "
        "historical firings noise (2026-11-30, 2026-12-04). If the block was "
        "legitimately restructured, re-point this extractor; do not delete "
        "the tests.")
    i = src.index("n_failed = int(getattr(")
    # Start at the BEGINNING of that line, not mid-statement: otherwise the
    # first line has zero indent, dedent computes a common prefix of 0, and
    # the block cannot be compiled (cost ~15 minutes to see).
    start = src.rindex("\n", 0, i) + 1
    end = src.index("\n            except Exception as _be", start)
    return src[start:end]


def _run_leg_fate(*, mis_expired, mis_traded, n_failed,
                  source: str | None = None) -> _FakeLogger:
    """Execute the real alarm block against synthetic inputs.

    Runs the SOURCE, not a paraphrase of it, so the severities asserted below
    are the ones production emits. ``textwrap.dedent`` is not enough (the
    block is nested ~6 levels), so the indentation is stripped per line.
    """
    block = source if source is not None else _leg_fate_branch_source()
    body = textwrap.dedent(block)
    log = _FakeLogger()
    daily_state = types.SimpleNamespace(entries_failed=n_failed)
    env = {
        "logger": log,
        "self": types.SimpleNamespace(daily_state=daily_state),
        "mis_expired": list(mis_expired),
        "mis_traded": list(mis_traded),
        "date_str": "2026-12-04",
        "fate": {"traded_keys": {("C", 1.0)}, "expired_keys": {("P", 2.0)}},
    }
    exec(compile(body, "<leg-fate>", "exec"), env)
    return log


class TestLegFateSeverity:
    def test_expired_mismatch_on_a_day_with_failures_is_a_warning(self):
        """2026-12-04 reproduced: 2 failed attempts, 3 flagged call strikes."""
        log = _run_leg_fate(
            mis_expired=[("C", 7335.0), ("C", 7340.0), ("C", 7345.0)],
            mis_traded=[], n_failed=2)
        assert log.levels() == ["WARNING"], (
            f"expected a single WARNING, got {log.levels()} -- an ERROR here "
            "is the false alarm this fix exists to remove")
        assert "UNRELIABLE" in log.text()

    def test_the_warning_states_the_confound_and_refuses_to_clear_it(self):
        log = _run_leg_fate(mis_expired=[("C", 7335.0)], mis_traded=[],
                            n_failed=2)
        text = log.text()
        assert "unwound" in text, "the warning must name the mechanism"
        assert "2" in text, "the warning must name how many attempts failed"
        assert "NOT a clearance" in text, (
            "a downgrade that reads as an all-clear is worse than the false "
            "ERROR it replaced -- it would hide the 2026-10-14 family")

    def test_expired_mismatch_with_zero_failures_stays_an_error(self):
        """The confound is ABSENT, so the strong claim is true again."""
        log = _run_leg_fate(mis_expired=[("P", 7305.0)], mis_traded=[],
                            n_failed=0)
        assert log.levels() == ["ERROR"], (
            f"got {log.levels()} -- with no failed attempts this IS a real "
            "booking error and must not be softened")
        assert "confound is ABSENT" in log.text()

    def test_traded_not_realized_is_always_an_error(self):
        """A failed attempt can only ADD realizations to IBKR's set, never
        remove one, so this direction is unconfounded at any failure count."""
        for n_failed in (0, 2, 43):
            log = _run_leg_fate(mis_expired=[], mis_traded=[("C", 7390.0)],
                                n_failed=n_failed)
            assert log.levels() == ["ERROR"], (
                f"n_failed={n_failed} gave {log.levels()}; this direction must "
                "never be downgraded -- it cannot be caused by an unwind")

    def test_both_directions_report_independently(self):
        log = _run_leg_fate(mis_expired=[("C", 7335.0)],
                            mis_traded=[("C", 7390.0)], n_failed=2)
        assert sorted(log.levels()) == ["ERROR", "WARNING"], (
            f"got {log.levels()} -- the two directions have different "
            "severities and must not be collapsed into one line again")

    def test_a_clean_day_still_logs_ok(self):
        log = _run_leg_fate(mis_expired=[], mis_traded=[], n_failed=0)
        assert log.levels() == ["INFO"] and "LEG-FATE OK" in log.text()

    def test_a_clean_day_with_failures_still_logs_ok(self):
        """Failed attempts must not themselves manufacture an alarm."""
        log = _run_leg_fate(mis_expired=[], mis_traded=[], n_failed=5)
        assert log.levels() == ["INFO"], (
            f"got {log.levels()} -- no mismatch means no alarm, whatever "
            "today's failure count")

    def test_a_missing_counter_degrades_to_the_strong_claim(self):
        """``getattr(..., 0)``: a variant whose daily_state lacks the field
        must not silently downgrade every mismatch to WARNING."""
        body = textwrap.dedent(_leg_fate_branch_source())
        log = _FakeLogger()
        env = {
            "logger": log,
            "self": types.SimpleNamespace(daily_state=types.SimpleNamespace()),
            "mis_expired": [("P", 7305.0)], "mis_traded": [],
            "date_str": "2026-12-04",
            "fate": {"traded_keys": set(), "expired_keys": set()},
        }
        exec(compile(body, "<leg-fate>", "exec"), env)
        assert log.levels() == ["ERROR"]

    # ─── mutation control ───
    def test_the_original_defect_fails_these_assertions(self):
        """The pre-fix block: ONE ERROR for either direction, unconditionally.

        Without this control, the tests above could pass against a block that
        simply never logged.
        """
        defect = (
            'n_failed = 0\n'
            'if mis_expired or mis_traded:\n'
            '    logger.error(\n'
            '        "BROKER-RECONCILE %s LEG-FATE MISMATCH: IBKR realized %d '
            'position(s) we booked as EXPIRED %s, and realized nothing on %d '
            'we booked as TRADED %s. ... a non-empty set here is a real '
            'booking error, not noise.",\n'
            '        date_str, len(mis_expired), mis_expired, '
            'len(mis_traded), mis_traded)\n'
            'else:\n'
            '    logger.info("BROKER-RECONCILE %s LEG-FATE OK: all %d traded '
            'and %d expired position(s) agree with IBKR.", date_str, '
            'len(fate["traded_keys"]), len(fate["expired_keys"]))\n'
        )
        log = _run_leg_fate(
            mis_expired=[("C", 7335.0), ("C", 7340.0), ("C", 7345.0)],
            mis_traded=[], n_failed=2, source=defect)
        assert log.levels() == ["ERROR"], (
            "the control no longer reproduces the defect it exists to pin")
        assert "real booking error, not noise" in log.text()


# ──────────────────── 2. outage must persist before alerting ────────────────

def _calls_named(node: ast.AST, name: str) -> list:
    """Every Call to `name` inside `node`, as AST nodes.

    Keywords are read from the AST, NOT from ``ast.dump`` text. The first
    draft of this file searched the dump for the string "paused=True", which
    never appears there (a keyword renders as
    ``keyword(arg='paused', value=Constant(value=True))``) -- so two tests
    passed against code they could not see. The mutation control caught it.
    """
    out = []
    for n in ast.walk(node):
        if not isinstance(n, ast.Call):
            continue
        fn = n.func
        got = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
        if got == name:
            out.append(n)
    return out


def _kwarg(call: ast.Call, name: str):
    """The literal value of `call`'s keyword `name`, or ``"absent"``."""
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value.value if isinstance(kw.value, ast.Constant) \
                else "non-literal"
    return "absent"


def _assigns_in(node: ast.AST) -> dict:
    """{variable: [literal values assigned]} directly inside `node`."""
    out: dict = {}
    for n in ast.walk(node):
        if not isinstance(n, ast.Assign):
            continue
        for tgt in n.targets:
            if isinstance(tgt, ast.Name):
                val = n.value.value if isinstance(n.value, ast.Constant) \
                    else "non-literal"
                out.setdefault(tgt.id, []).append(val)
    return out


def _ifs(src: str) -> list:
    return [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.If)]


def _mod(body) -> ast.Module:
    return ast.Module(body=body, type_ignores=[])


class TestBrokerOutageAlertDelay:
    """Asserted on the AST of the real call sites. The loop they live in is a
    1,000-line monolith with no seam to drive, so structure is what is
    checkable -- but these read VALUES and GUARDS through the AST, never a
    source string a reformat would break.
    """

    def test_the_threshold_exists_and_separates_the_measured_cases(self):
        vals = []
        for n in ast.walk(ast.parse(_src(MAIN))):
            if isinstance(n, ast.Assign) and isinstance(n.value, ast.Constant):
                for tgt in n.targets:
                    if (isinstance(tgt, ast.Name)
                            and tgt.id == "BROKER_OUTAGE_ALERT_AFTER_S"):
                        vals.append(n.value.value)
        assert len(vals) == 1, (
            f"expected exactly one threshold, found {vals} -- two would drift")
        thresh = vals[0]
        assert 46 < thresh < 6362, (
            f"threshold {thresh}s does not separate the measured population: "
            "the 18 benign episodes ran 20-46s and the one real outage "
            "(2026-11-13) ran 6,362s")
        assert thresh >= 2 * 20, (
            f"threshold {thresh}s is under two 20s re-checks "
            "(BROKER_OUTAGE_RECHECK_S), so one slow probe could still notify")

    def test_every_paused_alert_is_behind_the_elapsed_guard(self):
        """The real property: no ``on_ensure_connected_failed(paused=True)``
        may be reachable without the elapsed-time check above it."""
        guarded = 0
        for node in _ifs(_src(MAIN)):
            test = ast.dump(node.test)
            if "BROKER_OUTAGE_ALERT_AFTER_S" not in test:
                continue
            assert "broker_outage_alerted" in test, (
                "the elapsed guard must also check the once-per-episode flag, "
                "or a long outage notifies on every 20s re-check")
            calls = _calls_named(_mod(node.body), "on_ensure_connected_failed")
            assert calls, "the guard fires but sends no alert"
            assert _assigns_in(_mod(node.body)).get(
                "broker_outage_alerted") == [True], (
                "the guard must set the flag it checks, or the whole outage "
                "notifies every re-check")
            guarded += 1
        assert guarded == 2, (
            f"found {guarded} guarded alert sites, expected 2 (morning "
            "re-auth gate + intraday re-check). Both share the latch, so a "
            "new site without the guard reopens the defect")

    def test_no_paused_alert_fires_on_the_first_failed_probe(self):
        """Pre-fix, the alert was called INSIDE ``if not broker_outage_active:``
        -- i.e. on the very first probe, which is the defect."""
        sites = 0
        for node in _ifs(_src(MAIN)):
            test = ast.dump(node.test)
            if "broker_outage_active" not in test or "BROKER_OUTAGE" in test:
                continue
            body = _mod(node.body)
            if _assigns_in(body).get("broker_outage_active") != [True]:
                continue  # not a failure site (this is the recovery branch)
            sites += 1
            for call in _calls_named(body, "on_ensure_connected_failed"):
                assert _kwarg(call, "paused") is not True, (
                    "a paused alert fires inside the first-probe latch again "
                    "-- that notified on 18 of 19 routine 20-46s blips")
        assert sites == 2, (
            f"found {sites} first-probe sites, expected 2 -- this assertion "
            "exists because the filter above silently matched NOTHING in an "
            "earlier draft, so the test passed while checking no code at all")

    def test_recovery_clears_both_pieces_of_episode_state(self):
        recoveries = 0
        for node in _ifs(_src(MAIN)):
            if "broker_outage_active" not in ast.dump(node.test):
                continue
            assigns = _assigns_in(_mod(node.body))
            if assigns.get("broker_outage_active") != [False]:
                continue
            assert assigns.get("broker_outage_since") == [None], (
                "a recovery that leaves the start time set means the NEXT "
                "episode inherits a stale clock and notifies immediately")
            assert assigns.get("broker_outage_alerted") == [False], (
                "a recovery that leaves the alerted flag True means the next "
                "outage never notifies at all")
            recoveries += 1
        assert recoveries == 2, (
            f"found {recoveries} recovery sites, expected 2")

    def test_the_warning_log_is_still_immediate(self):
        """Only the NOTIFICATION waits. The log line is what makes a 20s blip
        visible at all, and the nightly audit greps for it."""
        sites = 0
        for node in _ifs(_src(MAIN)):
            test = ast.dump(node.test)
            if "broker_outage_active" not in test or "BROKER_OUTAGE" in test:
                continue
            if _assigns_in(_mod(node.body)).get(
                    "broker_outage_active") != [True]:
                continue
            body = ast.dump(_mod(node.body))
            assert "'WARNING'" in body, (
                "a first-probe branch no longer logs its WARNING immediately "
                "-- a short outage would leave no trace in the log")
            sites += 1
        assert sites == 2, f"found {sites} first-probe sites, expected 2"

    # ─── mutation control ───
    def test_the_detectors_reject_the_original_shape(self):
        defect = (
            "if not broker_outage_active:\n"
            "    broker_outage_active = True\n"
            "    broker_outage_since = time.monotonic()\n"
            "    alert_hooks.on_ensure_connected_failed(\n"
            "        reason='morning daily re-auth gate', paused=True)\n"
            "    trade_logger.log_event('...', level='WARNING')\n"
        )
        offenders = []
        for node in _ifs(defect):
            if "broker_outage_active" not in ast.dump(node.test):
                continue
            for call in _calls_named(_mod(node.body),
                                     "on_ensure_connected_failed"):
                if _kwarg(call, "paused") is True:
                    offenders.append(call)
        assert offenders, (
            "the first-probe detector no longer recognises the defect it was "
            "written for -- this control exists because an earlier draft "
            "searched ast.dump for the string 'paused=True', which never "
            "appears there, and so passed vacuously")

    def test_the_guard_detector_requires_a_real_guard(self):
        """An alert site with NO elapsed guard must not be counted as one."""
        unguarded = "if x:\n    f(paused=True)\n"
        assert not [n for n in _ifs(unguarded)
                    if "BROKER_OUTAGE_ALERT_AFTER_S" in ast.dump(n.test)]


# ─────────────── 3. publish exhaustion must not assert failure ──────────────

class _Future:
    def __init__(self, exc):
        self._exc = exc

    def result(self, timeout=None):
        raise self._exc


class _Publisher:
    def __init__(self, exc):
        self._exc = exc
        self.publishes = 0

    def publish(self, topic, data):
        self.publishes += 1
        return _Future(self._exc)


def _exhaust(monkeypatch, exc, priority=AlertPriority.LOW):
    """Drive the real ``send_alert`` to publish exhaustion and capture logs."""
    svc = als.AlertService.__new__(als.AlertService)
    svc.bot_name = "HYDRA_BL"
    svc._display_name = "B"
    svc._group_label = "0DTE Iron Condor"
    svc._enabled = True
    svc._dry_run = False
    svc._topic_path = "projects/p/topics/t"
    svc._publisher = _Publisher(exc)
    svc._phone_number = "+15555550123"
    svc._email = "operator@example.com"
    svc._telegram_creds_cache = None
    svc._last_sent = {}
    svc._lock = __import__("threading").RLock()

    log = _FakeLogger()
    monkeypatch.setattr(als, "logger", log)
    monkeypatch.setattr(als.time, "sleep", lambda *_: None)
    monkeypatch.setattr(svc, "_write_dead_letter",
                        lambda *a, **k: dl.append(a), raising=False)
    dl: list = []
    monkeypatch.setattr(svc, "_attempt_telegram_bypass",
                        lambda *a, **k: bypass.append((a, k)), raising=False)
    bypass: list = []

    payload = {
        "bot_name": "HYDRA_BL",
        "title": "HYDRA — IBKR session unavailable (paused, not exiting)",
        "message": "body",
        "delivery": {"telegram": True, "email": False,
                     "phone_number": svc._phone_number,
                     "email_address": svc._email},
    }
    ok = als.AlertService._publish_payload(  # type: ignore[attr-defined]
        svc, payload, priority,
        payload["title"], payload["message"]) if hasattr(
            als.AlertService, "_publish_payload") else None
    return svc, log, dl, bypass, ok, payload


class TestPublishExhaustionHonesty:
    """These drive the exhaustion BRANCH directly where the enclosing
    ``send_alert`` cannot be reached without a Pub/Sub client; the branch is
    where the claim is made, so that is what must be right."""

    def _branch(self) -> str:
        src = inspect.getsource(als)
        start = src.index("        error_desc = describe_exception(last_error)")
        end = src.index("        return False", start)
        return textwrap.dedent(src[start:end])

    def _run(self, exc, priority=AlertPriority.LOW, max_attempts=1):
        log = _FakeLogger()
        dead: list = []
        bypassed: list = []
        payload = {
            "bot_name": "HYDRA_BL",
            "title": "IBKR session unavailable",
            "delivery": {"telegram": True, "email": False,
                         "phone_number": "+15555550123",
                         "email_address": "operator@example.com"},
        }
        env = {
            "describe_exception": als.describe_exception,
            "_redact_contact_details": _redact_contact_details,
            "json": als.json,
            "logger": log,
            "last_error": exc,
            "max_attempts": max_attempts,
            "priority": priority,
            "payload": payload,
            "display_title": payload["title"],
            "message": "body",
            "AlertPriority": AlertPriority,
            "TimeoutError": TimeoutError,
            # The real tuple from the module, not a local re-definition: if
            # the production one stops covering the Pub/Sub timeout class the
            # tests must go red, not quietly keep testing their own copy.
            "_PUBLISH_TIMEOUTS": als._PUBLISH_TIMEOUTS,
            "self": types.SimpleNamespace(
                _write_dead_letter=lambda *a, **k: dead.append(a),
                _attempt_telegram_bypass=lambda *a, **k: bypassed.append((a, k)),
            ),
        }
        exec(compile(self._branch(), "<exhaust>", "exec"), env)
        return log, dead, bypassed, payload

    def test_a_wait_timeout_is_not_reported_as_a_failure(self):
        log, _, _, _ = self._run(TimeoutError())
        assert log.levels()[0] == "WARNING", (
            f"a wait timeout logged {log.levels()[0]}; this is the line an "
            "operator greps for a REAL delivery failure")
        text = log.text()
        assert "UNCONFIRMED" in text
        assert "Failed to publish" not in text, (
            "still asserting failure for a publish that was most likely "
            "delivered -- the module's own ALERT-DUP analysis says otherwise")

    def test_the_unconfirmed_line_states_both_possibilities(self):
        log, _, _, _ = self._run(TimeoutError())
        text = log.text()
        assert "duplicate is possible" in text
        assert "silent loss is not" in text, (
            "the line must not swing from 'it failed' to 'it succeeded' -- "
            "delivery is UNKNOWN and must read that way")

    def test_a_genuine_publish_error_is_still_an_error(self):
        log, _, _, _ = self._run(PermissionError("topic gone"))
        assert log.levels()[0] == "ERROR", (
            f"got {log.levels()[0]} -- a real publish error must stay ERROR, "
            "or this fix trades one blind spot for another")
        assert "did NOT reach Pub/Sub" in log.text()

    def test_contact_details_never_reach_the_log(self):
        log, _, _, _ = self._run(TimeoutError())
        text = log.text()
        assert "operator@example.com" not in text, (
            "the operator's email address is still being written to a "
            "rotating log file on every exhaustion")
        assert "+15555550123" not in text
        assert "[redacted]" in text

    def test_the_channel_booleans_survive_redaction(self):
        """'was email even requested?' is the diagnostic part and is not PII."""
        log, _, _, _ = self._run(TimeoutError())
        assert '"telegram": true' in log.text().lower()

    def test_the_dead_letter_keeps_the_full_payload(self):
        _, dead, _, payload = self._run(TimeoutError())
        assert dead, "nothing was dead-lettered"
        recorded = dead[0][0]
        assert recorded["delivery"]["email_address"] == "operator@example.com", (
            "the forensic record must keep what the log redacts, or the "
            "redaction destroys evidence instead of relocating it")

    def test_the_dead_letter_reason_marks_it_unconfirmed(self):
        _, dead, _, _ = self._run(TimeoutError())
        assert "unconfirmed" in dead[0][2], (
            "failed_alerts.jsonl would fill with probable SUCCESSES labelled "
            "as losses")

    def test_the_payload_is_not_mutated(self):
        _, _, _, payload = self._run(TimeoutError())
        assert payload["delivery"]["email_address"] == "operator@example.com", (
            "the redactor mutated the live payload -- the publish may still "
            "be in flight against that very object")

    def test_low_priority_does_not_reach_the_bypass(self):
        _, _, bypassed, _ = self._run(TimeoutError(), AlertPriority.LOW)
        assert bypassed == []

    def test_a_critical_timeout_bypass_is_flagged_as_possibly_duplicate(self):
        _, _, bypassed, _ = self._run(TimeoutError(), AlertPriority.CRITICAL,
                                      max_attempts=2)
        assert bypassed, "a CRITICAL must still reach the bypass"
        assert bypassed[0][1].get("delivery_unconfirmed") is True, (
            "the bypass is not told the publish may have succeeded, so an "
            "unavoidable duplicate CRITICAL looks like a new defect")

    def test_a_critical_real_error_bypass_is_not_flagged(self):
        _, _, bypassed, _ = self._run(PermissionError("nope"),
                                      AlertPriority.CRITICAL, max_attempts=2)
        assert bypassed
        assert bypassed[0][1].get("delivery_unconfirmed") is False

    # ─── mutation control ───
    def test_the_original_branch_fails_these_assertions(self):
        defect = (
            'error_desc = describe_exception(last_error)\n'
            'logger.error(f"Failed to publish alert to Pub/Sub: {error_desc}")\n'
            'logger.warning(f"Alert content (failed to publish): '
            '{json.dumps(payload)}")\n'
        )
        log = _FakeLogger()
        payload = {"delivery": {"email_address": "operator@example.com"}}
        env = {"describe_exception": als.describe_exception, "json": als.json,
               "logger": log, "last_error": TimeoutError(), "payload": payload}
        exec(compile(defect, "<defect>", "exec"), env)
        assert log.levels()[0] == "ERROR"
        assert "Failed to publish" in log.text()
        assert "operator@example.com" in log.text(), (
            "the control no longer reproduces the PII leak it pins")


class TestTheTimeoutClassIsNotVersionDependent:
    """If this tuple is wrong the whole timeout branch becomes unreachable and
    the fix goes inert SILENTLY -- the worst failure mode available here."""

    def test_both_names_are_covered(self):
        import concurrent.futures as cf
        assert TimeoutError in als._PUBLISH_TIMEOUTS
        assert cf.TimeoutError in als._PUBLISH_TIMEOUTS

    def test_a_pubsub_style_timeout_is_recognised(self):
        import concurrent.futures as cf
        assert isinstance(cf.TimeoutError(), als._PUBLISH_TIMEOUTS)

    def test_an_unrelated_error_is_not(self):
        assert not isinstance(PermissionError(), als._PUBLISH_TIMEOUTS), (
            "a real publish error must not take the UNCONFIRMED branch -- "
            "that would report a genuine loss as probably-delivered")


class TestTheRedactor:
    def test_contact_keys_are_named_not_guessed(self):
        assert set(_CONTACT_KEYS) == {"email_address", "phone_number"}

    def test_absent_delivery_block_is_harmless(self):
        assert _redact_contact_details({"a": 1}) == {"a": 1}

    def test_empty_contact_values_are_left_alone(self):
        out = _redact_contact_details({"delivery": {"email_address": ""}})
        assert out["delivery"]["email_address"] == ""

    def test_non_dict_delivery_is_harmless(self):
        assert _redact_contact_details({"delivery": "x"})["delivery"] == "x"

    def test_it_fails_closed(self):
        """A payload that cannot even be copied must yield NOTHING, not the
        original. `dict(x)` is what raises here -- an earlier draft overrode
        `.get` on a dict subclass, which `dict()` never calls, so the redactor
        returned `{}` happily and the test failed for the wrong reason."""
        class Hostile:
            def keys(self):
                raise RuntimeError("boom")

        out = _redact_contact_details(Hostile())  # type: ignore[arg-type]
        assert out == {"_redaction_failed": True}, (
            "a redactor that raises would take out the logging it guards; one "
            "that falls back to the raw payload would leak")

    def test_fail_closed_emits_no_contact_data(self):
        class Hostile:
            def keys(self):
                raise RuntimeError("boom")

        assert "operator@example.com" not in str(
            _redact_contact_details(Hostile()))  # type: ignore[arg-type]

    def test_every_payload_contact_key_is_covered(self):
        """Guards against a new contact field being added to the payload
        without being added to the redactor."""
        src = inspect.getsource(als.AlertService.send_alert)
        block = src[src.index('"delivery"'):]
        block = block[:block.index("}")]
        keys = set(re.findall(r'"([a-z_]+)":', block))
        contactish = {k for k in keys
                      if any(w in k for w in ("email", "phone", "address",
                                              "number", "chat", "recipient"))}
        # the boolean channel flags are deliberately NOT redacted
        contactish -= {"email"}
        missing = contactish - set(_CONTACT_KEYS)
        assert not missing, (
            f"payload contact field(s) {sorted(missing)} are not redacted "
            "from the local log line")


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
