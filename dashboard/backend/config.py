"""Dashboard configuration via environment variables with sensible defaults."""

from pathlib import Path
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Base path for CALYPSO installation (dashboard reads HYDRA's data from here)
    calypso_root: Path = Path("/opt/calypso")

    # ── LAST-RESORT FALLBACKS for the main page / WebSocket / widget ─────
    #
    # THESE ARE NOT "THE PRIMARY". Every one of them is reached only when the
    # live seat has no `variant_<seat>_<field>` of its own — which, for a
    # registered variant, never happens. The real resolution is dynamic and
    # follows a live-seat swap with no code change:
    #
    #     variant_readers.live_seat_id() -> _seat_field(...) -> variant_<seat>_*
    #
    # REWRITTEN 2026-09-18, because the comment here had become a palimpsest of
    # three eras contradicting each other — "the operator made variant C the LIVE
    # canonical strategy" sat directly above "2026-07-24: live seat swapped C->B"
    # — while the values below still named C, two months after C became a dry-run
    # shadow. A stale fallback is survivable; a comment that asserts a stale fact
    # in the present tense is how the next reader gets it wrong.
    #
    # They now name the CURRENT live seat (B), matching primary_label, so nothing
    # in this block contradicts anything else in it. That alignment is not left to
    # diligence: test_dashboard_fallback_paths_track_the_live_seat asserts these
    # agree with the taxonomy's declared live seat, so the next swap FAILS LOUDLY
    # here instead of rotting quietly for two months the way this block did.
    #
    # `primary_label` is the fallback header label; the header actually shows
    # live_label() (the live seat's variant_*_label).
    # Leads with the seat's DISPLAY NAME, which is the convention the previous
    # seat satisfied only because its display_name happened to be the single
    # letter "B". test_the_fallback_label_names_the_live_seat asserts the
    # prefix, so an id-first label ("G · LIVE …") fails it.
    primary_label: str = "Strangle (0DTE Naked) · LIVE — undefined risk, 1 contract"
    bot_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_g.json")
    hydra_state_file: Path = Path("/opt/calypso/data/variant_g/hydra_state.json")
    hydra_metrics_file: Path = Path("/opt/calypso/data/variant_g/hydra_metrics.json")
    backtesting_db: Path = Path("/opt/calypso/data/variant_g/backtesting.db")
    position_registry_file: Path = Path("/opt/calypso/data/position_registry.json")

    # Fallback log file — the live seat's, per the note above.
    hydra_log_file: Path = Path("/opt/calypso/logs/hydra_variant_g/bot.log")

    # ── MARKET-DATA (SPX/VIX price chart) source ─────────────────────────
    # The SPX/VIX price chart is ACCOUNT-AGNOSTIC — every variant watches the SAME
    # S&P 500 index, so the candle chart comes from the DENSEST recorder, entirely
    # independently of which variant holds the live seat. Variant A samples ~4-8
    # ticks/min (real candle bodies + wicks); a ~1-tick/min recorder collapses every
    # 1-min bar to a flat doji (the "spare crosses" look). Override with
    # DASHBOARD_MARKET_DATA_DB / DASHBOARD_MARKET_LOG_FILE if A is ever retired
    # (point at whichever variant samples densest).
    #
    # THIS PIN IS DELIBERATE AND MUST NOT BE ROUTED THROUGH live_seat_id(): it is
    # chosen for SAMPLING DENSITY, not for whose account the data belongs to. It is
    # the one variant-pinned reader in the dashboard that is correct as a pin.
    #
    # If this source has no data, the chart falls back to the LIVE SEAT's own
    # sparser ticks (resolved per request — see routers/market.py) and the frontend
    # renders a clean line instead of crosses, never broken-looking.
    market_data_db: Path = Path("/opt/calypso/data/backtesting.db")
    market_log_file: Path = Path("/opt/calypso/logs/hydra/bot.log")

    # Comparison mode (head-to-head dry-run experiment).
    # When comparison_mode_enabled = True, the dashboard exposes:
    #   - /api/variants/* endpoints reading each variant's parallel state/metrics/db
    #   - /comparison page in the SPA (hidden from nav otherwise)
    # Each non-A variant is a second HYDRA process running in dry mode with a
    # different config (config_variant_<id>.json), writing to data/variant_<id>/.
    # The router builds its registry by enumerating variant_<id>_state_file fields
    # below — to add a variant D, add 5 fields here and the router picks it up.
    comparison_mode_enabled: bool = False

    # Variant A — baseline HYDRA (75pt MKT-027). 2026-06-02: demoted to a
    # DRY-RUN SHADOW (records to its own DB only; Sheets + alerts off). Now an
    # EXPLICIT variant pointing at the canonical data/hydra_* + logs/hydra/
    # paths (it was special-cased to the main paths before C became primary).
    variant_a_label: str = "A (baseline 75pt · dry-run shadow)"
    variant_a_state_file: Path = Path("/opt/calypso/data/hydra_state.json")
    variant_a_metrics_file: Path = Path("/opt/calypso/data/hydra_metrics.json")
    variant_a_backtesting_db: Path = Path("/opt/calypso/data/backtesting.db")
    variant_a_log_file: Path = Path("/opt/calypso/logs/hydra/bot.log")
    variant_a_config_file: Path = Path("/opt/calypso/bots/hydra/config/config.json")

    # Variant B — Brandon Trojan Horse stack with NARROW 5/10pt widths (same
    # as C) at 10c, on a 7-slot entry grid (09:45 / 10:15 / 10:45 / 11:15 /
    # 11:45 / 12:15 / 12:45) — the HIGH-CADENCE variant vs C's 3 slots.
    # (History: originally 7-slot × 15c; trimmed to a 4-slot grid 2026-05-13 on
    # commission-drag concerns, then re-widened back to the full 7-slot grid —
    # so the old "4-slot" label was stale, corrected 2026-07-14.) Brandon TP /
    # GEX adjuster (peak-localized SKIP) / GEX breach exit / defensive overlay
    # all LIVE; HYDRA stop runs in shadow mode only.
    variant_b_state_file: Path = Path("/opt/calypso/data/variant_b/hydra_state.json")
    variant_b_metrics_file: Path = Path("/opt/calypso/data/variant_b/hydra_metrics.json")
    variant_b_backtesting_db: Path = Path("/opt/calypso/data/variant_b/backtesting.db")
    variant_b_log_file: Path = Path("/opt/calypso/logs/hydra_variant_b/bot.log")
    variant_b_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_b.json")
    variant_b_label: str = "B-A · shadow (Brandon narrow, 09:45-12:45 grid)"
    # ── variant bl — THE LIVE PAPER SEAT since 2026-10-09 ──────────────────
    # Displayed as "B"; the id stays `bl` so variant_b's 110 days of history,
    # DB, metrics and the agents' read_db pointer are not orphaned. pydantic
    # bans extras, so every one of these is REQUIRED — an omission is a hard
    # ValueError at setattr and the dashboard refuses to start.
    variant_bl_state_file: Path = Path("/opt/calypso/data/variant_bl/hydra_state.json")
    variant_bl_metrics_file: Path = Path("/opt/calypso/data/variant_bl/hydra_metrics.json")
    variant_bl_backtesting_db: Path = Path("/opt/calypso/data/variant_bl/backtesting.db")
    variant_bl_log_file: Path = Path("/opt/calypso/logs/hydra_variant_bl/bot.log")
    variant_bl_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_bl.json")
    variant_bl_label: str = "B (Brandon narrow, 12:15-14:45 grid · dry-run shadow)"

    # Variant BM ("B, money") — the SAME Brandon strategy B runs, against the FUNDED
    # account via calypso-broker-live on :8789. account_kind="live_money" in the taxonomy;
    # ships dry_run=true, because going live is a deliberate operator flip.
    #
    # THESE FIELDS ARE NOT OPTIONAL PLUMBING. Settings is a pydantic model with `extra`
    # disallowed, so a variant with no fields here cannot be introduced by the taxonomy
    # alone — and the failure is SILENT in the dangerous direction: the seat resolver
    # simply skips the id and the real-money variant becomes invisible to
    # live_money_seat_id(), reader_for(), the WS broadcaster and the agent suite. That is
    # exactly the branch of LIVE_MONEY_ARCHITECTURE.md §3.2 where the real-money bot is
    # never followed by anything. Surfaced by a test fixture, not by reading.
    variant_bm_state_file: Path = Path("/opt/calypso/data/variant_bm/hydra_state.json")
    variant_bm_metrics_file: Path = Path("/opt/calypso/data/variant_bm/hydra_metrics.json")
    variant_bm_backtesting_db: Path = Path("/opt/calypso/data/variant_bm/backtesting.db")
    variant_bm_log_file: Path = Path("/opt/calypso/logs/hydra_variant_bm/bot.log")
    variant_bm_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_bm.json")
    variant_bm_label: str = "BM · REAL MONEY (Brandon narrow, 1 contract)"
    # Empty until the seat has a go-live date, exactly like a fresh variant. Missing it
    # broke CI's fixture generator, which iterates EVERY taxonomy variant and assigns
    # variant_<id>_baseline_date — the same pydantic `extra`-ban this block warns about,
    # caught one field short. The completeness check is now derived rather than
    # hand-listed (test_bm_variant_2026_09_18.py).
    variant_bm_baseline_date: str = ""

    # Variant C — Brandon Trojan Horse stack + Brandon's narrow 5/10pt spreads.
    # Same Brandon stack as B; only spread width differs (narrow_spread.enabled=true
    # overrides MKT-027 with 5pt at VIX<22, 10pt at VIX>=22).
    variant_c_state_file: Path = Path("/opt/calypso/data/variant_c/hydra_state.json")
    variant_c_metrics_file: Path = Path("/opt/calypso/data/variant_c/hydra_metrics.json")
    variant_c_backtesting_db: Path = Path("/opt/calypso/data/variant_c/backtesting.db")
    variant_c_log_file: Path = Path("/opt/calypso/logs/hydra_variant_c/bot.log")
    variant_c_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_c.json")
    variant_c_label: str = "C (Brandon narrow 5/10pt · dry-run sim)"

    # ── Variant D — Strategy D "DC Time Machine" (PRE-STAGED, not yet active) ──
    # Paths defined here so Phase 7 (D-aware rendering) is a small diff, but 'd'
    # is intentionally NOT in _VARIANT_IDS (routers/variants.py) yet: D is a
    # multi-day net-DEBIT double calendar that the current IC-shaped comparison
    # would render as a credit + a fabricated width. Activate in Phase 7.
    variant_d_state_file: Path = Path("/opt/calypso/data/variant_d/hydra_state.json")
    variant_d_metrics_file: Path = Path("/opt/calypso/data/variant_d/hydra_metrics.json")
    # NOTE: this is D's MARKET-TICK DB (shared DataRecorder), for the variant
    # framework if 'd' is ever added to _VARIANT_IDS. D's CALENDAR tables live in
    # a SEPARATE file, data/variant_d/dc_calendar.db, surfaced via /api/dc/status
    # (routers/dc.py), NOT through this field.
    variant_d_backtesting_db: Path = Path("/opt/calypso/data/variant_d/backtesting.db")
    variant_d_log_file: Path = Path("/opt/calypso/logs/hydra_variant_d/bot.log")
    variant_d_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_d.json")
    variant_d_label: str = "D (DC Time Machine · multi-day · dry-run scaffold)"

    # ── Variant E — SPY Double Calendar (PRE-STAGED, not yet active) ──────────
    # Second multi-day net-DEBIT calendar strategy (sibling of D). Like D it is
    # intentionally NOT in _VARIANT_IDS (routers/variants.py) — the IC-shaped
    # /api/variants comparison would mis-render a debit calendar as a credit.
    # The /api/strategies group endpoints (calendar_multiday) serve E + D via
    # the shape-distinct DCDBReader instead. Paths mirror variant_d_* under
    # data/variant_e/. Its CALENDAR tables live in a SEPARATE file,
    # data/variant_e/dc_calendar.db (sibling of D's), surfaced via the calendar
    # group payload — NOT through the backtesting_db field (that's the shared
    # DataRecorder market-tick DB, kept for framework symmetry only).
    variant_e_state_file: Path = Path("/opt/calypso/data/variant_e/hydra_state.json")
    variant_e_metrics_file: Path = Path("/opt/calypso/data/variant_e/hydra_metrics.json")
    variant_e_backtesting_db: Path = Path("/opt/calypso/data/variant_e/backtesting.db")
    variant_e_log_file: Path = Path("/opt/calypso/logs/hydra_variant_e/bot.log")
    variant_e_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_e.json")
    variant_e_label: str = "E (SPY Double Calendar · multi-day · dry-run scaffold)"

    # ── Variant F — Ghauri 0DTE Mean Reversion Credit Spreads (dry-run-locked) ─
    # A 0DTE credit-vertical strategy (structure_family="iron_condor" in the
    # taxonomy, matching B/C's own one-sided-entry convention), NOT a calendar —
    # unlike D/E it's served correctly by the existing ic_state reader with zero
    # new dashboard code. Still intentionally NOT in _VARIANT_IDS
    # (routers/variants.py) — that list is deliberately closed (D/E are excluded
    # the same way); F is fully served by the taxonomy-driven /api/strategies
    # router via this settings block alone.
    variant_f_state_file: Path = Path("/opt/calypso/data/variant_f/hydra_state.json")
    variant_f_metrics_file: Path = Path("/opt/calypso/data/variant_f/hydra_metrics.json")
    variant_f_backtesting_db: Path = Path("/opt/calypso/data/variant_f/backtesting.db")
    variant_f_log_file: Path = Path("/opt/calypso/logs/hydra_variant_f/bot.log")
    variant_f_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_f.json")
    variant_f_label: str = "F (Ghauri Mean Reversion · 0DTE · dry-run-locked)"

    # ── Variant G — 0DTE SPX Strangle, undefined-risk (dry-run-locked) ────────
    # structure_family="strangle" in the taxonomy (a genuinely new value, NOT a
    # reuse of "iron_condor" like F — a strangle's legs are ALWAYS naked, no
    # long wings, unlike F's true one-sided IC subset). data_kind still resolves
    # to ic_state (same HydraIronCondorEntry shape as A/B/C/F), so it's served
    # by the existing reader with zero new dashboard code — it just doesn't
    # claim History/Analytics capabilities that assume real IC wings exist.
    # group_id="undefined_risk_0dte" is a solo, non-comparable group (see its
    # GroupMeta) — no group-comparison renderer exists for it yet, deliberately.
    # Also intentionally NOT in _VARIANT_IDS (routers/variants.py), same as F.
    variant_g_state_file: Path = Path("/opt/calypso/data/variant_g/hydra_state.json")
    variant_g_metrics_file: Path = Path("/opt/calypso/data/variant_g/hydra_metrics.json")
    variant_g_backtesting_db: Path = Path("/opt/calypso/data/variant_g/backtesting.db")
    variant_g_log_file: Path = Path("/opt/calypso/logs/hydra_variant_g/bot.log")
    variant_g_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_g.json")
    variant_g_label: str = "Strangle (0DTE Naked) · LIVE — undefined risk, 1 contract"

    # Variant GF — the FOMC-event shadow of G (added 2026-12-07). Identical
    # strategy to G apart from fomc_announcement_skip=false; permanently dry-run.
    variant_gf_state_file: Path = Path("/opt/calypso/data/variant_gf/hydra_state.json")
    variant_gf_metrics_file: Path = Path("/opt/calypso/data/variant_gf/hydra_metrics.json")
    variant_gf_backtesting_db: Path = Path("/opt/calypso/data/variant_gf/backtesting.db")
    variant_gf_log_file: Path = Path("/opt/calypso/logs/hydra_variant_gf/bot.log")
    variant_gf_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_gf.json")
    variant_gf_label: str = "GF (0DTE Strangle · FOMC shadow of G · dry-run)"

    # ── Variant H — 0DTE SPX LONG strangle, net DEBIT (dry-run-locked scaffold) ─
    # The structural mirror of G: same two legs, opposite sign. G sells the
    # strangle, H buys it — so H is the fleet's only long-gamma, short-theta,
    # net-debit-AND-theta-negative strategy (D/E are net debit but theta-POSITIVE).
    # group_id="long_gamma_0dte" carries pnl_shape="debit", which means
    # routers/variants.py::_readable_ids() excludes H from the IC comparison
    # readers automatically — the same mechanism that has always excluded D/E,
    # and the reason no hand-maintained exclusion is needed here. Its entries are
    # NOT IC-shaped: "expired worthless" is H's MAXIMUM LOSS, not its profit, so
    # any IC-shaped renderer would invert the sign of everything it displayed.
    # Step 1 scaffold — registered and inert, no entry logic yet. See
    # docs/LONG_STRANGLE_STRATEGY_SPECIFICATION.md.
    variant_h_state_file: Path = Path("/opt/calypso/data/variant_h/hydra_state.json")
    variant_h_metrics_file: Path = Path("/opt/calypso/data/variant_h/hydra_metrics.json")
    variant_h_backtesting_db: Path = Path("/opt/calypso/data/variant_h/backtesting.db")
    variant_h_log_file: Path = Path("/opt/calypso/logs/hydra_variant_h/bot.log")
    variant_h_config_file: Path = Path("/opt/calypso/bots/hydra/config/config_variant_h.json")
    variant_h_label: str = "H (0DTE Long Strangle · long gamma · dry-run-locked)"
    # Empty = full history; H first ran 2026-09-23 and has no record to rebase.
    # MISSING THIS BROKE CI ON EVERY PUSH FROM 2026-09-23 10:31 UTC ONWARD —
    # scripts/make_synthetic_fixtures.py assigns variant_<id>_baseline_date for
    # EVERY taxonomy variant, and pydantic's extra-ban makes a missing field a
    # hard ValueError at setattr, not a soft default. The identical omission hit
    # variant bm on 2026-09-18; the guard added then checked bm ALONE, so it
    # could not catch h. It is now derived across every taxonomy variant
    # (test_bm_variant_2026_09_18.py).
    variant_h_baseline_date: str = ""

    # ── Cumulative track-record BASELINE (rebase the cumulative to a date) ────
    # 2026-06-04: every cumulative figure (the single P&L card + the Comparison
    # lifetime totals + the running-cumulative curves) is summed from each
    # variant's `daily_summaries` table over ALL history. But that history is
    # mostly DRY-RUN simulation (A & B have NEVER traded live; C only since
    # 2026-06-04) and is contaminated by phantom/duplicate rows — and the
    # variants started on different dates, so their lifetime totals aren't
    # comparable. These fields rebase the cumulative SUMS + running curves to a
    # chosen start date (WHERE date >= baseline), zeroing prior history. Empty
    # string = full history (unchanged / backwards-compatible). NO DB mutation —
    # the History/calendar pages stay UNFILTERED so prior days remain visible.
    # `baseline_date` rebases the PRIMARY (C) card/WS; the per-variant fields
    # rebase each variant's Comparison curve + lifetime total independently.
    # Set via DASHBOARD_BASELINE_DATE / DASHBOARD_VARIANT_{A,B,C}_BASELINE_DATE
    # (ISO YYYY-MM-DD).
    baseline_date: str = ""
    variant_a_baseline_date: str = ""
    variant_bl_baseline_date: str = "2026-10-09"  # took the live seat today; no prior history
    variant_b_baseline_date: str = "2026-07-24"  # B went live 2026-07-24; hide pre-live dry-run history from the cumulative card
    variant_c_baseline_date: str = "2026-06-11"  # C's live-history baseline (was the global default); used when C is the live seat
    # D & E (calendars): the dashboard hides every calendar ENTERED before the
    # baseline (so a pre-fix calendar can't reappear by closing later). NO DB
    # mutation — raw rows are preserved for the D/E validation work; only the view
    # is culled. Override via DASHBOARD_VARIANT_{D,E}_BASELINE_DATE.
    #
    # D = 2026-07-11 (2026-07-10): D's earlier data is misleading on THREE counts.
    # (a) pre-cfc6027 (<= 07-02) rows are born-at--20% valuation artifacts that
    # instantly tripped the -20% stop; (b) days through 07-09 were priced with the
    # full-touch fill model (dry_run_fill_model unset => 1.0), booking the full
    # ~$170 round-trip spread as a loss on a ~6-hour hold (73% of the -$960); the
    # fill model was calibrated to 0.5 on 07-09. (c) 07-10 then got hit by a
    # crossed-quote spike (long call mid 15.0 < short call 24.0 => calendar value
    # -$2,550 => phantom -20% stop for -$797), fixed by the mark-sanity guard
    # (commit a1678ce). So 07-11 is D's first session with BOTH the calibrated fill
    # model AND the mark guard — the true clean start. See memory
    # d_fill_model_and_sameday_close.
    #
    # E = 2026-07-07 (first day on real-time SPY via the Network B feed). NOTE: E's
    # dry_run_fill_model is ALSO unset (full touch) — milder (tighter SPY spreads,
    # and E HOLDS multi-day so the spread amortizes instead of repeating daily) and
    # E has zero completed trades, but worth calibrating before grading its edge.
    variant_d_baseline_date: str = "2026-07-11"
    # 2026-09-24: moved from "2026-07-07" to E's FIDELITY EPOCH. Its low-IV gate
    # changed from an absolute VIX cutoff to the percentile its source describes,
    # which decides WHICH DAYS IT TRADES AT ALL — so the earlier days belong to a
    # different strategy. Mirrors strategy.metrics_epoch_date in the bot config;
    # the two must move together or the dashboard and the bot will disagree about
    # the same lifetime number.
    variant_e_baseline_date: str = "2026-09-24"
    variant_f_baseline_date: str = ""  # empty = full history; F has no trading history yet
    # G took the live paper seat 2026-12-11. Deliberately still EMPTY (= full
    # history): G has no metrics_epoch_date, so its 73-day dry-run record from
    # 2026-08-27 is continuous with its live record and is the baseline the
    # live fills are measured against. Setting a baseline here would hide the
    # comparison the promotion exists to make.
    variant_g_baseline_date: str = ""
    variant_gf_baseline_date: str = ""  # empty = full history; GF starts fresh 2026-12-07

    # Agent intel directories
    agent_intel_dir: Path = Path("/opt/calypso/intel")

    # ── Dashboard accounts (separate, read-write DB — never mixed with bot data) ──
    # Real per-person login (username + bcrypt password + TOTP 2FA), replacing the
    # old single-shared DASHBOARD_API_KEY. See dashboard/backend/services/auth_db.py
    # + routers/auth.py. Managed via scripts/manage_dashboard_users.py (SSH/CLI,
    # not a web admin panel). If the users table is empty, auth is a no-op
    # (local-dev convenience, same posture the old empty-api_key had) — logs a
    # loud warning. On the VM there is always >=1 account once bootstrapped.
    dashboard_auth_db: Path = Path("/opt/calypso/dashboard/dashboard_auth.db")
    session_idle_timeout_hours: float = 12.0
    session_absolute_max_days: float = 30.0
    login_lockout_threshold: int = 5
    login_lockout_minutes: float = 15.0
    # Session cookie requires HTTPS by default (Secure flag). Only disable for
    # local http:// dev testing via DASHBOARD_SESSION_COOKIE_SECURE=false.
    session_cookie_secure: bool = True
    # Fail CLOSED (refuse to start) if zero accounts exist, instead of the
    # dev-mode no-op posture. Off by default (keeps local dev frictionless).
    # MUST be set true on the VM (found in review: without this, a cold-deploy
    # race — service starts before the first `manage_dashboard_users.py add`
    # runs — or a misconfigured dashboard_auth_db path silently serves the
    # public dashboard with NO login gate at all, logged only as a WARNING).
    require_accounts_configured: bool = False

    # Polling intervals (seconds)
    state_poll_interval: float = 1.0
    metrics_poll_interval: float = 10.0
    db_poll_interval: float = 30.0
    log_poll_interval: float = 2.0
    market_status_interval: float = 60.0

    # WebSocket
    ws_heartbeat_interval: float = 25.0

    # Server
    host: str = "127.0.0.1"
    port: int = 8001
    cors_origins: list[str] = [
        "http://localhost:5173",
        "http://localhost:8080",
        "http://35.231.243.156:8080",
        "https://domytrade.com",
        "https://www.domytrade.com",
    ]

    model_config = {"env_prefix": "DASHBOARD_", "env_file": ".env", "extra": "ignore"}


settings = Settings()
