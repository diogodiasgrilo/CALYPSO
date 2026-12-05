"""The session alert told the operator the bot was restarting. It was not.

On 2026-10-21 09:30 ET the LIVE seat sent:

    "HYDRA — IBKR session re-probe failed (auto-restarting)"
    "Strategy ensure_connected() health-probe failed — exiting for an
     automatic systemd restart (back in ~30s)."

while the code on the very next line logged:

    "Broker session unavailable (morning re-auth gate) — pausing trading and
     waiting for the broker to self-heal (NOT exiting)."

It had not exited. PID 3589980 was unchanged, `systemctl show -p NRestarts`
read 0, and the session recovered 29 seconds later.

CAUSE: `on_ensure_connected_failed` had exactly TWO framings — strategy-exits
(`will_restart=True`, the DEFAULT) and broker-re-auth-failing
(`will_restart=False`) — and the broker-mode call sites passed neither, so they
inherited the wrong default. There was no wording for what the deployed
topology actually does: PAUSE and wait.

⚠️ Flipping those sites to `will_restart=False` would have been WORSE. That is
the broker's framing: HIGH priority, it EMAILS, and it asserts the shared
broker's re-auth has failed for 2+ consecutive cycles — a different and far
more alarming claim than "a probe blipped and we paused".

Third instance in this project of a message ASSERTING behaviour instead of
deriving it (see the 2026-10-07 stop-wording fix and the anti-spam gate's
"can never be flooded again"). The pattern: the message was written for the
behaviour of the day, the behaviour changed, the message did not.
"""

from __future__ import annotations

import ast
import os
import re
import sys
from unittest.mock import MagicMock

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from bots.hydra.alert_hooks import IBKRAlertHooks  # noqa: E402


def _hooks():
    alerts = MagicMock()
    return IBKRAlertHooks(MagicMock(), alerts), alerts


def _sent(alerts):
    assert alerts.send_alert.called, "no alert was sent"
    kw = alerts.send_alert.call_args.kwargs
    return f"{kw.get('title','')}\n{kw.get('message','')}", kw.get("priority")


class TestTheThreeFramings:
    def test_paused_says_it_PAUSED_and_never_claims_a_restart(self):
        h, alerts = _hooks()
        h.on_ensure_connected_failed(reason="morning daily re-auth gate", paused=True)
        text, prio = _sent(alerts)
        assert "paused" in text.lower()
        assert "not exit" in text.lower().replace("does not exit", "not exit")
        # The exact words that were wrong on 2026-10-21.
        assert "auto-restarting" not in text.lower()
        assert "systemd restart" not in text.lower()
        assert prio.name == "LOW", "a transient pause must not email"

    def test_legacy_exit_path_still_says_restarting(self):
        """Unchanged for the direct-IBClient fallback, which really does exit."""
        h, alerts = _hooks()
        h.on_ensure_connected_failed(reason="x")          # default will_restart=True
        text, prio = _sent(alerts)
        assert "restart" in text.lower() and prio.name == "LOW"

    def test_broker_framing_is_still_the_HIGH_emailing_one(self):
        h, alerts = _hooks()
        h.on_ensure_connected_failed(reason="x", will_restart=False)
        text, prio = _sent(alerts)
        assert "calypso-broker" in text.lower()
        assert prio.name == "HIGH", "broker re-auth failure must stay actionable"

    def test_the_three_framings_are_distinct(self):
        texts = []
        for kw in ({"paused": True}, {}, {"will_restart": False}):
            h, alerts = _hooks()
            h.on_ensure_connected_failed(reason="r", **kw)
            texts.append(_sent(alerts)[0])
        assert len(set(texts)) == 3, "two situations share wording"


