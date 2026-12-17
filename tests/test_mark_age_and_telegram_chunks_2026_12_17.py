"""Two reporting-integrity fixes landed 2026-12-17.

**1. `trade_stops.quoted_mid_age_seconds` (schema v22).**
`quoted_mid_at_stop` is `entry.{call,put}_spread_value` -- a property derived
from the per-leg prices the monitor loop last refreshed, NOT a close-time
quote. At an MKT-047 EOD flatten it can be minutes old, so `slippage_on_close`
silently blends execution quality with market movement since that sample.
Measured on `bl` 2026-12-11: the column read 297.50, captured 15:46:40, four
minutes before a 15:49:48 flatten whose real cross-the-spread cost was ~$420.

Deliberately provenance, not re-measurement: re-quoting inside `_record_stop`
samples the book AFTER our own fill, a different wrong number. Recording the
age makes every row interpretable and changes no decision.

**2. A PARTIAL Telegram chunk delivery must not report total failure.**
`send_telegram` ANDed its per-chunk results, so a long message whose first
chunk sent and second failed returned False. `process_alert` then raises
AlertDeliveryFailed when every requested channel failed, Pub/Sub redelivers --
and a retry cannot resume mid-message. It re-sends the WHOLE alert including
the chunk already delivered: the 2026-11-11 duplicate-alert defect, which is
exactly why the raise is narrowed to TOTAL failure. This counter was the one
remaining way a partial could be smuggled in as a total.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


# ---------------------------------------------------------------- v22 column

class TestTheSchema:
    def test_schema_version_is_22(self):
        from shared import data_recorder
        assert data_recorder.SCHEMA_VERSION == 22

    def test_the_migration_adds_the_column(self):
        from shared import data_recorder
        assert any("quoted_mid_age_seconds" in m
                   for m in data_recorder.MIGRATION_V22_SQL), \
            "a column nothing migrates is a column old databases never get"
        assert not any("quoted_mid_age_seconds" in m
                       for m in data_recorder.MIGRATION_V5_SQL), \
            ("MIGRATION_V5_SQL is gated on current_version < 5, so an ALTER "
             "placed there never runs on a live DB (all at v20/v21) -- an "
             "inert fix that looks deployed. This is where it was first put.")

    def test_a_fresh_db_really_has_the_column_and_record_stop_fills_it(self, tmp_path):
        """End to end against real SQLite -- not a source assertion."""
        import sqlite3
        from shared.data_recorder import DataRecorder
        db = tmp_path / "t.db"
        r = DataRecorder(str(db))
        r.ensure_schema()
        r.record_stop({
            "date": "2026-12-17", "entry_number": 1, "side": "put",
            "stop_time": "15:49:48", "actual_debit": 420.0,
            "quoted_mid_at_stop": 297.50, "slippage_on_close": 122.50,
            "quoted_mid_age_seconds": 188.0, "contracts": 7,
            "exit_reason": "early_close",
        })
        con = sqlite3.connect(str(db))
        cols = [c[1] for c in con.execute("PRAGMA table_info(trade_stops)")]
        assert "quoted_mid_age_seconds" in cols
        got = con.execute(
            "SELECT quoted_mid_at_stop, slippage_on_close, quoted_mid_age_seconds "
            "FROM trade_stops WHERE date='2026-12-17'").fetchone()
        assert got == (297.50, 122.50, 188.0), (
            "the age must persist beside the mark it describes, or a reader "
            "still cannot tell a fresh mark from a four-minute-old one")

    def test_an_upgraded_db_gains_the_column(self, tmp_path):
        """A v21 database must migrate, not silently keep a NULL-less schema."""
        import sqlite3
        from shared.data_recorder import DataRecorder
        db = tmp_path / "old.db"
        DataRecorder(str(db)).ensure_schema()      # create at current version
        con = sqlite3.connect(str(db))
        con.execute("ALTER TABLE trade_stops DROP COLUMN quoted_mid_age_seconds")
        con.execute("UPDATE schema_info SET value='21' WHERE key='version'")
        con.commit(); con.close()
        DataRecorder(str(db)).ensure_schema()      # re-open -> migrate
        con = sqlite3.connect(str(db))
        cols = [c[1] for c in con.execute("PRAGMA table_info(trade_stops)")]
        assert "quoted_mid_age_seconds" in cols
        assert con.execute(
            "SELECT value FROM schema_info WHERE key='version'").fetchone()[0] == "22"


class TestTheMarkAge:
    """The arithmetic in _record_stop, over the real 2026-12-11 numbers."""

    @staticmethod
    def _age(now, marked_at):
        """Mirrors the guarded block in strategy.py:_record_stop."""
        mark_age = None
        if marked_at is not None:
            try:
                mark_age = (now - marked_at).total_seconds()
            except (TypeError, AttributeError):
                mark_age = None
        return mark_age

    def test_the_2026_12_11_flatten(self):
        marked = datetime(2026, 12, 11, 15, 46, 40)
        now = datetime(2026, 12, 11, 15, 49, 48)
        assert self._age(now, marked) == 188.0, "3m08s between the mark and the flatten"

    def test_never_marked_is_None_not_zero(self):
        assert self._age(datetime(2026, 12, 11, 15, 49, 48), None) is None, (
            "None means no refresh ran; 0.0 means marked this very tick. "
            "Conflating them is the falsy-zero bug this file already records "
            "fixing twice")

    def test_zero_is_a_real_age(self):
        t = datetime(2026, 12, 11, 15, 49, 48)
        assert self._age(t, t) == 0.0

    def test_a_string_timestamp_after_state_restore_does_not_raise(self):
        """entry attributes come back as strings from a state file."""
        assert self._age(datetime(2026, 12, 11, 15, 49, 48), "15:46:40") is None


class TestTheStampSites:
    """Every path that refreshes marks must stamp, or the column is NULL for
    that variant -- which reads as 'never marked' and is worse than absent."""

    def test_all_three_refresh_paths_stamp(self):
        import inspect
        from bots.hydra.strategy import HydraStrategy
        src = inspect.getsource(HydraStrategy._batch_update_entry_prices)
        assert src.count("_marks_refreshed_at = get_us_market_time()") == 3, (
            "expected a stamp on the dry-run batch path, the LIVE batch path "
            "and the legacy simulate fallback")

    def test_record_stop_sends_the_age(self):
        import inspect
        from bots.hydra.strategy import HydraStrategy
        src = inspect.getsource(HydraStrategy)
        assert '"quoted_mid_age_seconds": mark_age' in src


# ------------------------------------------------- telegram partial delivery

def _alert_main():
    """Import the Cloud Function with its GCP-only dep stubbed -- the pattern
    already established by tests/test_alert_delivery_retry_2026_11_15.py."""
    import types
    ff = types.ModuleType("functions_framework")
    ff.cloud_event = lambda f: f
    sys.modules.setdefault("functions_framework", ff)
    sys.path.insert(0, os.path.abspath(os.path.join(
        os.path.dirname(__file__), "..", "cloud_functions", "alert_processor")))
    import main as alert_main  # noqa: WPS433
    assert hasattr(alert_main, "send_telegram"), alert_main.__file__
    assert "alert_processor" in alert_main.__file__
    return alert_main


def _telegram(status_codes, text):
    """Drives the REAL send_telegram over scripted HTTP responses."""
    alert_main = _alert_main()
    calls = []

    def _post(url, json=None, timeout=None):
        calls.append(json["text"])
        resp = MagicMock()
        resp.status_code = status_codes[min(len(calls) - 1, len(status_codes) - 1)]
        resp.text = "err"
        return resp

    with patch.object(alert_main, "requests") as rq, \
         patch.object(alert_main, "get_telegram_credentials",
                      return_value={"bot_token": "t", "chat_id": "c"}), \
         patch.object(alert_main.time, "sleep", lambda *_: None):
        rq.post = _post
        ok = alert_main.send_telegram(text, chat_id="c")
    return ok, calls


LONG = ("para\n\n" * 1200)          # > 4096 chars -> several chunks


class TestTelegramChunks:
    def test_a_partial_chunk_failure_reports_SUCCESS(self):
        """THE FIX. First chunk 200, the rest 500. A retry would re-send the
        chunk that already arrived, so this must not be called total failure."""
        ok, calls = _telegram([200, 500, 500], LONG)
        assert len(calls) > 1, "fixture must actually split"
        assert ok is True, (
            "ANDing the chunks returned False here, which makes process_alert "
            "raise, which makes Pub/Sub redeliver the WHOLE message and "
            "duplicate chunk 1")

    def test_total_failure_still_reports_FAILURE(self):
        """CONTROL. Nothing got through, so a retry is clean -- it must raise."""
        ok, calls = _telegram([500, 500, 500], LONG)
        assert len(calls) > 1
        assert ok is False

    def test_a_single_chunk_failure_is_unchanged(self):
        """The common case: one short message, one failure -> False, as before.
        If this flipped, every failed ordinary alert would stop retrying."""
        ok, calls = _telegram([500], "short")
        assert set(calls) == {"short"}, "one CHUNK (two POSTs: the Markdown " \
            "fallback retries the same text without parse_mode)"
        assert ok is False

    def test_a_single_chunk_success_is_unchanged(self):
        ok, calls = _telegram([200], "short")
        assert calls == ["short"] and ok is True

    def test_every_chunk_succeeding_reports_SUCCESS(self):
        ok, calls = _telegram([200], LONG)
        assert len(calls) > 1 and ok is True

    def test_an_exception_on_a_later_chunk_is_also_partial(self):
        alert_main = _alert_main()
        calls = []

        def _post(url, json=None, timeout=None):
            calls.append(1)
            if len(calls) == 1:
                r = MagicMock(); r.status_code = 200; return r
            raise RuntimeError("connection reset")

        with patch.object(alert_main, "requests") as rq, \
             patch.object(alert_main, "get_telegram_credentials",
                          return_value={"bot_token": "t", "chat_id": "c"}), \
             patch.object(alert_main.time, "sleep", lambda *_: None):
            rq.post = _post
            ok = alert_main.send_telegram(LONG, chat_id="c")
        assert len(calls) > 1 and ok is True, (
            "an exception mid-message is the same hazard as a 500")
