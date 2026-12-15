"""Tests for scripts/cndr_benchmark.py — the CNDR index benchmark.

Added 2026-12-15 alongside the script. The invariants that matter here are not
the arithmetic (that is easy) but the THREE failure modes this repo has already
paid for, each of which has a control below that reproduces the real defect:

1. "could not look" must never render as "looked, and it is zero"
   (the 2026-11-24 feed audit: a silent detector is indistinguishable from a
   healthy one);
2. an unreadable WAL database must report UNAUDITABLE, not SKIP
   (the 2026-11-16 gating audit: SKIP does not gate, so the live seat's
   unreadable DB read as routine for two weeks);
3. a hardcoded fleet list goes stale — SIX recorded times in this repo, most
   omitting the live seat — so the seat is derived from the taxonomy.

Plus the one specific to this script: without an explicit --capital it must
REFUSE to combine a percentage with dollars, because daily_summaries records
no capital base and a guessed denominator fabricates the comparison.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "cndr_benchmark", REPO_ROOT / "scripts" / "cndr_benchmark.py")
cb = importlib.util.module_from_spec(_spec)
sys.modules["cndr_benchmark"] = cb
_spec.loader.exec_module(cb)


# Two real rows from Cboe's published file, plus a synthetic ramp between them.
REAL_CSV = "DATE,CNDR\n06/20/1986,100.000000\n12/15/2026,809.270000\n"


def _csv(pairs):
    return "DATE,CNDR\n" + "".join(
        f"{d.strftime('%m/%d/%Y')},{v:.6f}\n" for d, v in pairs)


def _series(start=dt.date(2015, 1, 2), n=400, step=0.01):
    out = []
    v = 700.0
    for i in range(n):
        out.append((start + dt.timedelta(days=i), v))
        v += step
    return out


# ------------------------------------------------------------------ parsing

class TestParsing:
    def test_parses_cboe_real_rows(self):
        s = cb.parse_cndr_csv(REAL_CSV)
        assert s[0] == (dt.date(1986, 6, 20), 100.0)
        assert s[-1] == (dt.date(2026, 12, 15), 809.27)

    def test_sorts_out_of_order_input(self):
        s = cb.parse_cndr_csv(
            "DATE,CNDR\n12/15/2026,809.27\n06/20/1986,100.0\n")
        assert [d for d, _ in s] == [dt.date(1986, 6, 20), dt.date(2026, 12, 15)]

    def test_skips_unparseable_rows_without_losing_the_rest(self):
        s = cb.parse_cndr_csv(
            "DATE,CNDR\n06/20/1986,100.0\n,\nnot-a-date,5\n12/15/2026,809.27\n")
        assert len(s) == 2

    def test_drops_nonpositive_levels(self):
        # A zero level would make every ratio either div-by-zero or -100%.
        assert cb.parse_cndr_csv("DATE,CNDR\n06/20/1986,0.0\n") == []


# ------------------------------------------------------- availability semantics

class TestUnavailableIsNotZero:
    def test_no_cache_and_failed_download_is_unavailable(self, tmp_path):
        series, prov = cb.load_cndr(tmp_path / "nope.csv", fetcher=lambda: None)
        assert series is None
        assert "UNAVAILABLE" in prov

    def test_unavailable_report_has_no_return_figure_at_all(self, tmp_path):
        """CONTROL for failure mode 1: absence must not render as 0.00%."""
        series, prov = cb.load_cndr(tmp_path / "nope.csv", fetcher=lambda: None)
        rep = cb.build_report("g", series, prov, None, "NO DATA", None)
        text = cb.render(rep)
        assert "cndr_live_era" not in rep
        assert "0.00%" not in text
        assert "UNAVAILABLE" in text

    def test_empty_download_is_unavailable_not_an_empty_series(self, tmp_path):
        series, prov = cb.load_cndr(tmp_path / "c.csv", fetcher=lambda: "DATE,CNDR\n")
        assert series is None and "UNAVAILABLE" in prov

    def test_single_row_cannot_produce_a_return(self, tmp_path):
        series, prov = cb.load_cndr(
            tmp_path / "c.csv", fetcher=lambda: "DATE,CNDR\n06/20/1986,100.0\n")
        assert series is None and "UNAVAILABLE" in prov

    def test_stale_cache_is_used_but_labelled_stale(self, tmp_path):
        cache = tmp_path / "c.csv"
        cache.write_text(_csv(_series(n=5)), encoding="utf-8")
        import os
        old = dt.datetime.now() - dt.timedelta(days=90)
        os.utime(cache, (old.timestamp(), old.timestamp()))
        series, prov = cb.load_cndr(cache, fetcher=lambda: None)
        assert series is not None
        assert "STALE" in prov, "a stale benchmark must announce itself"

    def test_fresh_cache_is_not_redownloaded(self, tmp_path):
        cache = tmp_path / "c.csv"
        cache.write_text(_csv(_series(n=5)), encoding="utf-8")
        calls = []
        cb.load_cndr(cache, fetcher=lambda: calls.append(1) or "")
        assert calls == []

    def test_refresh_forces_download_even_with_fresh_cache(self, tmp_path):
        cache = tmp_path / "c.csv"
        cache.write_text(_csv(_series(n=5)), encoding="utf-8")
        calls = []

        def fetcher():
            calls.append(1)
            return _csv(_series(n=9))

        cb.load_cndr(cache, refresh=True, fetcher=fetcher)
        assert calls == [1]

    def test_download_populates_the_cache(self, tmp_path):
        cache = tmp_path / "sub" / "c.csv"
        cb.load_cndr(cache, fetcher=lambda: _csv(_series(n=5)))
        assert cache.exists()


# --------------------------------------------------------------- window math

class TestWindowReturn:
    def test_total_and_annualised_return(self):
        s = [(dt.date(2020, 1, 1), 100.0), (dt.date(2021, 1, 1), 110.0)]
        r = cb.window_return(s, dt.date(2020, 1, 1), dt.date(2021, 1, 1))
        assert r["total_return"] == pytest.approx(0.10)
        assert r["cagr"] == pytest.approx(0.0999, abs=1e-3)

    def test_uses_last_level_on_or_before_a_nonpublished_date(self):
        """The index has no row on a day it did not publish."""
        s = [(dt.date(2020, 1, 3), 100.0), (dt.date(2020, 6, 1), 120.0)]
        r = cb.window_return(s, dt.date(2020, 1, 5), dt.date(2020, 7, 1))
        assert r["start_date"] == "2020-01-03"
        assert r["end_date"] == "2020-06-01"

    def test_clipping_is_disclosed(self):
        s = [(dt.date(2020, 1, 3), 100.0), (dt.date(2020, 6, 1), 120.0)]
        assert cb.window_return(s, dt.date(2020, 1, 5), dt.date(2020, 7, 1))["clipped"]
        assert not cb.window_return(
            s, dt.date(2020, 1, 3), dt.date(2020, 6, 1))["clipped"]

    def test_window_before_the_index_starts_is_none(self):
        s = [(dt.date(2020, 1, 3), 100.0)]
        assert cb.window_return(s, dt.date(2019, 1, 1), dt.date(2019, 6, 1)) is None

    def test_zero_length_window_is_none_not_zero_percent(self):
        s = [(dt.date(2020, 1, 3), 100.0), (dt.date(2020, 6, 1), 120.0)]
        assert cb.window_return(s, dt.date(2020, 1, 3), dt.date(2020, 1, 3)) is None

    def test_max_drawdown_is_negative_and_peak_relative(self):
        s = [(dt.date(2020, 1, i + 1), v) for i, v in enumerate([100, 120, 90, 110])]
        assert cb.max_drawdown(s) == pytest.approx(-0.25)

    def test_level_on_or_before_returns_the_date_used(self):
        s = [(dt.date(2020, 1, 3), 100.0)]
        assert cb.level_on_or_before(s, dt.date(2020, 5, 5)) == (dt.date(2020, 1, 3), 100.0)
        assert cb.level_on_or_before(s, dt.date(2019, 1, 1)) is None


# ------------------------------------------------------- reading our own record

def _make_db(path: Path, rows, table="daily_summaries"):
    con = sqlite3.connect(path)
    con.execute(f"CREATE TABLE {table} (date TEXT, net_pnl REAL)")
    con.executemany(f"INSERT INTO {table} VALUES (?,?)", rows)
    con.commit()
    con.close()


class TestVariantRecord:
    def test_sums_net_pnl(self, tmp_path):
        db = tmp_path / "b.db"
        _make_db(db, [("2026-12-01", 100.0), ("2026-12-02", -40.0)])
        rec, note = cb.variant_record(db)
        assert note == "ok"
        assert rec["net_pnl"] == pytest.approx(60.0)
        assert rec["days"] == 2
        assert rec["mean_per_day"] == pytest.approx(30.0)

    def test_since_filters(self, tmp_path):
        db = tmp_path / "b.db"
        _make_db(db, [("2026-11-01", 500.0), ("2026-12-02", -40.0)])
        rec, _ = cb.variant_record(db, since=dt.date(2026, 12, 1))
        assert rec["days"] == 1 and rec["net_pnl"] == pytest.approx(-40.0)

    def test_null_net_pnl_rows_are_excluded(self, tmp_path):
        db = tmp_path / "b.db"
        _make_db(db, [("2026-12-01", 100.0), ("2026-12-02", None)])
        rec, _ = cb.variant_record(db)
        assert rec["days"] == 1

    def test_missing_database_is_unauditable_not_skip(self, tmp_path):
        """CONTROL for failure mode 2: SKIP does not gate; UNAUDITABLE reads as a gap."""
        rec, note = cb.variant_record(tmp_path / "absent.db")
        assert rec is None
        assert note.startswith("UNAUDITABLE")
        assert "SKIP" not in note

    def test_database_without_the_table_is_unauditable(self, tmp_path):
        db = tmp_path / "b.db"
        _make_db(db, [("2026-12-01", 1.0)], table="something_else")
        rec, note = cb.variant_record(db)
        assert rec is None and note.startswith("UNAUDITABLE")

    def test_empty_table_is_no_data_distinct_from_unauditable(self, tmp_path):
        db = tmp_path / "b.db"
        _make_db(db, [])
        rec, note = cb.variant_record(db)
        assert rec is None
        assert note.startswith("NO DATA")

    def test_ro_probes_at_open_rather_than_returning_a_lazy_handle(self, tmp_path):
        bogus = tmp_path / "not-a-db.db"
        bogus.write_bytes(b"this is not sqlite")
        assert cb._ro(bogus) is None, (
            "connect() is lazy; without an execute probe this returns a handle "
            "that explodes on first use")

    def test_variant_a_uses_the_shared_data_dir(self):
        assert cb.variant_db("a").name == "backtesting.db"
        assert "variant_" not in str(cb.variant_db("a"))
        assert "variant_g" in str(cb.variant_db("g"))


# ------------------------------------------------- the fabricated-denominator guard

class TestNoInventedCapital:
    def test_without_capital_percent_and_dollars_are_not_combined(self, tmp_path):
        db = tmp_path / "b.db"
        _make_db(db, [("2015-06-01", 100.0), ("2016-06-01", 100.0)])
        rec, note = cb.variant_record(db)
        rep = cb.build_report("g", _series(n=800), "ok", rec, note, None)
        comp = rep["comparison"]
        assert "cndr_dollars_on_same_capital" not in comp
        assert "capital" not in comp
        assert "fabricate" in comp["note"]

    def test_with_capital_the_dollar_comparison_appears(self, tmp_path):
        db = tmp_path / "b.db"
        _make_db(db, [("2015-06-01", 100.0), ("2016-06-01", 100.0)])
        rec, note = cb.variant_record(db)
        rep = cb.build_report("g", _series(n=800), "ok", rec, note, 30000.0)
        comp = rep["comparison"]
        assert comp["capital"] == 30000.0
        assert comp["variant_dollars"] == pytest.approx(200.0)
        assert comp["variant_minus_cndr"] == pytest.approx(
            200.0 - 30000.0 * rep["cndr_same_window"]["total_return"])

    def test_render_never_prints_a_dollar_benchmark_without_capital(self, tmp_path):
        db = tmp_path / "b.db"
        _make_db(db, [("2015-06-01", 100.0), ("2016-06-01", 100.0)])
        rec, note = cb.variant_record(db)
        text = cb.render(cb.build_report("g", _series(n=800), "ok", rec, note, None))
        assert "on $" not in text


# ------------------------------------------------------------- era separation

class TestBacktestEraIsNotBlendedIn:
    def test_live_era_constant_matches_cboe_launch_date(self):
        assert cb.CNDR_LIVE_FROM == dt.date(2015, 8, 3)

    def test_live_era_window_starts_at_the_launch_not_the_base_date(self):
        s = cb.parse_cndr_csv(REAL_CSV) + _series(
            start=dt.date(2015, 8, 3), n=3000, step=0.03)
        s.sort()
        rep = cb.build_report("g", s, "ok", None, "NO DATA", None)
        assert rep["cndr_live_era"]["start_date"] >= "2015-08-03", (
            "blending Cboe's backtest into the live record is the exact defect "
            "this benchmark exists to expose")


# ------------------------------------------------------------ seat derivation

class TestSeatIsDerivedNotHardcoded:
    def test_live_seat_comes_from_the_taxonomy(self):
        """CONTROL for failure mode 3 — six stale hand-kept fleet lists."""
        from shared.strategy_taxonomy import STRATEGIES
        expected = [s for s, m in STRATEGIES.items()
                    if getattr(m, "status", "") == "live"]
        seat = cb.live_seat_from_taxonomy()
        if len(expected) == 1:
            assert seat == expected[0]
        else:
            assert seat is None

    def test_module_hardcodes_no_variant_id_list(self):
        src = (REPO_ROOT / "scripts" / "cndr_benchmark.py").read_text(encoding="utf-8")
        for bad in ('"bl", "b", "c"', "'bl', 'b', 'c'", '["bl",'):
            assert bad not in src, f"hardcoded fleet list {bad!r} reintroduced"


# ------------------------------------------------------------------ non-gating

class TestNeverGates:
    def test_main_returns_zero_even_when_everything_is_unavailable(
            self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(cb, "CACHE_PATH", tmp_path / "absent.csv")
        monkeypatch.setattr(cb, "fetch_cndr", lambda *a, **k: None)
        monkeypatch.setattr(cb, "REPO_ROOT", tmp_path)
        rc = cb.main(["--variant", "nonexistent"])
        assert rc == 0, "a benchmark must never fail the unit that gates real money"
        out = capsys.readouterr().out
        assert "UNAVAILABLE" in out and "UNAUDITABLE" in out

    def test_caveats_ride_along_with_every_report(self, tmp_path):
        rep = cb.build_report("g", None, "UNAVAILABLE: x", None, "NO DATA", None)
        assert "UPPER BOUND" in rep["caveats"]
        assert "BACKTEST" in rep["caveats"]
        assert "MONTHLY" in cb.render(rep)

    def test_json_mode_is_valid_json(self, tmp_path, monkeypatch, capsys):
        import json
        monkeypatch.setattr(cb, "CACHE_PATH", tmp_path / "absent.csv")
        monkeypatch.setattr(cb, "fetch_cndr", lambda *a, **k: None)
        monkeypatch.setattr(cb, "REPO_ROOT", tmp_path)
        cb.main(["--variant", "x", "--json"])
        json.loads(capsys.readouterr().out)

    def test_fetch_failure_returns_none_rather_than_raising(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("network down")
        monkeypatch.setattr(cb.urllib.request, "urlopen", boom)
        assert cb.fetch_cndr() is None


# ------------------------------------------------------- nightly unit wiring

UNIT = REPO_ROOT / "deploy" / "calypso_health_checks.service"


class TestNightlyUnitWiring:
    """The unit must run the benchmark, and must run it NON-GATING.

    A benchmark that can fail the unit deciding when real money may start is
    worse than no benchmark: it would make an external HTTP endpoint a
    dependency of the go-live gate.
    """

    def _exec_lines(self):
        return [ln.strip() for ln in UNIT.read_text(encoding="utf-8").splitlines()
                if ln.startswith("ExecStart=")]

    def test_the_unit_runs_the_benchmark(self):
        assert any("scripts.cndr_benchmark" in ln for ln in self._exec_lines())

    def test_the_benchmark_is_non_gating(self):
        line = next(ln for ln in self._exec_lines() if "cndr_benchmark" in ln)
        assert line.startswith("ExecStart=-"), (
            "missing the '-' prefix: a Cboe outage would fail the unit that "
            "gates real money")

    def test_the_gating_audit_is_still_last(self):
        """Type=oneshot takes the LAST ExecStart's code as the unit's code."""
        lines = self._exec_lines()
        assert "audit_fleet_correctness" in lines[-1]
        assert not lines[-1].startswith("ExecStart=-"), (
            "the correctness audit must stay gating")

    def test_the_benchmark_runs_before_the_gating_audit(self):
        lines = self._exec_lines()
        bench = next(i for i, ln in enumerate(lines) if "cndr_benchmark" in ln)
        gate = next(i for i, ln in enumerate(lines) if "audit_fleet_correctness" in ln)
        assert bench < gate

    def test_the_cache_lives_inside_the_units_writable_path(self):
        """data/benchmarks/ must sit under the one ReadWritePaths grant."""
        text = UNIT.read_text(encoding="utf-8")
        assert "ReadWritePaths=/opt/calypso/data" in text
        assert cb.CACHE_PATH.parent.name == "benchmarks"
        assert cb.CACHE_PATH.parent.parent.name == "data"

    def test_the_benchmark_is_not_passed_a_capital_figure(self):
        line = next(ln for ln in self._exec_lines() if "cndr_benchmark" in ln)
        assert "--capital" not in line, (
            "daily_summaries records no capital base; a figure here would be "
            "invented and the comparison fabricated")