class TestTheCallSitesUseIt:
    """The fix is only real if the BROKER-MODE sites pass `paused=True`.

    Source-level, deliberately: the alternative is driving main.py's
    monitoring loop, and this asserts the one thing that was wrong — which
    flag the pause-path call sites pass.

    ⚠️ REWRITTEN 2026-12-05, structurally. This used to find the call with a
    regex and then require the string "NOT exiting" within 1,400 characters
    AFTER it. That measured TEXT PROXIMITY AND ORDER, neither of which is the
    property. It had already broken once (2026-10-24, a comment inserted
    between the two), and it broke again when the alert moved BELOW the log
    line so the notification could wait for the outage to persist — the code
    was correct both times and the measurement was not. Matching 0 blocks also
    made its sibling assertion vacuous, which is the real hazard.

    The property is now read off the AST: inside the broker-mode branch
    (`if _is_broker_mode:`) every `on_ensure_connected_failed` call passes
    `paused=True`, and outside it none does. That is immune to ordering,
    comments and distance.
    """

    @staticmethod
    def _broker_mode_branches(src, tree=None):
        """`tree` lets a caller reuse ONE parse. Identity comparison across
        two separate `ast.parse` calls never matches — that bug made the
        complement test below treat every call site as legacy."""
        out = []
        for node in ast.walk(tree if tree is not None else ast.parse(src)):
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name) \
                    and node.test.id == "_is_broker_mode":
                out.append(node)
        return out

    @staticmethod
    def _alert_calls(node):
        out = []
        for n in ast.walk(node):
            if not isinstance(n, ast.Call):
                continue
            fn = n.func
            name = fn.attr if isinstance(fn, ast.Attribute) \
                else getattr(fn, "id", None)
            if name == "on_ensure_connected_failed":
                out.append(n)
        return out

    @staticmethod
    def _paused(call):
        for kw in call.keywords:
            if kw.arg == "paused":
                return kw.value.value if isinstance(kw.value, ast.Constant) \
                    else "non-literal"
        return "absent"

    def _src(self):
        with open(os.path.join(ROOT, "bots/hydra/main.py")) as fh:
            return fh.read()

    def test_broker_mode_sites_pass_paused(self):
        for branch in self._broker_mode_branches(self._src()):
            calls = self._alert_calls(branch)
            assert calls, (
                "a broker-mode branch makes no session alert at all — a real "
                "outage would now be silent")
            for call in calls:
                assert self._paused(call) is True, (
                    "a call site inside the broker-mode (pausing) branch does "
                    f"not pass paused=True (got {self._paused(call)!r}). That "
                    "is the 2026-10-21 defect: the bot alerted 'exiting for an "
                    "automatic systemd restart' while not exiting.")

    def test_at_least_two_such_sites_exist(self):
        """Guard: if the selector stops matching, the test above is vacuous.

        This is why it is a selector over the AST and not a character window:
        the window silently went to zero matches twice.
        """
        branches = self._broker_mode_branches(self._src())
        assert len(branches) >= 2, (
            f"expected >=2 broker-mode pause branches, found {len(branches)} "
            "(the morning re-auth gate and the intraday re-check)")

    def test_the_legacy_exiting_path_does_not_claim_to_pause(self):
        """The complement, which the old proximity test could not express."""
        src = self._src()
        tree = ast.parse(src)          # ONE parse: see _broker_mode_branches
        broker_calls = {
            id(c) for b in self._broker_mode_branches(src, tree)
            for c in self._alert_calls(b)}
        legacy = [c for c in self._alert_calls(tree)
                  if id(c) not in broker_calls]
        assert broker_calls, "no broker-mode calls found; the split is wrong"
        assert legacy, (
            "no legacy direct-IBClient call site found; if that path was "
            "removed, delete this test deliberately rather than letting it "
            "pass on an empty set")
        for call in legacy:
            assert self._paused(call) in ("absent", False), (
                "the legacy path DOES exit for a systemd restart, so it must "
                "not use the 'paused, not exiting' framing")

    def test_the_selector_rejects_a_non_broker_branch(self):
        """Mutation control for the selector itself."""
        assert self._broker_mode_branches(
            "if something_else:\n    f(paused=True)\n") == []

    def test_the_paused_reader_sees_a_missing_flag(self):
        """Mutation control: `absent` must not read as True."""
        call = self._alert_calls(ast.parse("f.on_ensure_connected_failed(reason='x')"))[0]
        assert self._paused(call) == "absent"
