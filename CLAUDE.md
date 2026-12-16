# CALYPSO — HYDRA on Interactive Brokers

> **🧭 New here / Claude session continuing prior work?** Read [`docs/NEXT_STEPS.md`](docs/NEXT_STEPS.md) **§A-dec** FIRST (then §A-nov, then §A-oct) —
> it is the one-screen current state (what is deployed, what is deployed but UNVERIFIED, what is next, what is
> blocked on the operator, and the go-live gate board), and it CORRECTS §A-pent's plan.
> ⚠️ **This line said "§A-nov" until 2026-12-14, "§A-oct" until 2026-12-07, and "§A0" until 2026-11-22 — and §A0 is the 2026-09-19 snapshot, kept for HISTORY.**
> **Twice this pointer was left behind by the section it points at**, which is the same defect
> class, in the same line, three weeks apart: whoever adds a §A-* section must update THIS line in the
> same commit. ✅ **§A-dec (2026-12-14, the G live-seat swap) was added WITH this line, in the same
> commit — the rule held for the first time.**
> The entry point into the whole project pointed at a two-month-old section, so every session (including
> the ones that wrote the newer sections) was being sent to stale state first. §A-ter is the live-seat
> session log but **stops at 2026-09-21 and is B-era**; the `bl`- and `g`-era record is `daily_summaries` and the
> trading journal. Then read
> [`docs/migration/PROJECT_STATUS.md`](docs/migration/PROJECT_STATUS.md). It's the single-source-of-truth for *current project state* (what's been done, what's in flight, what's blocked on external gates). THIS file (`CLAUDE.md`) is the *operator reference* (what the bot does, how to deploy, how to troubleshoot). Different purposes — read the status doc first so you know whether to act or wait.

> **Branch state (this branch only — `hydra-ibkr-standalone`).**
> Bot: **HYDRA** v`2.0.0-rc.1` (IBKR-standalone). Broker: **Interactive Brokers Web API** (ibind OAuth 1.0a, no gateway). Account: **paper only** on this branch — there is no live-money path. The legacy Saxo Bank integration plus the 4 sibling bots (Iron Fly, Delta Neutral, Rolling Put Diagonal, MEIC) are **deleted on this branch** (commits P5a + P5b removed `bots/iron_fly_0dte/`, `bots/delta_neutral/`, `bots/rolling_put_diagonal/`, and `bots/meic/` from the tree — `git ls-tree HEAD bots/` shows only `__init__.py` + `hydra/`). Pre-migration code is preserved on `main` where the same 4 bots live as kill-switched (`DISABLED_FOR_SAFETY=True`) modules. Migration history lives in [`docs/migration/`](docs/migration/).

---

## CRITICAL: Bot Control Warning

**NEVER use `kill` or `pkill` to stop bots!** All services have `Restart=always` with `RestartSec=30`. Killing a bot will cause it to auto-restart in 30 seconds. **ALWAYS use `systemctl stop`** to properly stop a bot.

---

## CRITICAL: Paper-Only Branch

This branch trades the IBKR **paper account** only. The systemd unit's `LoadCredentialEncrypted=` directives reference paper credentials. The legacy `--live` CLI flag is a no-op (logs a NOTE on startup). The `IBClient.is_paper` property is `True` for the loaded credentials. Do not flip any of these to live without:

1. Issuing a separate IBKR live-OAuth keypair
2. Re-encrypting credentials with `systemd-creds encrypt` for live
3. Updating the env name in `load_credentials("live")` call sites
4. Approval — this is not a config flip

---

## CRITICAL: Shared Code Change Policy

**Before modifying any code in `shared/`, STOP and consider:**

1. **What does HYDRA actually use?** Check with `grep -rn "function_name" bots/hydra/ shared/`.
2. **Is this change surgical or broad?** Fix the specific bug, don't "improve" surrounding code.
3. **Will it survive the ibind upgrade path?** Anything that depends on internal ibind shapes should have a regression test.

The 4 sibling bots (Iron Fly, Delta Neutral, Rolling Put Diagonal, MEIC) were **deleted on this branch** (P5a + P5b commits). They live on `main` as kill-switched (`DISABLED_FOR_SAFETY=True` + `_check_disabled_kill_switch()` at module top, added in v1.24.0) for back-compat / future restoration. On this branch they cannot be `systemctl start`ed because the unit files and module dirs no longer exist.

---

## Project Overview

CALYPSO on this branch is a multi-strategy 0DTE/multi-day options trading bot (**HYDRA**) running on a Google Cloud VM, talking to IBKR via the Web API. It runs two cohorts of strategies — **0DTE SPX iron-condor strategies A/B/C** and **multi-day net-debit calendar strategies D/E** — clustered by `shared/strategy_taxonomy.py` into **2 comparability groups** (`ic_0dte` = credit; `calendar_multiday` = debit) so that only structurally-comparable strategies share a P&L axis / leaderboard. Stack:

- **Broker:** Interactive Brokers Client Portal Web API via [`ibind`](https://github.com/Voyz/ibind) 0.1.23 (OAuth 1.0a, no gateway/container)
- **Credentials:** systemd `LoadCredentialEncrypted=` (TPM- or host-key-bound .cred files in `/etc/calypso/ibkr/`). No `token_keeper`-style refresh service is needed — OAuth 1.0a is unattended; the live session token rotates cryptographically and the morning re-auth gate handles the 01:00 ET daily reset.
- **Google Sheets** for trade logging and post-settlement dashboards
- **Pub/Sub + Cloud Functions** for Telegram/Email alerts (Telegram Bot API + Gmail)
- **Polygon Options Starter** for the GEX-based Brandon variants (B/C)

### Codebase Structure

```
bots/
  __init__.py
  hydra/                      # the ONLY bot dir on this branch — sibling bot dirs were deleted in P5a/P5b
    main.py                   # entry point, monitoring loop, signal handlers
    registry.py               # strategy-name → "module:Class" registry (hydra/brandon/double_calendar/spy_double_calendar/strangle)
    strategy.py               # HydraStrategy subclass (IBKR-aware overrides) — A's strategy
    base_strategy.py          # MEICStrategy (HYDRA-owned base, IBKR-native; F1–F7 ports applied)
    brandon/                  # Brandon Trojan Horse variants (B/C only)
    calendar_strategy_base.py # CalendarStrategyBase — shared two-expiry data layer for D + E (dry-run-locked)
    calendar_entry.py         # calendar-leg entry dataclass (D/E)
    calendar_chain.py         # calendar chain/expiry-pair helpers (D/E)
    double_calendar_strategy.py     # D "DC Time Machine" (registry double_calendar, multi-day SPX net-debit; subclasses CalendarStrategyBase)
    spy_double_calendar_strategy.py # E "SPY Double Calendar" (registry spy_double_calendar, class SpyDoubleCalendarStrategy, BOT_NAME SPYDC, multi-day SPY net-debit)
    ghauri_strategy.py        # F "Ghauri Mean Reversion" (registry ghauri, class GhauriMeanReversionStrategy — fully self-contained, does NOT reuse HYDRA's scheduled-entry machinery; dry-run-locked)
    strangle_strategy.py      # G "Strangle" (registry strangle, class StrangleStrategy — undefined-risk naked 0DTE strangle, requires_protective_wings=False; dry-run-locked)
    dc_recorder.py            # calendar DataRecorder → isolated dc_calendar.db (separate from the shared backtesting.db)
    dc_status.py              # calendar status renderer (reads dc_open_trades.json sidecar + dc_outcomes)
    config/                   # config.json + config_variant_{b,bl,c,d,e,f,g,gf,h}.json (config.json gitignored)
  # On `main` only: iron_fly_0dte/, delta_neutral/, rolling_put_diagonal/, meic/
  # (kill-switched there). NOT on this branch. D/E are calendar SUBCLASSES inside
  # bots/hydra/ (CalendarStrategyBase), NOT restored sibling bots.

shared/
  strategy_taxonomy.py        # SINGLE SOURCE OF TRUTH — StrategyMeta/GroupMeta: which variants exist, their group + comparability + status
  ib_client.py                # IBClient — OAuth + REST + write path + reconcile (Saxo replacement)
  ib_oauth.py                 # credentials loader; reads $CREDENTIALS_DIRECTORY OR env vars
  ib_retry.py                 # RetryPolicy + per-family CircuitBreaker (oauth/session/portfolio/market/orders)
  ib_streaming.py             # StreamingManager (lazy IbkrWsClient wrapper — REST-only by default)
  ib_reconcile.py             # conid→quantity reconciliation primitives
  logger_service.py           # Google Sheets / trade-logging (timeout-protected)
  config_loader.py            # JSON config + Secret Manager
  market_hours.py             # is_market_open / is_early_close_day / get_us_market_time
  event_calendar.py           # FOMC + economic calendar (single source of truth)
  secret_manager.py           # GCP Secret Manager
  external_price_feed.py      # Yahoo Finance fallback for VIX (still used as last-resort)
  technical_indicators.py     # EMA / ROC / ATR
  alert_service.py            # Telegram/Email via Pub/Sub
  position_registry.py        # vestigial on IBKR (always empty); kept for multi-bot legacy

# Dead-on-this-branch (kept for back-compat with main, never loaded by HYDRA):
  token_coordinator.py        # used to coordinate Saxo OAuth refresh; HYDRA doesn't use Saxo
services/token_keeper/        # Saxo-only service; do NOT start on this branch

services/                     # standalone services
  homer/                      # HYDRA Trading Journal writer (active)
  hermes/                     # daily execution analyst (active)
  apollo/                     # pre-market scout (active)
  clio/                       # weekly strategy analyst (active)
  argus/                      # health monitor (active)
  token_keeper/               # Saxo-only — DEAD on this branch

dashboard/                    # HYDRA dashboard (read-only monitoring, v2.0.0)
  backend/                    # FastAPI + WebSocket (port 8001)
  frontend/                   # React 19 + TypeScript + Vite
  scriptable/                 # iOS Scriptable widget

deploy/
  hydra.service               # main bot (LoadCredentialEncrypted= for 6 IBKR creds, sandboxed)
  hydra_variant_bl.service    # dry-run shadow since 2026-12-14 — HELD THE LIVE PAPER SEAT 2026-10-09 → 2026-12-14
                              # (B on a 12:15-14:45 grid). Its live era is the control the G seat is measured against.
  hydra_variant_b.service     # parallel dry-run-shadow instance (now displayed as "B-A"; was the live seat 2026-07-24 → 2026-10-09)
  hydra_variant_c.service     # parallel dry-run instance (Brandon variant C — was live/PRIMARY before the 2026-07-24 swap)
  hydra_variant_d.service     # parallel dry-run-locked instance (D "DC Time Machine", SPX double calendar)
  hydra_variant_e.service     # parallel dry-run-locked instance (E "SPY Double Calendar")
  hydra_variant_f.service     # parallel dry-run-locked instance (F "Ghauri Mean Reversion", 0DTE)
  hydra_variant_g.service     # ⭐ THE LIVE PAPER SEAT since 2026-12-14 (G "Strangle", 0DTE undefined-risk,
                              # 1 contract). ⚠️ The seat is now an UNDEFINED-RISK structure: two naked shorts,
                              # no protective wings, no loss cap. Halt criteria GH1-GH11 live in
                              # docs/migration/G_HALT_CRITERIA.md — B's LIVE_HALT_CRITERIA.md does NOT transfer.
  hydra_variant_h.service     # parallel dry-run-locked instance (H "Long Strangle", 0DTE net-debit LONG gamma)
                              # ⚠️ **H HAS PLACED NOTHING SINCE 2026-09-25.** Measured 2026-10-10 from
                              # its own `ls_skipped` table: 13 days = 2 entries + 11 skips, and **8 of
                              # the 11 are the range-expansion gate**. That gate is COMPOUND — the range
                              # must first COMPRESS (10-day median <= 0.90 x 60-day median) and only then
                              # EXPAND (latest >= 1.10 x narrow median). The compression half has NEVER
                              # been satisfied since 09-28: narrow/baseline has run 97/108/110/112/112/
                              # 112/114/109 % — normal-to-wide, never quiet. The EXPANSION half was often
                              # fine (114-117%), so the skip message "no range expansion" names the half
                              # that passed. Not a bug: the filter is doing exactly what it says, and it
                              # FAILS OPEN by design when unmeasurable.
                              # 🔴 **STALE SINCE 2026-10-09 — the range-expansion gate is NO LONGER
                              # H's blocker.** Since 10-12 every skip has been the **VIX-percentile
                              # proxy**: `_vix_history_db` picked the first database with >=1 VIX close,
                              # and when the live seat moved to `bl` (10-09) it selected bl's new,
                              # nearly-empty DB. H's own `ls_skipped.iv_percentile_n` shows 252 days
                              # through 10-08, then 1,2,3,5,7 — bl's age, counting up — against a
                              # 60-day floor, while variant A held 170. H could not have traded again
                              # until ~January. Fixed 2026-10-20: the resolver now picks the candidate
                              # with the MOST history (immune to new variants / seat moves), with an
                              # operator pin still winning outright.
                              # 🔴 **Consequence for any H figure: the filter landed 2026-09-24
                              # (`6a3eae81`), AFTER both of H's entries (09-24, 09-25). So H's entire
                              # lifetime +$139.80 was earned under rules H no longer runs, and its record
                              # under the CURRENT rules is literally ZERO observations in 8 attempts.
                              # Do not quote +$139.80 / t=1.32 as evidence about H as configured.
                              # ⚠️ H trades **SPY**, not SPX (config: underlying_symbol/trading_class "SPY",
                              # strike_increment 1.0, exchange SMART) — verified against its own fills
                              # 2026-09-28 (entries at 764.69/769.57 while SPX was ~7710). Its systemd unit
                              # description and earlier docs called it "0DTE SPX LONG Strangle", which is
                              # WRONG. This matters for any cross-variant comparison: 1 SPX ~ 10 SPY, so H at
                              # 1 contract is ~1/70th of B at 7 SPX contracts — it is NOT the structural
                              # mirror of G (short SPX strangle) in notional, only in payoff shape.
  IBKR_CREDENTIALS_SETUP.md   # one-time-setup + pre-start verification runbook
  hermes/apollo/clio/homer/argus .service + .timer  # agent timers
  token_keeper.service.disabled-on-this-branch  # Saxo-only — DEAD on this branch

scripts/
  probe_ibkr_market_data.py   # P7 Step 2 — verify real-time data flow (run after credentials toggle)
  probe_ibkr_chain.py         # option chain + qualify_option_strikes probe
  preview_live_entry.py       # see what HYDRA would do right now
  ...                         # see scripts/README.md
```

---

## VM Details

| | |
|---|---|
| **VM name** | `calypso-bot` |
| **Zone** | `us-east1-b` |
| **Project** | `calypso-trading-bot` |
| **Path** | `/opt/calypso` |
| **User** | `calypso` |

---

## HYDRA Bot Details (v2.0.0-rc.1 — IBKR-standalone)

The strategy itself is unchanged across the Saxo→IBKR migration; only the broker integration was rewritten.

### Schedule

**2 base entries per day** at **10:45 ET** and **11:15 ET** (E#1 at 10:15 dropped at ALL VIX levels). Full iron condors or one-sided via MKT-011 credit gate. VIX entry cutoff disabled (`max_vix_entry=999` — neither Tammy nor Sandvand use VIX cutoffs).

Conditional entries: **E7 disabled.** **E6 (14:00)** fires put-only on up-days (≥ 0.25% above session open — Upday-035) or call-only on down-days (≥ 0.25% below open — Downday-035). Down-day check runs first, then up-day; flat days skip E6. **This is variant A behavior. On B/C, E6 — being inherently one-sided — no longer fires** (suppressed by `one_sided_entries_enabled=false`, the require-both-sides change of 2026-07-16; see the Credit Gate note below).

Walk-forward backtest Sharpe 3.282; realistic live Sharpe estimate 2.684 (ThetaData→Saxo calibration applied).

### Anti-Whipsaw Filter
`whipsaw_range_skip_mult = 1.75` — skips entries when intraday range exceeds 1.75× expected move.

### VIX Regime Adaptive (updated 2026-04-17)

Breakpoints `[18.0, 22.0, 28.0]` define 4 zones. The regime ALWAYS overrides the base `min_viable_credit_per_side` ($2.00) and `min_viable_credit_put_side` ($2.75) — those base values are effectively dead.

> ⚠️ **Corrected 2026-09-22: this table is variant A's, and it was presented as the whole
> system's.** B and C run credits **10× lower**, and **B and BM do not cap entries at any VIX
> level.** All six arrays below were read from the live VM configs, not inferred.

**Variant A** (75pt spreads) — the table this section always showed:

| Zone | VIX | Max entries | Entries kept | Min call credit | Min put credit |
|------|------|-------------|--------------|-----------------|----------------|
| 0 | < 18 | 2 (drops E#1) | E#2, E#3 | $1.00 | $1.25 |
| 1 | 18 – 22 | 2 (drops E#1) | E#2, E#3 | $0.50 | $0.75 |
| 2 | 22 – 28 | 2 (drops E#1) | E#2, E#3 | $0.30 | $0.50 |
| 3 | ≥ 28 | 1 (E#3 only) | E#3 | $0.30 | $0.40 |

**Variants B, C and BM** (narrow 5–10pt spreads) — credits are **~10× lower on purpose**, since
credit scales roughly with spread width (the config says so in `_comment_min_credits`):

| Zone | VIX | Min call credit | Min put credit | Max entries — **B / BM** | Max entries — C |
|------|------|-----------------|----------------|---------------------------|-----------------|
| 0 | < 18 | **$0.10** | **$0.15** | **7** | 2 |
| 1 | 18 – 22 | **$0.05** | **$0.10** | **7** | 2 |
| 2 | 22 – 28 | **$0.05** | **$0.05** | **3** | 2 |
| 3 | ≥ 28 | **$0.05** | **$0.05** | **1** | 1 |

✅ **The entry cap EXISTS on B — `max_entries = [7, 7, 3, 1]`** (read from the live VM config
2026-10-07). The full 7-slot grid runs only below VIX 22; it drops to **3** entries in zone 2
(VIX 22–28) and **1** in zone 3 (VIX ≥ 28). C is `[2, 2, 2, 1]`.

> ⚠️ **Corrected 2026-10-07: this said in bold "the entry cap does not exist on B or BM —
> `max_entries = [7, 7, 7, 7]`", called it "$2,800/contract of exposure", and left capping as
> "an open question for Gate 9".** All of that is stale. The cap was applied as a **Tier-1
> mechanism decision** (`docs/DECISION_FRAMEWORK.md` §2 lists `[7,7,3,1]` explicitly: an entry
> cap that lets exposure double when spread width doubles, in a regime never traded, fails the
> "would I make this change if the P&L had come out the other way?" test), and this callout was
> never updated — so the operator reference carried a **red warning about a risk that had
> already been closed**, which is worse than carrying none. Found while grounding an unrelated
> question against the live config. The lesson is the file's own: **read the VM config, never
> this table.**

ℹ️ B's zone-0 put minimum ($0.15/sh) is also the boundary in the **MKT-029 put-fallback** finding
— the fallback admits entries below it, and those 43 entries average −$3.20/contract against
+$27.28 for the rest (p = 0.092, pre-registered decision rule in `docs/NEXT_STEPS.md`).

When the regime applies, `call_credit_floor` / `put_credit_floor` are overwritten to `min_credit − $0.10`. `strategy.py:_apply_vix_regime_overrides()` drops EARLIEST entries when capped (keeps best-performing E#3 at 11:15).

### Strike Selection

- **Wider Starting OTM (MKT-024) — tuned 2026-04-30:** Calls **2.5×**, puts **2.75×** the VIX-adjusted OTM distance, hard-clamped to **180pt**. MKT-020/022 scan inward from there.
- **VIX-Scaled Spread Width (MKT-027):** `round(VIX × 6.0 / 5) × 5`, floor 25pt, cap 75pt on the live VM (`max_spread_width` in the gitignored, VM-local `config.json` — verified against a real 2026-08-28 entry; `config.json.template`'s checked-in sample value of 110pt is a stale default, not what's actually deployed).
- **Progressive OTM Tightening (MKT-020 Calls / MKT-022 Puts):** scans from MKT-024 starting distance inward in 5pt steps until credit ≥ active minimum (VIX-regime-dependent) with MKT-029 graduated fallback to `min_credit − $0.10`, or 25pt OTM floor. Each uses batch API (1 chain + 1 batch quote = 2 IBKR calls).
- **Chain Strike Snapping (MKT-045):** After tightening + overlap checks, snaps all 4 strikes to the nearest actual IBKR chain strike (max 25pt tolerance).

### Credit Gate (MKT-011)

Estimates credit from quotes BEFORE placing orders. Thresholds VIX-regime-dependent (table above). MKT-029 fallback steps -$0.05, -$0.10 down to the floor. Decision tree:

- **Call non-viable + put viable + VIX < 15.0** → put-only entry (MKT-032/MKT-039)
- **Call non-viable + put viable + VIX ≥ 15.0** → skip (no put-only in volatile conditions)
- **Put non-viable + call viable** → retry with tighter put strikes (5pt closer, max 2 retries), then call-only entry (MKT-040)
- **Both non-viable** → skip

Per P7-audit H7: the IBKR `_estimate_entry_credit_ib` requires BOTH legs of a side to be quoted in the batch — any None makes that side return 0.0 so MKT-011 stays conservative.

**Require-both-sides / no one-sided entries (B/C, deployed 2026-07-16).** `one_sided_entries_enabled=false` on B and C: any entry that would be placed one-sided is **skipped entirely** ("REQUIRE-BOTH-SIDES … SKIPPING" in the log). This covers all three one-sided sources — the credit gate (MKT-011/032/039/040 return "skip"), the Brandon GEX accel-zone skip (the strike-adjuster aborts the entry instead of routing one-sided), and the E6/conditional entries (inherently one-sided → suppressed). Rationale: one-sided entries (put_only-dominant) showed negative expectancy with a naked-put fat tail on B/C. **Reversible:** flip `one_sided_entries_enabled` back to `true` in the variant config + restart. Variant A is unaffected (still allows one-sided). Full detail in `bots/hydra/__init__.py` version history (2026-07-16) + memory `onesided_entry_negative_expectancy`.

### Stop Formula

Full IC: `total_credit + buffer` (asymmetric — call uses `call_stop_buffer`, put uses `put_stop_buffer`).

**Option B per-VIX-regime overrides (deployed 2026-04-27, see `docs/HYDRA_BUFFER_OPTIMIZATION.md`):**

| Zone | VIX | call_stop_buffer | put_stop_buffer |
|------|------|------------------|-----------------|
| 0 | < 18 | $0.75 (global) | $1.75 (global) |
| 1 | 18 – 22 | $1.50 | $2.50 |
| 2 | 22 – 28 | $1.00 | $1.50 |
| 3 | ≥ 28 | $0.75 (global) | $1.75 (global) |

One-sided stops:
- **Put-only (MKT-039):** `credit + put_stop_buffer`
- **Call-only (MKT-040/MKT-038):** `call_credit + theoretical $2.60 put + call_stop_buffer`

**Min-stop-credit floor (`MIN_STOP_LEVEL`).** Before the buffer is added, the credit input to *every* branch (full-IC total, put-only, call-only) is floored at **$0.50/contract** (`50.0 × contracts_per_entry`) in `strategy.py:_calculate_stop_levels_hydra`. This matters for the **narrow-spread variants B/C**, whose thin credit (often < the floor) means the floor — not the raw credit — sets the stop. Example: C put-only, 7c, zone 0 → credit floored to $350 + put_buf ($1.75 × 7 × 100 = $1,225) = **$1,575** trigger. Logged INFO ("… below … min-stop floor — using floor for stop"), not an error.

**B/C use this SAME method for one-sided stops — HISTORICALLY.** Brandon (B/C) overrides `_check_stop_losses` to add its own exits on top — take-profit (80% credit) and the GEX breach exit (Brandon's "primary stop" when GEX/Polygon is armed) — but the actual stop-*loss* is `super()._check_stop_losses()` → the identical `_calculate_stop_levels_hydra` + MKT-046 confirmation + `_execute_stop_loss` that variant A runs. The credit+buffer stop acts as the **live backstop** whenever GEX is unavailable (fallback) or armed-but-didn't-fire this tick (backstop, added 2026-06-10). Note: one-sided (put_only-dominant) entries win often but carry negative expectancy on B/C — see the memory `onesided_entry_negative_expectancy`.

**Correction (2026-08-20, found stale by a full execution audit): B's ACTUAL acting stop is no longer credit+buffer.** Since commit `fd53cef` (2026-07-24, the B↔C swap audit), variant B's live config has `strategy.narrow_spread_stop.enabled=true, pct_of_width=0.4`. `strategy.py`'s **A2 %-of-width override** (~line 8230, logged as `A2: Entry #N {side} %-of-width stop = ...`) runs AFTER the credit+buffer branches above and REPLACES each placed side's `{side}_side_stop` with `pct_of_width × spread_width × 100 × contracts` — e.g. B, 5pt-wide spread, 7c, 40%: `0.40 × 5 × 100 × 7 = $1,400`, not whatever credit+buffer would have produced. This is config-gated (default off) so **A and un-migrated C are unaffected** and still run the credit+buffer formula described above — the paragraph above remains accurate for them. `_get_effective_stop_level` also bypasses MKT-042 buffer decay for A2-mode stops (the % trigger doesn't widen early-day the way credit+buffer does). Check `narrow_spread_stop.enabled` in the live variant config before assuming credit+buffer is what will actually fire on a given variant. (The separate `hydra_stop_shadow`/A2-SHADOW mechanism mentioned elsewhere in this file is a parallel, non-acting shadow comparison on C — do not confuse the two.)

### Stop Anti-Spike Filter (MKT-046)
Persistence requirement on breach — the breached side must still be breached on a
later check before the stop fires. Filters momentary bid/ask spikes from MM
widening. On first breach, logs full bid/ask detail (`STOP-DETAIL`); if the spread
recovers within the window → `MKT-046_FALSE_STOP_AVOIDED`. (MKT-036's 75-second
timer is `stop_confirmation_enabled: false`; when it is off, `mkt046_confirm_seconds`
is the governing window — mirrored by `base_strategy._confirm_window_seconds()`.)

> ⚠️ **Corrected 2026-10-02: this said "10-second persistence requirement" as though
> it were a system-wide constant. It is `mkt046_confirm_seconds` (code default 10.0)
> and **the live seat runs it at `0`** — this was measured on B, and `g`, the seat
> since 2026-12-14, is also `0` (verified in its config). On such a seat the
> persistence requirement is
> therefore the *poll interval*, not a timer: the side must simply still be breached
> at the next evaluation. That still filters single-tick spikes — 6 of 17 live-era
> stops recorded ≥1 `breach_recoveries` — but there is no fixed grace period, and a
> reader of the old line would have assumed 10s of protection B does not have.
> Check `mkt046_confirm_seconds` in the variant config before assuming any window.

**Stop-close slippage is the real cost at the stop, not the filter.** Over the live
era on B+bl: **n=88, mean +$68/stop, total $6,017.50**.

> 🔴 **`slippage_on_close` is NOT an execution metric, and a blended mean across
> exit reasons is the wrong baseline (both measured 2026-12-13).** Two traps, and
> I fell into the second one before catching it:
>
> 1. **`quoted_mid_at_stop` is a STALE snapshot.** `_record_stop` reads
>    `entry.{call,put}_spread_value` — whatever the monitor loop last refreshed —
>    so at an MKT-047 EOD flatten it can be **minutes old**, and the column
>    silently blends execution quality with market movement since that sample.
>    Measured on `bl` 2026-12-11: it read **297.50, captured 15:46:40**, four
>    minutes before the flatten, while the live book at 15:49:48 implied a
>    cross-the-spread cost of **$420**. Re-measured against the actual touch, the
>    recorded $732.50 is really **+$35 / +$238 / +$413** across E#1/E#2/E#3 — not
>    the even spread the column shows. And **5 of 6 legs filled AT OR BETTER than
>    our own marketable limit**, so a reader taking the column at face value
>    concludes the opposite of what happened.
> 2. **Split by `exit_reason` before quoting any average** — the two populations
>    differ by **4.6×**:
>
>    | `bl` exit type | n | mean | median |
>    |---|---|---|---|
>    | `early_close` | 47 | **+$44.57** | +$35.00 |
>    | `stop_loss` | 7 | **+$203.57** | +$210.00 |
>
>    Friday 2026-12-11 was first benchmarked here against **$65.19**, the blended
>    figure — making a **5.5×** outlier (ranks 1, 2 and 3 of all 47 early-closes)
>    read as 4×.
>
> **Deliberately NOT fixed.** Sampling the book at close time is the right fix but
> lands in a money-path file, resetting the strict clean-day streak that gates real
> money, for a **reporting-only** column. Bundle it.
>
> ℹ️ Same-strike merges are **routine, not pathological**: `bl` shares a short
> strike with itself on **11 of 18 multi-entry days (61%)** — more often than the
> 42% G-vs-`bl` collision rate CLAUDE.md flags for the G promotion. The tempting
> "a merged 14-lot moves our own thin 0DTE market" story is **unsupported**: over
> the 6 groups where both sides closed, first close $36.67/contract vs later
> $41.19, **direction flipping in 3 of 6**. The A2 guard reading `-14 against an
> expected -7` as an incomplete fill is what makes the merge survivable, and it is
> why `flip_g_live.sh` demotes `bl` before promoting G.

> ⚠️ **Corrected 2026-11-02 — the leg-sequencing explanation this section gave is
> NOT supported, and the fix it implied would not have worked.** Measured from
> `close_leg_executions` on the LIVE seat (31 filled close legs), against the quoted
> market at the moment each order was placed:
>
> | | legs | adverse cost beyond the touch |
> |---|---|---|
> | BUY (closing shorts) | 16 | **−$12.81** mean — *better* than the ask |
> | SELL (closing longs) | 15 | **+$2.33** mean — at the bid |
>
> Net ≈ **−$170 across 31 legs**: placement is already favourable, the bot is not
> being picked off, and `trigger → order placed` is **0.6s median**. The old claim
> that the longs "sold $0.80 and $1.50/share below their bid" was a 2-leg
> observation from one day, not the pattern.
>
> **Where it actually goes — adverse selection, not a defect:**
>
> | exit reason | n | mean | total |
> |---|---|---|---|
> | **`stop_loss`** | 36 | **+$160.07** | **+$5,762.50** |
> | `early_close` (EOD flatten) | 52 | +$4.90 | +$255.00 |
>
> **96% of the cost sits in stop-loss exits, which are 33× dearer than EOD flattens
> running the identical code path, identical leg sequencing and identical spread.**
> The only difference is *when* they fire: a stop fires because the market is moving
> against you, and you pay to leave into that same move. There is no engineering fix
> for that.
>
> The inter-leg gap is real but symmetric: median **9.2s**, p90 19.5s (the old
> "10–19s" holds for only 5 of 15 pairs). Closing the short first leaves a ~9s naked
> LONG — which *gains* if the move continues and loses if it reverts. That adds
> variance, not systematic cost, which is exactly what the at-the-touch fills show.
>
> Also corrected: *"not caused by confirmation delay (no relationship)"* rested on
> **three** data points. Over n=36 the correlation is **+0.339** — modest, but
> positive, not absent.

Combos cannot fix it (not operable on IBKR paper; ICs must leg in).

### Session-Open Corroboration (stale-print guard, 2026-10-04)

The session's **first** regular-hours SPX tick is held as a *candidate* and only
becomes `spx_open` once the next tick agrees within
`session_open_corroboration_pct` (default **0.30%**). A candidate that is
contradicted is discarded from OHLC **entirely** — it never reaches `spx_open`,
`spx_high` or `spx_low`.

**Why:** IBKR can serve the prior day's close as the 09:30 print *flagged
`6509='R'` (real-time)*, so the Z/Y/N freshness gate does not catch it. Measured
on **3 of 24 trading days**. Because that tick is both first and an extreme it
set the open *and* an extreme: variant G on 2026-10-02 opened at 7666.45 against
a fleet 7730.91, turning `day_range` 53→88, `day_type` chop→**trend** and
`realized_volatility` 8.5→16.4.

This is **not** only an analytics problem — `_check_whipsaw_filter` is a live
entry-skip path on B and reads `spx_high - spx_low`, while
`_expected_daily_move()` is built from `spx_open`. A stale-low open pushes both
inputs toward **falsely skipping entries**.

The tolerance is measured, not guessed: over n=138 variant-days the
first-to-second tick move is p99 **0.131%** on legitimate days against
**0.528%** and **0.904%** for the two stale prints — a 4× gap, so anything in
0.20–0.50% separates them exactly. Expect
`SPX session-open CANDIDATE …` then either `session open captured … (corroborated
by …)` or `candidate … REJECTED` in the log each morning.

### Buffer Decay (MKT-042)
Starts at `buffer_decay_start_mult` (default 2.50) × normal buffer, linearly decays to 1× over `buffer_decay_hours` (default 4.0h). Wider stops early when premium is rich; normal stops later as theta decays.

### Calm Entry Filter (MKT-043)
Delays entry up to `calm_entry_max_delay_min` (default 5 min) when SPX moved more than `calm_entry_threshold_pts` (default 15.0 pts) in the last `calm_entry_lookback_min` (default 3 min).

### Other knobs
- **Stop Close Mode:** `long_salvage.short_only_stop` (default `false` = close both legs). When `true` → MKT-025 short-only stop + MKT-033 long salvage.
- **FOMC Announcement Skip:** **ENABLED on A/B/C** (`fomc_announcement_skip=true`) — they skip all
  entries on an FOMC announcement day. Verified live 2026-09-16: B logged "FOMC announcement day -
  skipping all entries" and placed nothing. (This line previously said DISABLED, which was stale.)
  ⚠️ **Corrected 2026-12-14: this said "F and G have it FALSE and DO trade announcement days — including
  G, the undefined-risk naked strangle." G's half is no longer true.** The 2026-12-14 flip set
  `fomc_announcement_skip=true` on G as part of the same action that gave it the live seat (blocker G-1),
  so **the live seat now SKIPS announcement days** — which is the whole point of the split. **F still has
  it FALSE and still trades them**, as does **`gf`**, G's deliberate FOMC shadow, which exists precisely
  to keep recording those days at zero risk. See `docs/NEXT_STEPS.md` §A-bis-2.
- **FOMC T+1 Blackout:** ENABLED (`fomc_t1_skip_enabled: true`) — skip all entries the day after a FOMC announcement.
  > ℹ️ **The whipsaw filter runs BEFORE this gate** (`strategy.py` ~8726 vs ~8744),
  > so on a day that is both whipsawy and an FOMC T+1 the recorded reason is
  > `WHIPSAW_SKIP` and the blackout never evaluates. **The decision and the P&L are
  > identical** — the entry is skipped either way; only `skipped_entries.reason` and
  > the safety-event label differ, on ~8 days a year. Deliberately **not** reordered:
  > `strategy.py` is ECONOMIC to `scripts/measurement_clock.py`, so a pure-attribution
  > change would reset the strict clean-day streak that gates real money. **Check the
  > DATE against `shared/event_calendar.py` before attributing any skip on a T+1.**

> 🔴 **Every FOMC switch above depends on a HARDCODED DATE TABLE, and it had no data past
> 2026-12-31 — silently (found + fixed 2026-12-07).** `shared/event_calendar.py` holds
> `FOMC_DATES_<year>` lists and `FOMC_DATES.get(year, [])` returned an **empty list** for an
> unknown year. From **2027-01-01** `is_fomc_announcement_day()` would therefore have answered
> **False for every day**, making A/B/C's `fomc_announcement_skip`, the T+1 blackout on every
> variant, and variant G's live-seat skip **all inert without one log line** — 25 days away when
> it was found. 2027 is now in (8 meetings, verified against the Fed's calendar page), an unknown
> year logs an **ERROR naming the consequence**, and `has_fomc_data(year)` lets a caller tell
> *"not an FOMC day"* from *"we have no idea"* — which a bare `False` cannot.
>
> ⚠️ **This table needs extending every year.** Coverage currently ends **2027**
> (`FOMC_COVERAGE_LAST_YEAR`). Source:
> <https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm>.
>
> ℹ️ **Oct 26-27 2027 is a "Monetary Policy Strategy Meeting" with NO policy decision**, so its
> day 2 is excluded from the announcement list (`NO_POLICY_DECISION_DATES`) — treating it as one
> would also black out Oct 28 via T+1, costing two sessions for an event that does not happen.
> So 2027 has **8 meetings but 7 announcement days**.
- **FOMC T+1 Call-Only (MKT-038):** legacy, DISABLED. Code preserved as fallback when `fomc_t1_skip_enabled` is false.
- **Base-Entry Down-Day Call-Only:** DISABLED (`base_entry_downday_callonly_pct: null`) — negative EV in A/B sweep (Feb–Apr 2026).
- **Early Close (MKT-018):** DISABLED. Hold-to-expiry. Code preserved (set `early_close_enabled: true` to re-enable).
- **VIX-Scaled Entry Time Shifting (MKT-034):** DISABLED.
- **Smart Entry Windows (MKT-031):** DISABLED.
- **Cushion Recovery Exit (MKT-041):** DISABLED (interferes with buffer logic).
- **EMA Trend Signal:** Informational only (logged + stored, does NOT drive entry type).

### State + Recovery
- **State file:** `data/hydra_state.json` (entries, fill prices, stop levels, P&L history, OHLC, FOMC flags).
- **Position Registry:** `data/position_registry.json` (vestigial on IBKR — IBKR has no per-leg position ID; F4 keys reconciliation on `(conid, quantity)` instead).
- **Cumulative metrics:** `data/hydra_metrics.json` (lifetime P&L, win rate, total entries, broker-agnostic — unchanged across Saxo→IBKR cutover). Every counter here is a **DB-derived, self-healing view**, re-derived from `backtesting.db` at each settlement by `strategy.py:_reconcile_cumulative_metrics_from_db` — so a wrong value in this file is corrected on the next close rather than edited by hand.
  > ⚠️ **`total_entries` / `total_credit_collected` were NOT self-healed until 2026-10-13** and were wrong fleet-wide. `_archive_pre_epoch_metrics` zeroes **seven** counters at an epoch cutover; the self-heal restored **five**. For any variant with a `metrics_epoch_date` the zeroing was therefore permanent, and those two counters came to mean *"since the archive ran"* — a date that appears nowhere and is not the epoch. Measured epoch-honoured: B **9** entries against **123** in its DB (13.7×), C **3** against **77** (25.7×). G, the only 0DTE variant with no epoch, was never archived and is exact (60 = 60) — that is the control that makes it a mechanism. Both are now DB-derived; **D/E/H are deliberately held** (they record entries in `dc_calendar.db`/`long_strangle.db`, so 0 rows here means "not my table", not "no entries"). Values heal at each variant's next settlement — no manual surgery.

Mid-day restart recovery is broker-driven: `_recover_positions_from_saxo()` (despite the legacy name) reads state file authoritatively, then reconciles with the broker via `_read_open_positions()`.

### Telegram Commands (18 total)
Background daemon thread polls Telegram `getUpdates` every 5s. Credentials from Secret Manager (`calypso-telegram-credentials`). Responds only to the configured chat_id. The poller runs on **variant A only** (frozen — `shared/strategy_taxonomy.py` `is_primary`).

`/status`, `/snapshot`, `/entry N`, `/lastday`, `/week`, `/account`, `/stops`, `/config`, `/set <key> <value>`, `/hermes`, `/apollo`, `/clio`, `/compare`, `/calendars`, `/longstrangle`, `/restart`, `/stop`, `/help`.

`/compare` is **group-scoped**: bare `/compare` compares the poller's own group (variant A → the 0DTE-IC group {A,B,C}); `/compare calendars` compares the calendar group {D,E} (never credit-vs-debit). `/calendars` is an alias for `/compare calendars`.

`/longstrangle` is **not** a `/compare` selector. Variant H's group (`long_gamma_0dte`) has one member and nothing else in the fleet shares its P&L shape — A/B/C/F/G sell premium and D/E are net debit but theta-POSITIVE — so there is no head-to-head to render, and a credit-shaped one would state H's numbers backwards ("expired worthless" is the best outcome there and the maximum LOSS here).

Long reports (HERMES/APOLLO/CLIO) split at paragraph/line boundaries with `(1/N)` headers instead of truncating at 4096 chars.

---

## IBKR Integration

### Authentication

> **In broker mode (the DEPLOYED topology), this handshake runs ONCE, inside `calypso-broker`** — the A/B/C strategy processes do NOT perform it; they proxy data calls to the broker via `BrokerClient`. See the [calypso-broker section](#calypso-broker-shared-session-service). The description below is the handshake `calypso-broker` runs (and the legacy single-bot path runs when `CALYPSO_BROKER_URL` is unset).

OAuth 1.0a via `ibind`. `IBClient.connect()` is a 3-stage handshake:

1. **LST handshake** — `IbkrClient(use_oauth=True, oauth_config=...)` triggers the live-session-token exchange. 401 / "invalid consumer" → `IBAuthError`; other errors → `IBConnectionError`.
2. **Brokerage session init** — `init_brokerage_session=True` triggers `ssodh/init` on `IbkrClient` construction.
3. **Auth status check** — `/iserver/auth/status`. If `competing=true` post-init, sleep 5s and retry once (the ssodh handoff race). On `authenticated && connected && !competing` → success; else `IBAuthError`.

After connect, `account_id` is pinned via `_discover_account_id()` (calls `portfolio_accounts` — different namespace from `/iserver/accounts`).

### The morning re-auth gate

> **Broker mode (the DEPLOYED topology — A/B/C):** the session lifecycle described below lives in **`calypso-broker`**, NOT in the strategy process. See the [calypso-broker section](#calypso-broker-shared-session-service). When `CALYPSO_BROKER_URL` is set, `main.py:run_bot()` calls `BrokerClient.ensure_connected()`, which is **only an HTTP `GET /health` probe** (`shared/broker_client.py`): it returns `bool(connected)`, performs **no** `disconnect()`/`connect()`, and **cannot re-establish** anything. The real daily + 15-min re-auth loop runs inside `calypso-broker` (`services/broker/main.py:_maintain()`, every `CALYPSO_BROKER_SESSION_CHECK_S`, default 900s). **A session fault is fixed by restarting `calypso-broker`, never by restarting a `hydra*` unit** — a strategy restart cannot repair a session owned by a separate process. The `IBClient` description below applies ONLY to the legacy single-bot fallback (`CALYPSO_BROKER_URL` unset).

ℹ️ **A single failed 09:30 probe is NORMAL and no longer notifies (2026-12-05).** The session does not survive IBKR's ~01:00 ET reset, so the strategy's 09:30 probe routinely catches `calypso-broker` mid-recovery. Measured on the live seat over **19 occurrences** (2026-10-12 → 2026-12-04): **18 lasted 20–46 seconds** — one 20s re-check — and only **2026-11-13** was real, at 09:30:18 → 11:16:20 (**6,362s**). The alert used to fire on the FIRST failed probe, so it notified a routine blip on 18 of 19 days and looked identical to the one that mattered.

The notification now waits for the outage to persist: `BROKER_OUTAGE_ALERT_AFTER_S = 120` in `main.py` (2.6× above the worst benign episode, 53× below the real one, and ≥ two 20s re-checks). ⚠️ **The WARNING log line still fires immediately** — `Broker session unavailable (morning re-auth gate) — pausing trading …` — so a short blip is still visible in the log and still greppable; only the Telegram waits. Expect the pause WARNING with **no** alert on an ordinary morning, and both if it lasts past 2 minutes. The guard sits on the latch SHARED with the intraday 15-min re-check, so both paths behave the same way.

In the **legacy direct-IBClient path** (`CALYPSO_BROKER_URL` unset — single-bot only), `IBClient.ensure_connected()` (called at the start of every monitoring iteration in `main.py:run_bot()`) is the once-per-trading-day stale-session check:

- Healthy session → no-op (no round-trip to IBKR — checks `_connected` then auth/status, no reconnect).
- `authenticated=false` OR `connected=false` OR `competing=true` → `disconnect()` + `connect()` fresh.
- Auth-status read exception → triggers full reconnect.
- `_connected=False` → skips status read and reconnects directly.

**Intraday re-check (P7-audit H6):** Every 15 minutes (`INTRADAY_SESSION_CHECK_INTERVAL_S = 15 * 60`), the main loop calls `ensure_connected()` again. In the legacy direct-IBClient path that re-runs the reconnect logic above; **in broker mode it is the same `GET /health` probe** (recovery still happens inside `calypso-broker`, not here). Failure → `break` so systemd restarts the strategy cleanly with `Restart=always` + `RestartSec=30` — note that in broker mode this restart only re-probes the broker's health, it does NOT re-auth the broker's session.

### The /iserver/accounts preflight (P7-audit C2)

IBKR requires `receive_brokerage_accounts()` (= `GET /iserver/accounts`) BEFORE the snapshot endpoint and `/iserver/account/trades` will return real data. Without it, snapshots silently return metadata-only rows (`{conid, conidEx, _updated}` with no price fields) forever.

`portfolio_accounts()` (which `connect()` calls for account-id discovery) hits `/portfolio/accounts` — a DIFFERENT endpoint namespace — and does NOT satisfy this.

`IBClient._ensure_iserver_primed()` is idempotent (sets `self._iserver_primed=True` after first call; reset on `disconnect()`). Called from:
- `_snapshot_with_preflight` — every quote / option-chain fetch
- `what_if_order` — margin/cost pre-check (P7-audit M11)

### Snapshot warmup (P7-audit H10)

After the preflight, `live_marketdata_snapshot` for a fresh conid often returns only metadata for the first ~1-2 polls even in active hours. `_snapshot_with_preflight` warmup-polls up to **12 × 0.5s = 6s** waiting for a populated row. Logs distinct WARNING for metadata-only vs empty-data exhaustion (P7-audit M17) so operators can tell "no real-time entitlement" from "preflight bug" from "snapshot service outage".

### Retry + per-family circuit breakers

`shared/ib_retry.py` (Phase A.8): every IBClient API call routes through `_ib_call(family, fn, ...)` which applies retry + a family-specific `CircuitBreaker`.

| Family | Endpoints |
|---|---|
| `oauth` | token refresh / LST handshake (rare; **lifecycle NOT wrapped** — connect/disconnect manage their own retries) |
| `session` | `auth/status`, `tickle`, `receive_brokerage_accounts` |
| `portfolio` | `accounts`, `summary`, `positions`, `ledger`, FX |
| `market` | snapshot, option chain, contract search, greeks, history |
| `orders` | place, cancel, modify, status, live_orders, whatif |

**RetryPolicy:** 6 attempts (initial + 5 retries), 1s base, 30s cap, ±50% jitter. Retries: HTTP 429/5xx + transient network errors. **Does NOT retry**: IBKR's misuse-of-503 patterns (`is not found`, `already filled`, `already cancel`, `order is filled or canceled`) — those are 4xx-semantically-permanent.

**CircuitBreaker:** Opens after 5 consecutive retryable failures OR ≥50% failure rate over 20-request / 60-second window. 30s half-open probe. Non-retryable exceptions (auth, validation, bad request) propagate immediately and do NOT record a breaker failure — the breaker is for "broker degraded", not "caller did something wrong" (P7-audit H12 pins this).

### Order placement (`place_and_wait_for_fill`)

The building-block primitive for entry placement, stop-loss escalation, and salvage. Sequence:

1. `place_order(coid=...)` — `_ensure_coid` guarantees every order carries a `client_order_id` for server-side dedup (retry-safe; same cOID across all attempts of the same call per P7-audit H12).
2. Check `place_resp.get("order_status")` (P7-audit C3 — the place-response field is `order_status`, **NOT** `status`; the latter is the live-order field). Terminal status → instant fill / cancel / reject.
3. On `order_status == "filled"` → fetch `get_order_status(order_id)` to get the authoritative `filledQuantity` / `avgPrice` (P7-audit C4 — the place-response doesn't carry fill detail; reporting `filled_quantity=0` would cause double-positions on retry).
4. Otherwise: poll `get_order_status` every `poll_interval_s` (default 0.5s) until terminal status or `timeout_seconds` (default 30s).
5. On `CircuitBreakerOpen` during polling (P7-audit M12) → surface as `status="timed_out"` (the existing "caller cancels + escalates" path).

### Conid-quantity reconciliation (F4)

IBKR has **no per-leg position ID** — every IBClient method that previously took a `position_id` now keys on `(conid, quantity)`. The Position Registry is vestigial (always empty on IBKR) but kept for back-compat. Every action path (`_execute_stop_loss`, `_unwind_partial_entry`, `_handle_naked_short`, settlement reconciliation, MKT-033 long salvage) gates on `*_uic` (= conid stored under the legacy field name), NOT `*_position_id`. P7-audit C1, H1, H2, H9, M7, M8 closed every remaining `pos_id`-gated action path.

`base_strategy._position_is_settled(pid)` treats `None`, empty, AND `DRY_*` synthetic IDs as settled so dry-run paths book expired credits correctly.

### Fill prices

Three authoritative sources (in priority order):
1. **`/iserver/account/orders/{order_id}`** → `avgPrice` / `filledQuantity` (post-fill, before purge)
2. **`/portfolio/accounts/{accountId}/positions`** → `avg_cost` (live position, normalized by `_normalize_position_dict`)
3. **`/iserver/account/trades`** → most-recent execution at conid + side (`get_closed_position_price`; replaces Saxo's `closedpositions`). ⚠️ **Returns ZERO rows on this paper account** — probed 2026-09-10 over a 7-day window containing dozens of real fills: endpoint called correctly, no error, empty list. Whether that is a paper-account limitation or a call-shape bug is **unresolved**, and it matters: if a live account revives it, three currently-masked defects activate at once. Source 1 is the one that actually carries the live seat.

**Correction (2026-09-10):** two functions this section used to name — `_get_close_fill_price` and `_deferred_stop_fill_lookup` — **do not exist and never did on this branch** (zero definitions, zero references repo-wide). The real function is `base_strategy.py:_spawn_async_fill_correction`, and it is a **deliberate no-op on IBKR**, documented as FIX #75: stop closes route through `_close_position_with_retry` → `_close_leg_order` → `place_and_wait_for_fill`, which polls to a terminal state, so the authoritative fill price is already in hand synchronously and there is nothing to defer. Source 1 above is that price. Do not "restore" a deferred-lookup path on the strength of the old text.

### What's NOT used
- **WebSocket streaming** — `StreamingManager` exists but is OFF by default. HYDRA is REST-only on this branch; quotes are snapshot-driven via the warmup-polled `_snapshot_with_preflight`.
- **`shared/saxo_client.py`** — deleted in P5c. Any import would fail at module load.
- **`shared/token_coordinator.py`** — present (kept for `main`-branch back-compat) but never imported by HYDRA. The Saxo `token_keeper.service` is dead on this branch; do not start it.
- **`broker` abstraction layer (`shared/broker/`)** — deleted in P5c. HYDRA's strategy reads `self.broker` directly; that object is a `BrokerClient` in the deployed (broker-mode) topology, or a direct `IBClient` in the legacy single-bot fallback (see the [calypso-broker section](#calypso-broker-shared-session-service)).

---

## calypso-broker (shared-session service)

> **This is the DEPLOYED topology for A/B/C** (cut over 2026-05-29). Read this before troubleshooting any session/auth problem — the [morning re-auth gate](#the-morning-re-auth-gate) and [Authentication](#authentication) sections above describe the *legacy single-bot* path, which is the fallback, not the live config.

### Why it exists

IBKR OAuth 1.0a allows only **one brokerage session per username**. Three concurrent strategy processes (A/B/C) each opening their own session set `compete:true` and evict each other in a crash-loop. `calypso-broker` solves this by owning the **ONE** IBKR session for all strategies. Design + rollback: [`docs/migration/BROKER_SESSION_SERVICE_DESIGN.md`](docs/migration/BROKER_SESSION_SERVICE_DESIGN.md); constraint research: [`docs/migration/IBKR_MULTI_SESSION.md`](docs/migration/IBKR_MULTI_SESSION.md).

### Topology

```
hydra.service (A) ┐
hydra_variant_b   ├─ BrokerClient ──HTTP/loopback──► calypso-broker ──OAuth──► IBKR
hydra_variant_c   ┘  (CALYPSO_BROKER_URL=          (owns the 1 IBClient:
                      http://127.0.0.1:8788)         LST + ssodh/init + Tickler
                                                     + daily/15-min re-auth loop
                                                     + 6 OAuth creds + breakers)
```

- **Session owner:** `calypso-broker` (`services/broker/main.py` + `deploy/calypso-broker.service`). It holds the only `IBClient`, runs `connect()` (LST handshake + `ssodh/init` + Tickler), and runs the re-auth loop in `_maintain()` every `CALYPSO_BROKER_SESSION_CHECK_S` (default 900s = 15 min). `Restart=always` keeps it up; the `hydra*` units depend on it softly (`Wants=`).
- **Strategies (A/B/C):** `main.py:_build_broker()` returns a `BrokerClient` when `CALYPSO_BROKER_URL` is set (per-host `broker.conf` systemd drop-in, not in the committed `.service` files), else a direct `IBClient` (legacy single-bot). `BrokerClient` (`shared/broker_client.py`) proxies the 16 allowlisted data methods over loopback `/rpc` and returns the IDENTICAL shapes `IBClient` would — no strategy code changes. The strategies open **NO** IBKR session of their own (~0.9 combined req/s, well under the ~10/s ceiling).
- **OAuth credentials live in `calypso-broker` only.** The `hydra*` units still carry now-unused `LoadCredentialEncrypted=` lines (harmless; flagged for cleanup in PROJECT_STATUS). Only the broker needs the 6 creds.
- **Circuit breakers + breaker/warmup alerting** run inside the broker process (it owns the `IBClient`). `BrokerClient.circuit_breakers` is an empty dict so the strategy-side alert poll is a harmless no-op (no duplicate alerts).

### Session lifecycle in broker mode

- `BrokerClient.connect()` → `GET /health`; raises `BrokerError` (strategy fails to start) if the broker is not holding a session. It does NOT open a session.
- `BrokerClient.ensure_connected()` → `GET /health`, returns `bool(connected)`, **never raises, never reconnects**. The strategy's session gate treats `False` as a transient broker/data outage (skip the tick / `break` for a systemd restart).
- **Session recovery happens ONLY in `calypso-broker`** (`_maintain()` re-auth loop + `Restart=always`). Restarting a `hydra*` unit cannot repair the session.

### Operator rule of thumb

| Symptom | Act on |
|---|---|
| Session stale / auth failed / `compete:true` (broker mode) | `systemctl restart calypso-broker` — NOT the hydra units |
| A single strategy misbehaving (entry logic, config) | restart that `hydra*` unit |
| Emergency stop of trading | stop the `hydra*` units (the broker is a passive session holder; stop it too only if you intend to drop the IBKR session entirely — see Emergency stop below) |

**FIXED 2026-09-12.** RUNBOOKS RB-1…RB-6 now lead with the broker-mode procedure; the legacy direct-`IBClient` steps are fenced in an appendix. RB-1's old top triage step told you to run a manual `IBClient.connect()`, which **opens a second session and evicts `calypso-broker`** — i.e. it made the very incident it was diagnosing worse. Session faults are resolved at `calypso-broker`, never by restarting a `hydra*` unit.

---

## Real money — variant `bm` runs ALONGSIDE paper (built, NOT running)

> **Nothing here can trade today.** No live credentials exist, `bm` ships `dry_run=true`, and
> neither the live broker unit nor the `bm` unit is installed. Verified 2026-09-19: both absent
> from `/etc/systemd/system/`, `/etc/calypso/ibkr-live/` does not exist. This section is here so
> the topology is not a surprise later, since CLAUDE.md carried no mention of it at all until now.

Real money is **not** a cutover. Paper keeps running exactly as it does now — same record, same
Gate-4 streak, same dashboard, same alerts — and real money is **added beside it**:

| | paper (unchanged) | real money (new) |
|---|---|---|
| broker | `calypso-broker` :8788 | `calypso-broker-live` :8789 |
| credentials | `/etc/calypso/ibkr/` | `/etc/calypso/ibkr-live/` (SIBLING, never nested) |
| IBKR username | paper | **a different username** |
| strategies | `hydra`, `hydra_variant_{bl,b,c,d,e,f,g,h}` | `hydra_variant_bm` — the same Brandon code B runs |
| sizing | as configured | 1 contract, week 1 (Gate 8) |

**Three things worth knowing before touching any of it:**

1. **Never point `calypso-broker` at live credentials.** It is the single paper session all seven
   strategies trade through. Repointing it moves every one of them onto a real-money account, and
   `_assert_account_matches_env` then refuses to serve the session at all.
2. **The two brokers cannot evict each other** — the one-session limit is per IBKR *username* and
   these are two usernames. That is exactly why the design is safe, and why two brokers on the
   *paper* credentials would be the one combination that breaks it.
3. **A strategy verifies which account it reached.** `/health` publishes `environment` + account
   code, and `strategy_taxonomy.assert_account_matches` fail-stops on a mismatch — asymmetric on
   unknown: fatal for real money, tolerated for paper. Look for `ACCOUNT-ASSERT OK` at startup.

**Rollback is `systemctl stop hydra_variant_bm`.** It stops real-money trading and nothing else.

Design + rollout: [`docs/migration/LIVE_MONEY_ARCHITECTURE.md`](docs/migration/LIVE_MONEY_ARCHITECTURE.md).
Gate board + what is still blocked on the operator: [`docs/GO_LIVE_MASTER.md`](docs/GO_LIVE_MASTER.md).

---

## Credentials (systemd LoadCredentialEncrypted=)

> **Broker mode (the DEPLOYED topology): the credentials belong to `calypso-broker`, not to
> `hydra`.** This section was written for the single-bot era and still named `hydra` throughout;
> corrected 2026-09-19. The `hydra*` units carry now-unused `LoadCredentialEncrypted=` lines as
> a dead fallback — rotating a credential and restarting `hydra` changes **nothing**, because the
> broker holds the session. Restart `calypso-broker`.

Six credentials, all per-environment (paper here):

| # | Name | Form | systemd-creds name |
|---|---|---|---|
| 1 | Consumer key | 9-char A–Z string | `ibkr_consumer_key` |
| 2 | Access token | string | `ibkr_access_token` |
| 3 | Access-token-secret | string | `ibkr_access_token_secret` |
| 4 | Signature key | PEM file | `ibkr_signature_pem` |
| 5 | Encryption key | PEM file | `ibkr_encryption_pem` |
| 6 | Diffie-Hellman params | PEM file | `ibkr_dhparam_pem` |

**Full one-time setup runbook:** [`deploy/IBKR_CREDENTIALS_SETUP.md`](deploy/IBKR_CREDENTIALS_SETUP.md) — includes mandatory pre-start verification (3 checks: `systemd-analyze verify`, per-file `systemd-creds decrypt | wc -c` against expected byte ranges, spot-check decrypt of consumer key). Do **not** `systemctl enable calypso-broker` until all 3 pass. (This said `hydra` until 2026-09-19 — the broker is the credential-bearing unit in broker mode.)

**Loading at runtime:** systemd sets `$CREDENTIALS_DIRECTORY=/run/credentials/calypso-broker.service` (private tmpfs) BEFORE the sandboxing directives take effect, then drops the process into the sandbox. `shared/ib_oauth.load_credentials(resolve_environment())` reads from there — **not** a hardcoded `"paper"`, which is what this line said until 2026-09-19; `$CALYPSO_IBKR_ENV` selects the environment and raises on an unrecognised value rather than defaulting into the wrong account. `ProtectSystem=strict` does NOT block credential reading — the bot reads from the tmpfs, never from `/etc/calypso/ibkr/`.

**Dev path:** When `$CREDENTIALS_DIRECTORY` is unset, `load_credentials` falls back to env vars (`IBIND_OAUTH1A_CONSUMER_KEY` / `IBIND_OAUTH1A_ACCESS_TOKEN` / `IBIND_OAUTH1A_ACCESS_TOKEN_SECRET`) plus PEM files in `$CALYPSO_IBKR_KEYS_DIR/{env}/` (default `~/ibkr-oauth/{env}/`). An empty/whitespace-only `$CREDENTIALS_DIRECTORY` raises `RuntimeError` (P7-audit M3) — that means systemd's credential load failed and the service should not silently fall through to dev creds.

**Rotation:** Re-encrypt the changed credential, then `sudo systemctl restart calypso-broker` — **not `hydra`**, which holds no session and would be a no-op (this line said `hydra` until 2026-09-19). The strategies keep their loopback connection and reconnect automatically. The .cred files are host-key-bound — they don't port to another VM, re-encrypt on each host.

**Live money uses a SECOND directory and a SECOND broker.** Real-money credentials go to
`/etc/calypso/ibkr-live/` (a sibling of paper's, never nested inside it) and are read by
`calypso-broker-live` on :8789. Never encrypt live credentials into `/etc/calypso/ibkr/` — that
overwrites the paper credentials the live seat is trading on. Procedure:
[`deploy/IBKR_CREDENTIALS_SETUP.md`](deploy/IBKR_CREDENTIALS_SETUP.md) § Live-money credentials.

---

## Variant Comparison (Dry-Run Head-to-Head, One Live Seat)

**10 parallel HYDRA processes** run concurrently (A, `bl`, `b`, C, D, E, F, G, **`gf`**, H — this said "up to 7" until 2026-10-09 and "9" until 2026-12-07), clustered into **3 comparability groups** by `shared/strategy_taxonomy.py` — `ic_0dte` (credit, members A/B/C/F), `calendar_multiday` (debit, members D/E), and `undefined_risk_0dte` (credit, naked/undefined-risk, members **G + `gf`**, `comparable=False`, no group-comparison renderer built yet). ⚠️ **`gf` is NOT an independent strategy and its group now having two members does not make it comparable**: it is G's code with one flag flipped (`fomc_announcement_skip=false`), so on all but the ~7–8 FOMC announcement days a year it is a redundant copy of G. Comparing G vs `gf` head-to-head is comparing a strategy with itself. Each variant has its own systemd unit and isolated `data/variant_<id>/*` paths via the `HYDRA_VARIANT_ID` env var. Exactly one variant holds the **live paper seat** (`dry_run=false`, `alerts.enabled=true`, `google_sheets.enabled=false` — Sheets logging is off repo-wide post-DB-migration, see the Agent Suite section) at a time — **`g` since 2026-12-14**, `bl` 2026-10-09 → 2026-12-14, `b` 2026-07-24 → 2026-10-09, C before that. ⚠️ **This sentence read "Exactly one `ic_0dte` variant" until 2026-12-14, and that is now structurally wrong: the seat left the `ic_0dte` group entirely.** The live seat is an `undefined_risk_0dte` naked strangle, so the fleet's one real-order-placing strategy no longer has defined risk, no longer has protective wings, and is no longer in the group every comparison renderer was built around; the rest run dry-run-shadow/dry-run-locked with alerts off so they don't pollute the canonical record. Comparability groups are **never compared together** — a credit IC's P&L, a net-debit calendar's P&L, and an undefined-risk naked strangle's P&L are apples-to-oranges, so every comparison view / `/compare` command is group-scoped.

**Current scheme (IBKR-standalone branch):** the table below is **group-scoped** (`ic_0dte`, then `calendar_multiday`, then `undefined_risk_0dte`):

| Variant | Group | Service | Strategy | Schedule | Contracts | Widths | Status |
|---|---|---|---|---|---|---|---|
| A | `ic_0dte` | `hydra.service` | HYDRA baseline (MKT-027 dynamic) | 10:45 / 11:15 (+ E6 14:00 conditional) | 1c | 75pt MKT-027 dynamic | dry_run_shadow (config `dry_run=true`; only `g` is live-paper) |
| **B** (id `bl`) | `ic_0dte` | `hydra_variant_bl.service` | `BrandonHydraStrategy` — **the same code B runs**, different clock | **12:15 / 12:45 / 13:15 / 13:45 / 14:15 / 14:45** (**6**-slot grid shifted to start at old-B's slot #6; E6 **off**. ⚠️ **15:15 was removed 2026-10-13** — MKT-047 force-flattens at 15:50, so that slot had a **35-minute** maximum life: least theta of any slot, peak 0DTE gamma, and a guaranteed market-order exit. Structural, not P&L — it would have been removed had its one entry won. Cost: a seventh of bl's out-of-sample coverage, with p = 0.597 giving no statistical basis to prefer any slot) | 7c | 5pt below VIX 22, 10pt above (narrow) | **dry_run_shadow since 2026-12-14** — held the live seat (dashboard PRIMARY) 2026-10-09 → 2026-12-14, when it was demoted so `g` could take it; `bl` keeps its id, DB and metrics so its live era is not orphaned, and that era is the control the G seat is measured against. ⚠️ **NOT VALIDATED:** the later slots looked best in-sample (#6 +$2,438, #7 +$3,223 over B's live era) but a 20,000-shuffle permutation on the per-slot spread gives **p = 0.597**, and 13:15 onward has **no live record at all**. `bl` exists to generate OUT-OF-SAMPLE data, not because the shift is proven |
| **B-A** (id `b`) | `ic_0dte` | `hydra_variant_b.service` | `BrandonHydraStrategy` (Trojan Horse stack) | 09:45 / 10:15 / 10:45 / 11:15 / 11:45 / 12:15 / 12:45 (7-slot grid; E6 **off** — require-both-sides) | 7c | 5pt below VIX 22, 10pt above (narrow) | dry_run_shadow since **2026-10-09** — held the live seat 2026-07-24 → 2026-10-09 (its 78-day live record is the control `bl` is measured against, and it keeps id `b` so that record, its DB and its metrics file are not orphaned) |
| C | `ic_0dte` | `hydra_variant_c.service` | `BrandonHydraStrategy` (Brandon-faithful baseline) | **10:45 / 11:15** — canonical 10:15/10:45/11:15, but the VIX regime caps base entries at 2 below VIX 28 and drops the EARLIEST, so 10:15 does not fire on an ordinary day (verified in C's own log 2026-09-23: `capped to 2 base entries`). E6 **off** — require-both-sides | 7c | Same narrow widths as B | dry_run_shadow — was live (dashboard PRIMARY) before the 2026-07-24 swap |
| F | `ic_0dte` | `hydra_variant_f.service` | `GhauriMeanReversionStrategy` ("Ghauri Mean Reversion" — fades a touch of the day's expected-move boundary — the **ATM straddle** since 2026-09-23, VIX-derived before that — with a one-sided put/call credit vertical; fully self-contained, does NOT reuse HYDRA's scheduled-entry machinery) | event-triggered, not clock-scheduled (EM-boundary touch, cutoff 13:00 ET) | 1c | fixed 10pt width | dry_run_locked — running since 2026-08-27. **10 entries over 31 days, lifetime +$109.00, t = 0.79** (re-measured 2026-10-09 against its DB). Positive, but 10 entries cannot distinguish an edge from luck. ⚠️ Its accounting was wrong until then: it booked every take-profit TWICE, counted no entries at all, and never charged the opening commission — lifetime read $177.90. See `bots/hydra/__init__.py` 2026-09-18. `fomc_announcement_skip=false`. |
| D | `calendar_multiday` | `hydra_variant_d.service` | `DoubleCalendarStrategy` ("DC Time Machine", multi-day SPX net-debit) | multi-day (not 0DTE) | — | double calendar | dry_run_locked (**NO-GO**) — and it is the **only statistically significant result in the fleet**: on its own declared epoch (`metrics_epoch_date` 2026-07-11) **64 days, 16 entries, −$6,398.10, mean −$99.97/day, t = −2.32, 3 winning days vs 21 losing** (2026-10-09). Every other variant is indistinguishable from zero (next-largest |t| is C at 1.36); D is distinguishable and **negative**, so the NO-GO verdict rests on a test rather than a judgement call. ⚠️ **Quote the epoch figure, not the whole-history one.** A measurement earlier the same day read **t = −3.59 / −$10,225.10 / 82 days** because it ignored D's epoch — the same mistake, in the same pass, also understated C (−$6,452 vs the epoch-correct −$9,351) and overstated E (−$185.90 vs **$0.00** — E has booked nothing at all since its 2026-09-24 epoch, 0 entries in 11 days). **Every variant with a `metrics_epoch_date` must be summed from it**, or the headline number silently describes a different era than the metrics file and the dashboard do. |
| E | `calendar_multiday` | `hydra_variant_e.service` | `SpyDoubleCalendarStrategy` ("SPY Double Calendar", multi-day SPY net-debit, from an OptionsKit video) | multi-day (not 0DTE) | — | double calendar | dry_run_locked |
| G | `undefined_risk_0dte` | `hydra_variant_g.service` | `StrangleStrategy` (0DTE SPX short strangle — two naked shorts, `requires_protective_wings=False`, undefined risk sized by broker margin not a defined-risk floor; reuses HYDRA's scheduled-entry gating unchanged, only strike selection/placement/per-side stops are strangle-specific) | **10:45 / 11:15** — canonical 10:15/10:45/11:15 capped to 2 by the inherited VIX regime, same as A and C (verified in G's own log 2026-09-23: `capped to 2 base entries`). This row read "10:15 / 10:45 / 11:15 (same base schedule as A)" until 2026-09-23, which was wrong twice over: it showed the CANONICAL schedule where A's row shows the EFFECTIVE one, and "same as A" is true only before the cap | 1c | ±8δ-anchored symmetric OTM, no wings | ⭐ **LIVE PAPER SEAT since 2026-12-14, at 1 contract** (promoted after all eight `flip_g_live.sh` guards cleared; `bl` demoted first). The **two-key gate** stands — `dry_run=false` ALONE raises `ConfigError`, `strategy.undefined_risk_live_ack` must match the sentinel, and `MAX_LIVE_CONTRACTS = 1` caps sizing in code. Dry-run from 2026-08-27 to 2026-12-14. **73 sessions, 67 traded, 131 entries, lifetime +$3,922.55, mean +$58.55/traded day, t = 1.04** (re-measured 2026-12-07). G has **no `metrics_epoch_date`**, so this is its full and valid history and needs no epoch scoping — which also makes it the fleet's one exact control. ⚠️ **This figure has now moved FOUR times and has changed sign TWICE:** +$1,239.35 (09-19) → +$190.35 (09-30) → −$1,196.15 (10-09) → **+$3,922.55** (12-07). The line immediately below used to read "−$1,196.15, t = −0.55" and drew the conclusion "its edge is indistinguishable from zero" from n=21; at n=67 the point estimate is **positive and the largest in the fleet**, but **t = 1.04 is still not proof of an edge** — the honest reading has not changed, only its sign. The operator lesson is this file's own: **a dry-run lifetime P&L quoted here ages fast; re-measure before citing it.** Correlation with the live seat is **+0.021**, which is what makes G the fleet's one structurally independent candidate. Worst session −$1,191.30; max drawdown −$2,902.70; **max consecutive stop-day streak 14**; peak margin utilisation **1.05%**. ⚠️ All of it on **simulated fills**, and 113 of 113 stops filled worse than their trigger. ⚠️ `fomc_announcement_skip` was `false` throughout G's dry-run era and is **`true` since the 2026-12-14 flip** — **G is the only undefined-risk strategy, and as the live seat it now SKIPS FOMC announcement days**; **G-1 was DECIDED 2026-12-07 by splitting it** and EXECUTED 2026-12-14: the live seat skips them, and the `gf` shadow keeps harvesting them at zero risk. |
| **`gf`** | `undefined_risk_0dte` | `hydra_variant_gf.service` | `StrangleStrategy` — **the same code G runs**, one flag different | **10:45 / 11:15, and it does NOT sit out FOMC announcement days** (identical clock to G; the difference is which DAYS it trades, not which times) | 1c | identical to G | **dry_run_shadow, permanently** — created 2026-12-07 as the **FOMC-event shadow** of G. ⚠️ **Exactly ONE intentional config difference from G: `fomc_announcement_skip = false`.** It exists because blocker **G-1** was resolved by *splitting* it: the live seat stops trading Fed-announcement days and this shadow keeps recording them at zero risk (the `bl`/`B-A` control pattern). 🔑 **NOT an independent strategy** — on all but the ~7–8 announcement days a year it is a redundant copy of G, so **never quote a `gf`-vs-G comparison**; that is comparing a strategy with itself. Its first UNIQUE observation is the first announcement day *after* the live seat starts skipping, and **2026-12-09 is NOT one** (G is still dry-run with the flag false that day, so G records it too) — making it **2027-01-27 at the earliest**. Runs `api_pacing_multiplier: 4.0`, the slowest heartbeat in the fleet, because the shared IBKR rate gate measured **72% of 62,946 calls waiting (mean 195 ms)** on 2026-12-07 and a 10th process is a real cost; **re-measure `/health` → `rate_gate` after it starts.** **Can never be armed:** its config must never carry `strategy.undefined_risk_live_ack`, which `StrangleStrategy`'s two-key gate requires. |

> ⚠️ **G was PROMOTED to the live paper seat on 2026-12-14** (after the close, settlement confirmed on
> both seats, all eight guards clear, `bl` demoted first). The four items below were the 2026-12-07
> preparation and all remain in force — the two-key gate, GH1-GH11, the G-1 split and the flip scripts.
> ✅ **G placed its first real orders on 2026-12-15 and the seat works** — 2 entries, 2 stops, 2 sides
> ran to settlement, **net +$169.10** (settled, `daily_summaries`), 0 errors, 0 restarts, peak margin
> ~1%. Two findings outrank the P&L: **(a) both stops filled BETTER than our own marketable limit**
> ($6.70 vs a $7.10 limit; $2.45 vs $2.55), against a dry-run record of **113 of 113 filling worse** —
> so the sim's stop pessimism is not being confirmed, though **ENTRY fills still have no live benchmark
> and that is where G's edge lives** (~$38/entry on a ~$468 credit). **(b) A GH7 breach: an untracked
> naked short sat on the account ~12 minutes** (see the ORDER-010 note below).
>
> 🔴 **Corrected 2026-12-15 post-settlement: this said "net ≈ +$293" and "the short put expired
> worthless by ~0.3 points (SPX 6895.28 against strike 6895)". BOTH ARE WRONG, and they were wrong in
> the same way — a pre-bell TICK was read as the close.** E#2's short put **settled ITM by 1.24 points**
> and cost **$124**, which the bot logged correctly and in full at 22:00:40:
> `Entry #2 put side settled ITM (SPX=6893.76 vs short 6895, 1.24pt intrinsic): booking $196.00
> (credit $320.00 - settlement $124.00) — NOT a worthless expiry`. So E#2 realized **+$91**, not +$215,
> and the day is **+$176.00 gross / +$169.10 net**. Nothing was misbooked — only my reading of it.
>
> 🔑 **The real finding is bigger than the $124: "the recorded intraday close" is NOT one number.**
> Measured across the fleet for the SAME session, each process having sampled its own last tick before
> the bell: **`c`/`g`/`gf` 6893.48 · `b` 6895.28 · `bl` 6895.90 · `f` 6896.01** — a **2.53-point spread**,
> and **the short strike 6895 fell INSIDE it**. Ask `bl` and the leg expired worthless; ask `g` and it
> settled ITM. One point is $100 here, so on this day **which process you asked decided the sign of
> ~$124–152 on that leg**.
>
> ⚠️ **This is a weakness in the SETTLEMENT-SPX GUARD's FALLBACK, not in the guard.** The guard
> correctly rejected the frozen after-hours $6,984.58 at 16:30, 18:00 and 20:00 — but each of those
> lines states it is "using the RECORDED close **$6895.28**", and settlement at 22:00 then used a live
> **$6893.76** (by then the quote was fresh and within tolerance, so the guard passed and never
> fired). That is defensible behaviour — a 22:00 live read is likelier than a tick taken 9 seconds
> before the bell — but **the log asserted a price that was not the one used**, which is this file's
> own "log lines must DERIVE, not assert" defect class.
>
> **Deliberately NOT fixed tonight.** Sampling the close at the bell, or settling from an official
> settlement print, is the right fix and lands in `strategy.py` — ECONOMIC to
> `scripts/measurement_clock.py`, so it resets the strict clean-day streak that gates real money.
> Bundle it. **Until then, do not read any single variant's `spx_close` as the session's close**, and
> expect a 0DTE strike within ~2.5 points of the close to be decided by sampling rather than by the
> market.
>
> Do not read one profitable session as validation; the dry-run record remains **not** evidence about
> live execution.
>
> 🔴 **ORDER-010 recurred on day 1, at 1 contract, and the monotonic-fill guard is BLIND to this
> variant.** E#2's put placed in two rungs; rung 1 was cancelled reading `0/1 filled` and **had
> filled** — broker held −2 where G booked 1. Read back afterwards, order `1760501598` still reports
> `filledQuantity: 0.0, totalSize: 0.0, sizeAndFills: '0/0', Cancelled/Rejected` while carrying
> `avgPrice: '3.30'`: it **never** reports a non-zero count, so "a cumulative fill cannot decrease"
> has no high-water mark to preserve. **What caught it was POS-003 / QTY-LEDGER**, HIGH alert at
> 11:32:12, naming conid, the −2 vs −1 and `$323.39 of premium OUTSIDE the booked record` — derived
> from the same cost-basis arithmetic ($3.2339 matches 3.30+3.20, excludes 3.20+3.20). Closed by one
> operator BUY @ $1.85; that P&L is in no `trade_entries` row and lands in
> `unattributed_overlay_pnl`. **Reconciliation is the working detector for this class; the order
> record is not and cannot be.** ⚠️ **1 contract is NOT a structural defence** — this arrived via
> multi-RUNG pricing, not partial fills.
>
> ⚠️ **The ~20s position-read lag quoted throughout this file measured 2m40s on 12-15** (remediating
> fill placed 11:33:04, visible between 11:35:17 and 11:35:42). The same staleness is why the A2 guard
> read `+0` against an expected `−1`. Re-measure before relying on the 20s figure.
>
> ✅ **First live firing of the `SETTLEMENT-SPX GUARD`**, 16:30: it rejected an after-hours read of
> $6,984.58 (1.30% above the recorded close) and used the recorded close — the guard built after the
> 2026-10-14 `bl` phantom −$12,710. Nothing was at stake (both strikes OTM either way), but it fired
> correctly and unprompted.
>
> Four things changed on 2026-12-07;
> no trading behaviour did. (1) The hard dry-run lock became a **two-key gate**: `dry_run=false` is
> deliberately insufficient — `strategy.undefined_risk_live_ack` must also equal an exact sentinel,
> and sizing is capped at **1 contract in code** (`MAX_LIVE_CONTRACTS`). The second key exists because
> `config_variant_*.json` is tracked in git and **a fast-forward pull can overwrite it in place
> despite skip-worktree**, so a one-key arm is one bad merge away from arming naked shorts.
> (2) **G-3** is drafted as [`docs/migration/G_HALT_CRITERIA.md`](docs/migration/G_HALT_CRITERIA.md)
> (GH1–GH11), derived from G's own record. (3) **G-1** is decided by splitting it. (4)
> [`scripts/flip_g_live.sh`](scripts/flip_g_live.sh) + `flip_g_rollback.sh` are built.
>
> 🔑 **This is a SWAP, not an addition, and the reason is measured:** G and `bl` both anchor to 8δ on
> the ONE shared paper account and chose the **same short strike on 42% of shared sessions** (both
> picked P 7175 on 2026-12-07). IBKR merges at `(conid, side)` while `bl` reconciles on
> `(conid, quantity)`, so two live seats sharing a strike inflate quantity and misdirect stop closes.
> **`bl` must be demoted first** — the script enforces the order and refuses unless the account is flat.
>
> 🔴 **B's halt criteria DO NOT transfer, and three of its ten rows are wrong for G rather than merely
> imprecise.** B's H1 rests on `pct_of_width × width × 100`, an expression that is **undefined** for a
> strategy with no wings. Worse, two of B's rows would have halted G on day one: **H3 (≥3 stops) fires
> on 20.5% of G's sessions**, and **H4 (≥4 consecutive stop-days) against G's measured streak of 14**.
> H6 ("naked short detected") is vacuous for a strategy that is naked by design. **G therefore gets no
> count-based hard halt at all** — its triggers are dollar- and integrity-based. Do not reach for
> `LIVE_HALT_CRITERIA.md` when reasoning about G.
>
> **Still outstanding before the flip — REHEARSED against the live VM 2026-12-08 19:41 ET**
> with `scripts/flip_g_live.sh --check` (added that day: runs all eight guards read-only and
> returns before the first mutation; `exit 1` = would abort, and the summary names every blocker
> in ONE pass). ⚠️ **Corrected 2026-12-08: this line listed the G-3 approval commit as
> outstanding and it is NOT — the operator adopted the halt criteria on 2026-12-07**
> (`ba3693eb`, *"Adopt as drafted, I commit"*, pinned to the document hash), so Guard 4 passes.
> A stale blocker on a go-live list is this file's own worst defect class; re-run `--check`
> rather than reading any list here.
>
> | guard | rehearsal verdict, 2026-12-08 19:41 ET | resolves |
> |---|---|---|
> | 1 broker session | ✅ pass | — |
> | 2 same-ET-day smoke PASS | ❌ blocks | run it Friday during RTH |
> | 3 two-key arming gate deployed | ✅ pass (live on the VM) | — |
> | 4 halt-criteria approval commit | ✅ pass (`ba3693eb`, 12-07) | — |
> | 5 FOMC window | ❌ blocks — *"first live session 2026-12-09 is an FOMC ANNOUNCEMENT day"* | a Friday flip's first session is Mon 12-14 |
> | 6 taxonomy declares new seat | ❌ blocks — VM still reads `g=dry_run_locked bl=live` | merge PR #8 + pull + clear `__pycache__` |
> | 7 account flat | ❌ blocks — 2 open positions at 19:41 | after the close + settlement |
> | 8 settled today | ❌ `bl` PENDING / ✅ `g` confirmed | settlement books ~21:45–22:37 ET |
>
> 🔑 **Guard 8's split verdict is the guard working, not a fault:** `bl` is the only variant
> holding real broker positions, so its `daily_summaries` row waits for real settlement, while
> the dry-run variants settle instantly at the close. That asymmetry is exactly why "flat"
> (~16:00 ET) is not "settled" (~21:45 ET). ⚠️ **FOMC is 2026-12-09.**

**Live-seat swap (2026-12-14) — `bl` → G. The seat left the `ic_0dte` group.** The live paper seat moved to **`g`**, the 0DTE SPX short strangle: **two naked shorts, no protective wings, no loss cap**, at **1 contract**. Every prior swap traded one defined-risk IC for another; this one changed the *kind* of risk the fleet places real orders with, which is why none of B's machinery transfers.

🔑 **It was a SWAP, not an addition, and the reason is measured.** G and `bl` both anchor to 8δ on the ONE shared paper account and chose the **same short strike on 42% of shared sessions**. IBKR merges positions at `(conid, side)` while `bl` reconciles on `(conid, quantity)`, so two live seats sharing a strike inflate quantity and misdirect stop closes. `flip_g_live.sh` enforces the order — `bl` demoted FIRST — and refuses unless the account is flat.

What followed automatically: `live_seat_id()` → `g`, the dashboard's canonical paths and PRIMARY view, and alert identity. What did NOT, and was done by the script: the agents' `read_db` (STEP 3). What had to be fixed by hand afterwards: `config_variant_g.json` and `config_variant_bl.json` were **not** `skip-worktree`'d (only b/c/d/e were), so the flip left them dirty — which would have blocked HOMER's nightly `git rebase`, and worse, would have let G's `undefined_risk_live_ack` be committed into a tracked sample. An armed sample is exactly the hazard the second key exists to prevent, since a fast-forward pull can overwrite these files in place. Both now carry the flag.

⚠️ **G's halt criteria are GH1–GH11 in [`docs/migration/G_HALT_CRITERIA.md`](docs/migration/G_HALT_CRITERIA.md) — `LIVE_HALT_CRITERIA.md` does NOT apply to this seat.** Three of B's ten rows are wrong for G rather than merely imprecise: H1 rests on `pct_of_width × width × 100`, **undefined** without wings; **H3 (≥3 stops) fires on 20.5% of G's sessions** and **H4 (≥4 consecutive stop-days) against G's measured streak of 14** would both have halted it on day one; H6 ("naked short detected") is vacuous for a strategy that is naked by design. G therefore gets **no count-based hard halt at all** — its triggers are dollar- and integrity-based.

⚠️ **The A2 %-of-width stop does not exist on this seat.** `narrow_spread_stop` is absent from G's config (it is `enabled=true, pct_of_width=0.4` on `bl`), so the paragraphs above describing B's acting stop describe the OLD seat. G runs strangle-specific per-side stops.

⚠️ **Nothing about G's live edge is established.** Its dry-run lifetime is +$3,922.55 over 131 entries at **t = 1.04** — a confidence interval containing zero — 77% of it earned in five days, on **simulated fills** throughout. Correlation with the old seat is +0.021, which is what made it the one structurally independent candidate; it is not evidence it works. Rollback is `scripts/flip_g_rollback.sh` (flatten G first).

**Live-seat swap (2026-10-09) — B → `bl`.** The live paper seat moved to `bl`, which runs **the same `BrandonHydraStrategy` code on a grid shifted to start at old-B's slot #6** (12:15 instead of 09:45). B keeps id `b`, is displayed as **B-A**, and continues as a dry-run shadow on its original clock — so it is the *control*, not a retired variant. Everything that follows the live seat followed automatically (`live_seat_id()` → `bl`, dashboard canonical paths, alert identity); the agents' `read_db` was repointed by hand (see the Agent Suite section). Two keys had been COPIED from b and had to be un-copied: `logging.log_dir` (bl was writing into B-A's log file and its shared `trades.json`) and `metrics_epoch_date` (b's 2026-07-24 swap date, which bl has no history before). Both are now pinned by `tests/test_variant_log_isolation_2026_10_09.py`.

⚠️ **The shift is not validated.** It is an out-of-sample experiment: in-sample the later slots looked best (#6 +$2,438, #7 +$3,223 across B's live era) but a 20,000-shuffle permutation on the per-slot spread returns **p = 0.597** — indistinguishable from random labelling — and the 13:15–15:15 slots have never traded. Do not quote slot-level in-sample figures as a reason it should work.

**Live-seat swap (2026-07-24, historical):** the live paper seat moved from C → B (B: dry_run_shadow→live, 10c→7c, 4-slot→7-slot; C: live→dry_run_shadow, alerts/Sheets off). Dashboard canonical/WS/widget views, Telegram alert identity, and the agent suite (`services/agents_config.json`) all follow whichever variant is live via `dashboard/backend/services/variant_readers.live_seat_id()` / dynamic `is_live`/`is_primary` — no other surface should hardcode "C" as the live bot. Swap runbook: `docs/migration/RUNBOOKS.md` RB-9 (RB-8 is the historical A+C go-live, kept for reference only). To reverse: `scripts/flip_bc_rollback.sh`.

> ⚠️ **D/E write a `daily_summaries` row at the 00:00 new-day reset, dated to the NEW day but
> carrying the PREVIOUS day's close with NULL OHLC (found 2026-10-19).** At midnight
> `get_last_spx_for_date(today)` finds no ticks, so `disk == 0`, so `_resolve_spx_close`'s guard
> (`if disk > 0 and …`) **cannot fire** and it falls through to a stale `current_price`. Calendars
> hit this because `CalendarStrategyBase` overrides `_had_trading_activity_today()` — a carried
> position makes the activity gate trivially true, so a summary is written every held day,
> including before any OHLC exists. Measured: **D 22 of 70 epoch rows, E 42 of 89**; 6 of D's carry
> real P&L on the wrong date (−$618.70, 10% of its epoch total). Example: D's 2026-10-16 close
> reads 7743.37 against a true 7660.94.
>
> ✅ **D's verdict is robust to it** — t = **−2.28** as recorded vs **−2.22** with the P&L re-dated
> to the prior row. Same sign, same magnitude; the NO-GO does not rest on the defect, and the
> TOTALS were never wrong, only per-day attribution, OHLC and market context. So do not quote D/E's
> **per-day** series or any regime/day-type analysis of them without accounting for these rows
> (`spx_open IS NULL AND spx_close IS NOT NULL` finds them).
>
> ⚠️ **Deliberately NOT fixed, and the obvious fix is worse than the bug:** making
> `_resolve_spx_close` return 0 when today has no ticks would let the phantom-summary guard skip
> the row — but `cumulative_pnl` is re-derived *from* `daily_summaries`, so that converts a
> misdated P&L into one **lost from the record**. The correct fix re-attributes the midnight
> settlement to the prior trading date, which is a calendar-lifecycle change needing its own audit.
> Both variants are dry-run-locked NO-GO, so nothing is at risk while it stands.
>
> ℹ️ A/B/C/F/G also show 1–5 NULL-OHLC rows — those are **market holidays** (09-07, 07-03, 06-19,
> 05-25, 04-03) with `net=0, placed=0`. Benign; don't chase them.

D and E both subclass `bots/hydra/calendar_strategy_base.py` (`CalendarStrategyBase`); D is byte-identical to its pre-lift body after the extraction. Both are **fully simulated (NOT stubbed)** — the entire entry/monitor/settlement lifecycle runs in dry-run; only the real-order placement path + go-live gates are intentionally absent. They cannot place real orders until a deliberate operator flip (D's verdict is currently NO-GO — see the D go-live docs).

> ⚠️ **B is NOT Brandon's strategy — audited 2026-09-28 against the actual video transcript**
> ([`docs/SOURCE_FIDELITY_AUDIT_B_C_2026_09_28.md`](docs/SOURCE_FIDELITY_AUDIT_B_C_2026_09_28.md),
> transcript at [`docs/sources/BC_brandon_jones_trojan_horse_uJSi0AvYcr8_transcript.txt`](docs/sources/BC_brandon_jones_trojan_horse_uJSi0AvYcr8_transcript.txt)).
> B implements **4 of the source's 10 stated rules**. The source requires **VIX 19–40**
> (*"my first criteria is the VIX must be between 19 to 40"*), **one trade per day**, entry at
> **9:31**, **no fixed stop** (*"you have a mental stop loss… in 90% of cases that is 100% true"*),
> and **hedging** as the adverse-move response. B has **no VIX floor, 7 entry slots, a fixed 40%-of-width
> stop, and both hedges disabled.**
>
> B is HYDRA's IC engine using three of his ideas (8δ strikes, GEX adjuster, 80% TP) on a
> MEIC grid he never proposed. **His 22.5% / "40% in a quarter" results are still NOT
> evidence for B and must not be cited at any go-live gate** — but as of 2026-11-16 the
> *reason* is no longer "B never trades his regime", and the paragraph that said so is
> below.
>
> ⚠️ **Corrected 2026-11-16: this said in bold red "B has traded 0 of 53 live days at
> VIX ≥ 19 … max VIX 20.25, one day ≥ 19 … applying his VIX filter retroactively still
> yields zero trades". Every one of those numbers is now false, and the claim inverted
> somewhere around 2026-10-22.** Measured from `daily_summaries` on B-A's own live era
> (81 days since the 2026-07-24 swap), VIX taken as max(open, close):
>
> | B-A, live era | |
> |---|---|
> | max VIX seen | **26.84** (not 20.25) |
> | days **traded** at VIX ≥ 19 | **10** (not 0) — 10-16, 10-22, 10-23, 10-26, 10-30, 11-02, 11-03, 11-05, 11-06, 11-10 |
> | record in his regime | **−$1,168.30**, mean −$116.83/day, **t = −0.15** |
> | record below VIX 19 | −$2,433.05 over 51 traded days, mean −$47.71, **t = −0.22** |
>
> So B now **does** trade Brandon's stated VIX band, and has done for about a month. The
> conclusion survives — it just rests on a measurement instead of an absence: **inside his
> regime B's edge is still indistinguishable from zero (t = −0.15) and no better than
> outside it.** "Make B faithful" would no longer delete the strategy, so that argument is
> retired too; the open question is now the ordinary one of whether a VIX floor helps, and
> at n=10 this record cannot answer it.
>
> 🔴 **The operator lesson is the file's own: a red warning that has gone stale is worse
> than no warning.** This one was quoted at go-live gates for three weeks after it stopped
> being true. Re-measure before citing — the query is four lines against `daily_summaries`.
>
> ⚠️ **Corrected 2026-10-06: this said "0 of 45 days (max seen 18.97). Its entire
> +$6,476.60 … Judge it on our own record (t = 0.83)". All three figures are now wrong,
> and the P&L one has CHANGED SIGN.** Re-measured against `daily_summaries` the same
> evening B's epoch rebase landed:
>
> | B, live era (since the 2026-07-24 swap) | |
> |---|---|
> | net P&L | **−$1,820.10** (not +$6,476.60) |
> | days / days with entries | 53 / 38 |
> | mean per day | **−$34.34**, SD $1,342.95 |
> | **t** | **−0.19** (was quoted as +0.83) |
> | win rate | 47.2% of all days, 65.8% of traded days |
>
> **t = −0.19 does NOT mean "B loses money" — it means the edge is indistinguishable
> from zero**, and the point estimate has merely crossed over. Neither the old
> +$6,476.60 nor this −$1,820.10 is a usable estimate of B's true edge; the noise
> dwarfs both. At this mean/SD it would take **~6,100 trading days (~24 years)** to
> reach |t| = 2, which is the measurability finding, not a performance claim.
>
> ⚠️ **Re-measured again 2026-10-09 — it moved AGAIN, by $1,388 in two days.** The live era is
> now **−$432.10 over 55 days, mean −$7.86/day, t = −0.04** (121 entries, 40 traded days). The
> −$1,820.10 figure above reconciles exactly as of its 10-06 measurement; 10-07 (+$1,335.70) and
> 10-08 (+$52.30) then moved the lifetime by **$1,388 on a 55-day record.** t = −0.04 is as close
> to literally no signal as this record has been. Do not quote any of these as B's edge — the
> point of three measurements in four days all landing differently IS the finding.
>
> For scale, over the SAME 55 days variant A (1 contract, 75pt) returned **−$23.55** against
> B-A's **−$432.10** at 7 contracts: size scaled the loss, not the edge.
>
> 🔴 **The whole positive record is one month.** August alone **+$5,373.20**;
> everything else in the live era **−$7,193.30**. October is −$6,494.35 in 4 days
> (10-01 −$3,700.40, 10-05 −$4,034.90). Excluding October the era is +$4,674.25,
> t = +0.59 — i.e. the sign of B's record depends on which weeks you include, which
> is exactly what a 25:1 noise-to-edge ratio looks like. Do not tune on it.

**Brandon Trojan Horse features (LIVE on B/C):** take-profit at 80% credit captured, GEX-aware strike adjuster (skips sides inside accel zones, shifts toward decel walls), GEX breach exit (closes IC after sustained 90s breach of decel wall), defensive overlay (debit spread / butterfly hedge), delta-target strike selection anchored to 8δ from the live Polygon chain (replaces HYDRA's OTM-multiplier).

> ℹ️ **The GEX accel-zone SKIP has been formally tested and it STAYS ON — but it is NOT
> validated (2026-11-22).** `PREREG_GEX_GATE_2026_09_29` asked only whether there was enough
> evidence to *remove* the skip. Out of sample, vetoed strikes breached **11/67 = 16.4%**
> against a distance-matched benchmark of **78/282 = 27.7%** — the direction the hypothesis
> needed, but **p = 0.0232 against a pre-registered α of 0.01**, so the rule returned
> **KEEP** and the hypothesis is **recorded FAILED and not retried**. No code changed.
>
> 🔑 **The in-sample finding would have gone the other way.** It rested on **0 breaches in
> 23** vetoes (p = 0.0062); tripling the sample moved the vetoed rate to 16.4% and the
> decision from "disable" to "keep". Quote the out-of-sample figure, never the 0-for-23 — and
> note that a veto's claim ("this strike is in danger") remains unproven while its cost in
> skipped entries is real. Any further question about the gate needs a NEW pre-registration,
> not this one re-run. Full record: [`docs/PREREG_GEX_GATE_2026_09_29.md`](docs/PREREG_GEX_GATE_2026_09_29.md) § RESULT.

Only HYDRA's credit+buffer stop runs in `hydra_stop_shadow` on B/C — parallel for head-to-head journal comparison, never acts on B/C.

**Dashboard:** a main-page **strategy picker** (Header, grouped dropdown from `/api/strategies/meta`) switches the live view between variants; **group tabs** at `/comparison/:groupId` render a group-aware head-to-head (the credit-IC renderer for `ic_0dte`, a debit-calendar renderer for `calendar_multiday`). The taxonomy-aware **`/api/strategies`** API (`/meta`, `/{id}/snapshot`, `/groups/{group_id}/comparison`) plus the existing `/api/dc/*` (D's isolated calendar DB) and `/api/variants/health` back these. **EOD auto-update:** the cumulative + end-of-day cards re-fetch automatically at the close (no reload). The legacy `/comparison` page is still gated by `DASHBOARD_COMPARISON_MODE_ENABLED=true`. End-of-day `VARIANT_COMPARISON_DAILY` Telegram alert from variant A + on-demand group-scoped `/compare`.

**Adding a new variant:** (1) add a `StrategyMeta` row (and a `GroupMeta` if it's a new cohort) to `shared/strategy_taxonomy.py` AND a registry row to `bots/hydra/registry.py` (`name → "module.path:ClassName"`) — this is the single source of truth that retires the old hardcoded `_VARIANT_IDS`; (2) create `bots/hydra/config/config_variant_<id>.json` on the VM; (3) create `deploy/hydra_variant_<id>.service`; (4) dashboard wiring (the `/api/strategies` endpoints + group renderers are taxonomy-driven; add a group renderer only if you introduced a new `pnl_shape`/structure family). Full recipe: `docs/NEW_STRATEGY_PLAYBOOK.md` + design rationale in `docs/STRATEGY_GROUPING_REDESIGN.md` (legacy detail still in `docs/HYDRA_VARIANT_TESTING_PLAN.md`).

**API pacing:** Each variant's config sets `strategy.api_pacing_multiplier` to scale the **heartbeat cadence** (10s × multiplier) — which drives `spread_snapshots`, the account-summary call, the state-file write and the cushion bars. Vigilant-mode stop checks are NOT scaled (safety-critical), and it touches no entry or stop decision.

> ⚠️ **Corrected 2026-10-06: this said "default 1.0 = A", and that default was
> actively harmful.** A is a **1-contract dry-run shadow that places no orders**,
> yet it was the only variant left at the full 10s heartbeat — measured at
> **~24% of the shared IBKR rate gate**, while the **LIVE seat B (at 2.5) got
> ~10%**. The live seat was being starved by a shadow.
>
> The gate itself was measured for the first time on 2026-10-05 (it had recorded
> nothing until `IBClient.rate_gate_stats` shipped): during RTH it ran at
> **4.82 req/s against a 5/s cap — 96% of capacity — with 99.2% of calls
> queueing and 564 ms of mean added delay on every IBKR request**. Read it any
> time with `curl -s http://127.0.0.1:8788/health` → `rate_gate`.
>
> **A is now 2.5**, matching the slowest dry-run tier. Current fleet: A 2.5 ·
> **B 2.5 (live)** · C 2.0 · D 2.5 · E 2.5 · F 2.0 · G 2.0 · H 2.5.
>
> ⚠️ Raising the gate cap itself (5 → 7, "B7") is NOT the obvious next step: it
> was **8 and was lowered to 5** on 2026-06-01 after a 429, and IBKR
> penalty-boxes the IP for ~10 min on repeat. Reduce demand before raising the
> ceiling.

**Polygon:** Variants B/C require `POLYGON_API_KEY` (Options Starter tier — `EnvironmentFile=-/etc/calypso/polygon.env` per `deploy/polygon.env.example`). If absent, GEX features silently disable; TP and narrow widths continue.

---

## Alert System (Telegram/Email)

```
HYDRA → AlertService → Pub/Sub (~50ms) → Cloud Function → Telegram/Gmail → User
```

Alerts are sent AFTER actions complete with actual results. The bot publishes to Pub/Sub non-blocking and continues. All timestamps in US Eastern Time (ET) — exchange timezone, DST handled.

**Telegram gets everything, at its normal priority — unaffected by anything below.** Email is narrowed to **CRITICAL only** (`shared/alert_service.py:_should_send_email`, changed 2026-08-28 — was HIGH+MEDIUM+several individually-listed exceptions before, and was generating 4-8+ emails/day from B alone into a personal inbox: every stop loss, every position close, every profit-target close, the daily summary). This is a pure priority check now — no per-type override list to keep in sync; to make a type email again, raise its entry in `DEFAULT_PRIORITIES` to CRITICAL.

| Priority | Telegram | Email | Examples |
|----------|----------|-------|----------|
| CRITICAL | ✓ | ✓ | Circuit breaker, emergency exit, naked position, daily halt, ITM risk close, intervention required |
| HIGH | ✓ | — | Stop loss, max loss, position mismatch |
| MEDIUM | ✓ | — | Position opened/closed, profit target, settlement complete |
| LOW | ✓ | — | Bot started/stopped, daily summary, entry skipped, vigilant exit |

Only **`g`** currently has `alerts.enabled: true` (the live seat since 2026-12-14); A/`bl`/B-A/C/D/E/F/`gf`/H have alerts disabled.

> ⚠️ **"Disabled" does NOT mean silent — corrected 2026-10-20.** This line used to
> say `bl` "is the sole source of every alert today", which is wrong in principle.
> The **L-C2 severity bypass** (`alert_service.send_alert`) delivers **CRITICAL and
> HIGH regardless of `alerts.enabled`** — deliberately, so a disabled config can
> never silence a naked position or a failed emergency close. Only LOW/MEDIUM are
> suppressed. So **any** variant can alert.
>
> In practice none other has: fleet-wide over the 10 days to 2026-10-20 the entire
> alert volume was **4 sends**, all from `bl`. The 6 historical `HYDRA_B` CRITICALs
> (09-24 → 10-08) were sent while **`b` itself held the live seat**, not from a
> dry-run shadow — a claim made and retracted during this audit. Note also that
> **POS-003 reconciliation is skipped outright in dry-run**, so its mismatch/orphan
> alerts can only ever come from the live seat.

AlertService auto-prefixes `[Nc]` on the title when `contracts > 1` (v1.24.0). 14 HYDRA call sites pass `contracts=entry.contracts` so the prefix appears on multi-contract events.

**Telegram credentials** in Secret Manager (`calypso-telegram-credentials`), not config files. **Email** address optionally in Secret Manager (`calypso-alert-config`).

```bash
# Test alerts in dry-run
export ALERT_DRY_RUN=true
python -c "from shared.alert_service import AlertService; AlertService({'alerts': {'enabled': True}}, 'TEST').circuit_breaker('Test', 3)"

# Cloud Function logs
gcloud functions logs read process-trading-alert --region=us-east1 --project=calypso-trading-bot --limit=50

# Dead-letter queue (failed alerts)
gcloud pubsub subscriptions pull calypso-alerts-dlq-sub --project=calypso-trading-bot --limit=10 --auto-ack

# Confirm the DLQ is actually WIRED (an empty queue does NOT prove this)
SUB=$(gcloud pubsub subscriptions list --project=calypso-trading-bot --format="value(name.basename())" | grep '^eventarc-.*process-trading-alert')
gcloud pubsub subscriptions describe "$SUB" --project=calypso-trading-bot --format="yaml(deadLetterPolicy)"
```

> ⚠️ **The DLQ was NOT functional until 2026-10-07.** `calypso-alerts-dlq-sub` had
> never been created (the pull command above returned `NOT_FOUND`) and no
> dead-letter policy routed anything to the topic — `docs/ALERTING_SETUP.md`
> created a dead-letter topic and never wired it, so a persistently-failing alert
> retried for the 24h retention window and was then **dropped with no record**.
> Now wired with `maxDeliveryAttempts=50` (deliberately high — alerts are
> time-sensitive, so retrying hard beats dead-lettering early into a queue nobody
> watches; the DLQ is FORENSIC). The delivery subscription is **eventarc-managed**,
> so **re-check `deadLetterPolicy` after any eventarc / Cloud Function redeploy.**

> ⚠️ **Corrected 2026-11-15 — the DLQ CANNOT engage on a delivery failure, and
> "retried for the 24h retention window" above never happened.** Established by
> probe (one alert, Gmail forced to reject the recipient with `553 5.1.3`):
> **exactly one invocation, no retry at the subscription's 10s minimum backoff nor
> in the 150s after, DLQ still empty.**
>
> The cause is our own code, not any retry setting. `process_alert` wraps its
> entire body in `except Exception` and **returns normally on every input**, so
> functions_framework always answers the push 2xx, Pub/Sub acks, and
> `deliveryAttempt` never leaves 1. `maxDeliveryAttempts=50` is therefore
> unreachable from any **application** failure — including the one you would most
> want retried, Telegram or Gmail being down. Such an alert is logged and
> **dropped**, both now and before 2026-10-07.
>
> What CAN still reach the DLQ is a failure where the function never returns 2xx:
> container start failure, OOM, timeout past `ackDeadlineSeconds: 600`, or a
> no-instance 5xx. For those the wiring is live and coherent — the
> eventarc-managed subscription carries `retryPolicy` 10s-600s backoff plus the
> 50-attempt dead-letter policy, and 50 attempts fit inside the 86400s retention.
>
> ℹ️ The function's `eventTrigger.retryPolicy: RETRY_POLICY_DO_NOT_RETRY` is a red
> herring: it is **not** what stops the retry (the backing subscription *does*
> retry), and the Eventarc trigger itself carries no retry field at all.
>
> 🔴 **Every application log line lands at severity DEFAULT in
> `run.googleapis.com/stderr` — the records carry no `severity` field at all.** So
> a `severity>=WARNING` filter matches **nothing this function logs**, which is a
> query I ran during this very audit and briefly believed. Match
> `textPayload:"..."` instead. Measured that way: **zero real delivery failures in
> the 30 days to 2026-11-15** (the only hits were the probe's own).

> ✅ **CLOSED 2026-11-15 — delivery failures now retry, and a human is told.**
> Two halves, both deployed:
>
> 1. **`process_alert` re-raises `AlertDeliveryFailed` when every *requested*
>    channel failed**, so the push answers non-2xx and the subscription's retry +
>    50-attempt dead-letter policy finally engage. **Only TOTAL failure raises** —
>    a partial failure must not, because the retry redelivers the whole message
>    and would re-send the channel that already succeeded (the 2026-11-11
>    duplicate-alert defect). Email is CRITICAL-only, so most alerts are
>    Telegram-only and "all failed" simply *is* "Telegram failed" there. Empty
>    message, bad JSON and unexpected internal errors still return without
>    raising — a retry cannot fix malformed data.
>    ⚠️ **The raise sits OUTSIDE the try/except and that is load-bearing**: inside
>    it the catch-all swallows it and acks, which is the original bug. Pinned by
>    `tests/test_alert_delivery_retry_2026_11_15.py` (23 tests, 8 mutation
>    controls).
> 2. **A log-based alert policy** (`deploy/monitoring/`, applied by
>    `setup_alert_delivery_monitor.sh`) — this project's **first** alert policy and
>    notification channel, there having been zero of each. Retry alone would only
>    move the silence later, since the DLQ is forensic and nobody watches it.
>    Its filter matches `textPayload`, **not `severity`**, for the reason above.
>
> Also now logged: **email requested but no recipient configured**, previously
> invisible (no attempt, no log, `results["email"]` left `None`).
>
> ℹ️ Known wart, deliberately unfixed: `_split_telegram_message` ANDs its chunk
> results, so a long message whose first chunk sent and second failed counts as
> total failure and the retry re-sends chunk 1. Bounded and rare.

> 🔴 **The raise alone did NOTHING until `--retry` was set — and this is the
> operator fact that matters most here.** `RETRY_POLICY_DO_NOT_RETRY` does not
> work at the Pub/Sub layer: **functions_framework catches the unhandled
> exception and answers the push HTTP 200.** Probed on the deployed fix — the
> full `AlertDeliveryFailed` traceback was in the log *and* the request log
> recorded **200**, one attempt, no retry. The subscription's `retryPolicy`
> (10s–600s) and dead-letter policy were live the whole time and simply could
> not be reached.
>
> The function therefore now runs `eventTrigger.retryPolicy:
> **RETRY_POLICY_RETRY**` (`gcloud functions deploy … --retry`). Re-probed after:
> **5 attempts, growing backoff, HTTP 500 each**, then purged with
> `gcloud pubsub subscriptions seek --time=now` before it could exhaust 50.
>
> Enabling retry is only safe **because the raise is narrow** — the catch-all
> still returns for unexpected internal errors, so a code bug cannot retry 50
> times; only a genuine total delivery failure raises.
>
> ℹ️ `--retry` **is sticky** (tested: a redeploy omitting it left
> `RETRY_POLICY_RETRY` in place), so a later deploy will not silently revert the
> fix. Pass it anyway and re-read it after any deploy — it is the one setting the
> whole fix rests on and no test can observe it:
> `gcloud functions describe process-trading-alert --gen2 --region=us-east1 --format="value(eventTrigger.retryPolicy)"`

> ⚠️ **`gcloud functions logs read` shows you NOTHING but platform noise, and
> that is not a symptom — it is the only stream there was.** `process-trading-alert`
> is **GEN_2** (a Cloud Run service), and until 2026-11-15 its application logs
> were being discarded at the source: the module configured logging with
> `logging.basicConfig(level=INFO)`, which **does nothing when the root logger
> already has a handler** — and `functions_framework` installs one before user
> code is imported. Measured: **60 days of Cloud Logging held ZERO "Processing
> alert" lines**, a record that fires on *every* invocation, while alerts
> delivered daily.
>
> ℹ️ **ERROR and WARNING were never affected** (they clear a WARNING root
> level). So this was blindness to every *successful* invocation, not to
> failures — which is why the 2026-11-11 duplicate-email investigation had to
> be settled from the request log instead of the function's own output. Fixed by
> setting the root level explicitly; pinned by
> `tests/test_alert_function_logging_2026_11_15.py`, whose tests **execute** the
> real config block rather than grepping it (the broken version contained
> `logging.INFO` too). Do **not** "simplify" it to `basicConfig(force=True)` —
> that tears out the platform's own structured handler.
>
> Read the logs either way; both streams are the same records:
> ```bash
> gcloud logging read 'resource.labels.service_name="process-trading-alert"' \
>   --project=calypso-trading-bot --limit=20 --freshness=1d \
>   --format="value(timestamp,severity,textPayload)"
> ```

> ⚠️ **The function had also NOT been redeployed since 2026-05-29**, while
> commit `9f9e7ad4` (2026-06-16) changed it — so its friendly `display_name`
> alert headers sat undeployed for five months. Harmless (the old code simply
> ignored the additive wire fields) but it is why alerts read `HYDRA_BL` rather
> than a display label. **`cloud_functions/` is NOT covered by the VM `git pull`
> deploy path** — it needs its own `gcloud functions deploy`, so a commit
> touching it is not live until someone runs that. Redeploy with NO trigger
> flags (`--source`, `--runtime`, `--entry-point` only): passing
> `--trigger-topic` can mint a SECOND eventarc trigger and double every alert.
> Re-check `deadLetterPolicy` afterwards (see the DLQ note above).

> ⚠️ **`Failed to publish alert to Pub/Sub: TimeoutError` did NOT mean the alert was lost — corrected 2026-12-05.** That ERROR line fired on every publish exhaustion, including the one case the module's own ALERT-DUP analysis says is the opposite: a `TimeoutError` means **OUR WAIT expired**, the publish is still in flight, the future cannot be cancelled or re-queried, and the message was most likely **delivered**.
>
> It is not hypothetical. **LOW/MEDIUM get `max_attempts = 1` — a SINGLE 5s wait** — which the first publish of a process routinely exceeds while the gRPC channel, DNS and auth token warm up. Measured fleet-wide: **54 exhaustions, every one a TimeoutError on LOW or MEDIUM** (40 `bl` LOW, 12 `b` LOW, 2 MEDIUM), **none on CRITICAL or HIGH**, and **14 of them the 09:30 morning re-auth alert** — i.e. the first publish of each trading day. So the likeliest reading was *an alert that was delivered, reported as lost*, at ERROR, in the exact line you would grep to find a real delivery failure.
>
> Now: a wait timeout logs **WARNING `Pub/Sub publish UNCONFIRMED`** (naming both possibilities — a duplicate is possible, a silent loss is not established) and dead-letters with reason `unconfirmed: …`; a **genuine** publish exception keeps ERROR and says the alert did NOT reach Pub/Sub. **So `failed_alerts.jsonl` entries written before 2026-12-05 are mostly probable SUCCESSES, not losses.**
>
> 🔑 Also fixed: the local content dump wrote the **operator's email address and phone field into the rotating log** on each of those 54 occurrences. It is now redacted (channel booleans kept — "was email even requested?" is the diagnostic part and is not personal data); the **dead-letter file still holds the full payload**, since that is the forensic record.
>
> ℹ️ The CRITICAL/HIGH Telegram bypass is **deliberately unchanged** on the timeout path. The original publish is uncancellable, so a bypass send CAN duplicate a CRITICAL — but a duplicate is an annoyance and a LOST critical can be a naked position nobody is told about, and unlike the retry this is a DIFFERENT channel. No CRITICAL/HIGH has ever reached that branch. The bypass message now says when delivery was unconfirmed.

Full deployment guide: [`docs/ALERTING_SETUP.md`](docs/ALERTING_SETUP.md).

---

## Agent Suite (5 Agents)

5 autonomous agents on systemd timers. The 4 narrative agents (APOLLO, HERMES, HOMER, CLIO) use `shared/claude_client.py` for the Claude API. **HERMES/CLIO/HOMER read the live variant's SQLite `backtesting.db` directly** (`shared/sheets_db_shim.py`, `agents_config.json` `data_source: "db"` / `read_db` pointing at `data/variant_<live>/backtesting.db` — repointed to `variant_g` at the 2026-12-14 swap (and to `variant_bl` at the 2026-10-09 one); **this one is a manual step on every seat swap** — though `flip_g_live.sh` STEP 3 now does it for you and leaves a `.bak-flip-g` backup, the agents do not follow `live_seat_id()`), not Google Sheets — `google_sheets.enabled=false` on every variant including the live seat; Sheets writes were retired in favor of the DB path (functionally complete 2026-07-17, see the Backtesting Database section). `shared/sheets_reader.py` remains as the legacy/fallback path for `data_source: "sheets"`. ARGUS is a bash health-check script (`services/argus/health_check.sh`, launched via `/bin/bash` in `argus.service`) that reads the state file and emits alerts (`notify.py`) — it uses neither the Claude API nor the DB/Sheets read path.

> ⚠️ **ARGUS's alert dedup had NEVER worked — fixed 2026-11-23.** `notify.py`
> wrote `argus_alert_state.json` into `data/`, but `argus.service` runs
> `ProtectSystem=strict` with **`ReadOnlyPaths=/opt/calypso/data`**, so every
> write failed `[Errno 30] Read-only file system`, was swallowed by the
> (deliberate) fail-open handler, and the state file **never existed**. Since
> `_recently_alerted()` then always returns False, `ARGUS_DEDUP_WINDOW_S = 3600`
> was a no-op and a **sustained** failure would alert on every 15-minute tick —
> **96/day where 24 was intended.** Now written to `intel/argus/`, the directory
> the unit already grants; **do not "fix" this by adding `data/` to
> `ReadWritePaths`** — a health checker should not have write access to the
> trading data directory, and a test rejects that specific change.
>
> 🔴 **ARGUS was NOT health-checking the LIVE PAPER SEAT — for ~2 months (fixed
> 2026-12-07).** Its `VARIANT_IDS` read `("b" "c" "d" "e" "f" "g")`: **no `bl`**
> (the live seat since 2026-10-09) and **no `h`** (created 2026-09-23). So the
> health monitor watched a dry-run shadow and not the bot placing real paper
> orders — the one variant whose freeze or stale state actually costs money, and
> precisely the gap the list's own comment claimed to have closed ("all six are
> watched regardless so a future live-seat swap needs no code change here"). That
> promise failed on the very next swap, because **`bl` was a NEW id**, not one of
> the six.
>
> ⚠️ **This is the FIFTH recorded instance of one defect** — a fleet list written
> against the variants that existed when the line was authored: 2026-09-19 (the
> emergency stop omitted D/E/F/G), `ab63407` (the GCS DB backup covered a shadow,
> not the seat), 2026-11-16 (the **gating** nightly audit omitted the live seat),
> 2026-11-22 (eight runbook stop commands named a retired seat), and now this.
> The list is therefore no longer trusted to hand-maintenance:
> `tests/test_variant_gf_shadow_2026_12_07.py` derives the requirement from
> `shared/strategy_taxonomy.py`, so **a new variant fails a test until ARGUS
> watches it**. Variant A is deliberately absent — it is covered by ARGUS's
> inline checks, not by `check_variant_health()`.

> ℹ️ **An ARGUS `Health Check Failed` HIGH alert right after a fleet restart —
> OR right after a new variant is installed — is expected, not a fault.** It
> polls every 15 min and will catch the fleet mid-restart; it passes again on the
> next cycle. Seen 2026-10-01, 2026-11-23, and 2026-12-07 (`hydra_variant_gf
> service is not running`, because `enable --now` installs the unit file seconds
> before the process is up, and ARGUS happened to poll in that window). Confirm
> with `systemctl start argus.service` once the fleet is settled, then
> `systemctl reset-failed argus.service` to clear the red.

| Agent | Service | Schedule | Purpose |
|-------|---------|----------|---------|
| APOLLO | `apollo.service` | 8:30 AM ET weekdays | Pre-market scout (overnight news, VIX, expected move) |
| HERMES | `hermes.service` | **11:00 PM ET** weekdays | Daily execution quality analyst |
| HOMER | `homer.service` | **11:30 PM ET** weekdays | Automatic HYDRA Trading Journal updates |
| CLIO | `clio.service` | Sat 9:00 AM ET | Weekly strategy analyst |
| ARGUS | `argus.service` | Every 15 min | Health monitor (bot process, API, OAuth) |

> **Corrected 2026-09-19: HERMES and HOMER run at 23:00 / 23:30 ET, not 19:00 / 19:30.** They were
> moved past settlement in `14205f2` because settlement completes ~21:45–22:37 ET — so at 7 PM the
> daily analysis and the journal HOMER commits to git were both built on unsettled numbers. The
> timer files are authoritative (`OnCalendar=Mon..Fri *-*-* 23:00:00 America/New_York`); this table
> had not followed.

> **Telegram: APOLLO and CLIO are SILENCED since 2026-10-11 — they still run and still write
> their reports.** The operator reads none of the narrative reports, and the four agents were
> sending ~32 notifications a month into a feed nobody opens. Cost was never the issue (~$10/month
> measured from their own token logs — 0.8% of one day's SD on B); the notifications were.
> Per-agent switch: `shared/agent_alert_policy.py`, resolving
> `config[agent]["alerts"]["enabled"]` → a bare bool → `config[agent]["telegram_alert"]` (HOMER's
> existing spelling) → the shared `config["alerts"]["enabled"]`. Set `enabled: true` under the
> agent in `agents_config.json` to restore; backup at `agents_config.json.bak-2026-10-11-silence`.
>
> **Why silence rather than disable:** APOLLO calls `fetch_market_snapshot()` live and has NO
> historical mode, so its inputs (overnight news, pre-market VIX) are stored nowhere — a day not
> written can never be reconstructed. CLIO's inputs are persisted (so its gaps are recoverable)
> and **HERMES's daily report is read by HOMER into the journal** (`data_collector.py:114`), which
> is why HERMES keeps alerting and is not a cut candidate. HOMER keeps alerting too: its failure
> alert is the one notification that matters.

**Config:** Template `services/agents_config.json.template`; production `services/agents_config.json` (gitignored, on VM only). Shared: `anthropic` API key, `google_sheets` credentials, `alerts` settings.

### HOMER (Trading Journal Writer)

Updates `docs/HYDRA_TRADING_JOURNAL.md` after market close. **Current mode is DB-primary, not Sheets-primary** (per the Agent Suite note above — `agents_config.json` has `data_source: "db"`, `read_db` pointing at the live variant's `backtesting.db`); the Sheets-centric flow below describes the legacy `data_source: "sheets"` path and predates the 2026-07-17 DB migration — needs a closer pass to confirm exactly how steps 1-2 and the fallback chain map onto db mode. Flow:

1. Detect missing trading days (compare journal vs the configured data source)
2. Collect Daily Summary + Positions + Trades data (DB tables in db mode; Sheets tabs in legacy sheets mode) + metrics file
3. Fill gaps from fallback sources (HYDRA log file for stop times/P&L; P&L identity derivation)
4. Update sections 1, 2, 3, 4, 5, 8, 9
5. Use Claude API for narrative sections (observations, assessments)
6. Validate journal structure, commit + push to git
7. Send Telegram alert on completion/failure

> ⚠️ **The journal's own numbers were silently wrong for two months — fixed 2026-10-09.**
> `JournalParser` located blocks by scanning `section_2_start + <constant>` lines, and
> section 2 grows one line per trading day. Two constants were outgrown, failing in
> opposite ways: the **Cumulative Metrics** block drifted 31 lines past its 180-line
> window and simply stopped being updated after **2026-08-04** (the journal advertised
> `cumulative_pnl: 15628.27` against an actual, epoch-rebased **−432.10**), while the
> **P&L Verification** list's 30-line inner window returned a *wrong* end, so every new
> day was inserted at the same mid-list line — 61 rows ended up in reverse order spliced
> between Mar 19 and Mar 20. HOMER logged a WARNING for the first and **nothing** for the
> second, and reported success both times. Scans are now bounded by the next `## ` heading
> (`_section_scan_end`), the two "block not found" messages are ERRORs, and the list was
> re-sorted (verified as a pure permutation). Pinned by
> `tests/test_journal_window_drift_2026_10_09.py`, which includes invariants on the
> committed journal — chronological order, no duplicate dates — that would have caught the
> splice the day it started. Separately: `get_appendix_f_current_config_range` is **dead
> code** (no caller) looking for a "(Current, …)" heading the journal has never had;
> Appendix F is an archive abandoned at v1.5.1.

**Fallback chain for missing trade records** (as documented for legacy Sheets mode — unverified against current DB-primary mode, see note above):
1. Google Sheets Trades tab (primary in sheets mode; DB `trade_entries`/`trade_stops` tables in db mode)
2. HYDRA log file (`logs/hydra/bot.log`) — parses MKT-025 stop events
3. P&L identity derivation — `missing_debit = total_stop_debits - sum(known_debits)`

```bash
# Manual run
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -m services.homer.main'"

# Dry-run (parse + collect, don't write)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -m services.homer.main --dry-run'"

# Backfill historical data into SQLite
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -m services.homer.main --backfill'"
```

### Daily correctness + governance checks (`calypso_health_checks`)

A `oneshot` unit on a timer at **03:45 UTC Mon–Fri** (= 22:45 ET the prior trading day, after settlement). It runs
three scripts in a deliberate order: `measurement_clock` (non-gating, `-` prefixed — the 15-clean-trading-day
real-money gate), `audit_telemetry_health` (non-gating), then `audit_fleet_correctness --alert` (**GATING** — its
exit code is the unit's).

**Read the exit code, not just red/green:**

| code | meaning |
|---|---|
| 0 | every variant audited, every identity holds |
| 1 | an identity **BREAK** — the data disagrees with itself |
| 2 | at least one variant **could not be audited**; no break found elsewhere |

> ⚠️ **Code 2 did not exist until 2026-11-16, and the gap it names had been active for over two weeks.** The unit
> had crashed on **8 of its last 13 runs** (10-31, 11-03→06, 11-11, 11-13, 11-14) with
> `sqlite3.OperationalError: unable to open database file` — and because a crash also exits 1, each one presented
> as a **P&L identity break** on a fleet whose identities were all holding. Nobody saw it because a failed systemd
> unit is invisible unless you run `systemctl --failed`. Four defects, two scripts, one unit:
>
> 1. 🔴 **`VARIANTS` did not contain `bl` — in EITHER audit.** The live paper seat since 2026-10-09 was not audited
>    at all by the check that gates real money. **Third** time a fleet list here was written without the live seat
>    (emergency stop 2026-09-19; GCS DB backup `ab63407`). Now pinned against
>    `strategy_taxonomy` — every `PAPER` strategy must appear in both lists — not against the string `"bl"`.
> 2. **`_ro()` returned a handle it had not proven readable.** `sqlite3.connect` is lazy, so a WAL database whose
>    `-shm` sidecar cannot be created fails on the first **execute**. It now probes at open time.
>    `audit_telemetry_health._ro` was worse (no `exists()`, no `try`) and its crashes were **silent**, since that
>    check is `-` prefixed.
> 3. **A crash aborted the variant loop**, so every variant after the failing one was never audited and nothing
>    said so. Both audits now contain failures per variant.
> 4. **An unreadable DB reports `UNAUDITABLE`, never `SKIP`.** `SKIP` does not gate, so an unreadable live-seat
>    database read as routine.
>
> **Why the unit now carries `ReadWritePaths=/opt/calypso/data`.** A read-only connection to a **WAL** database
> must be able to **create** the `-shm` sidecar, and when the last writer closes cleanly SQLite deletes
> `-wal`/`-shm` — so a reader arriving after that has to make one. Under `ProtectSystem=strict` the whole tree is
> read-only, so it could not. `mode=ro` still forbids writing the databases themselves. **The code fix alone was
> not enough**: without this line those 8 of 13 crashes would simply have become 8 of 13 honest non-audits. Proven
> by an A/B under the real sandbox against a staged WAL-with-no-shm: without the grant → exit 2 `BL UNAUDITABLE`;
> with it → exit 0 `BL OK`. The unit's `Description` no longer claims it "writes nothing", because that is now false.

First green run, 2026-11-16: `ok BL OK — 26 summary days, 42 entries — all identities hold`.

**The non-gating telemetry check also audits the FEEDS (added 2026-11-24).** Same failure shape as
everything else in that script, one layer down: the instruments can be recording perfectly while the
prices going into them are 20 minutes stale. Per variant, for the last session that actually had
regular hours, it counts the strategies' own delayed-quote warnings:

| result | meaning |
|---|---|
| **0** delayed warnings in RTH | real-time — the one healthy answer |
| **>0** | `FEED_DELAYED`, naming the symbol **and** which of the three subscriptions to check |
| **no RTH lines at all** | `UNCHECKED` — never reported as "ok" |

> 🔑 **That last row is the whole design, not a nicety.** A zero has two causes — the feed is fine, or
> nobody looked — and a silent detector is indistinguishable from a restored subscription. That is
> exactly why the 2026-11-23 verification had to prove the detector was live (E priced SPY at 723.65,
> and the same code emitted the warning at 15:58 the Friday before) before its 0 was believed.
> Reporting an unexamined day as healthy is how the 2026-11-02 lapse survived **20 days**.
>
> ℹ️ **Non-gating by intent.** A delayed feed on two dry-run-locked strategies must not fail the unit
> that gates real money. It reports; it does not gate.
>
> ⚠️ The log directory is read from each variant's **`logging.log_dir`**, not derived from
> `HYDRA_VARIANT_ID` — that key BEATS the variant id, which is how `bl` spent its first days writing
> into `b`'s log file. A checker that guessed the path by convention would audit the wrong strategy.
>
> Pinned by `tests/test_feed_freshness_audit_2026_11_24.py` (25 tests, 9 mutations verified). One of
> its controls renders the **real** format string out of `base_strategy.py` and caught, on its first
> run, that the warning uses `(6509=%r)` rather than `(6509='%s')` — the regex happened to be right,
> but only by luck.

> 🔴 **FIXED 2026-11-16, and the impact was worse than first recorded: this check's `--alert` had never
> delivered a single alert.** `audit_telemetry_health` passed `alert_type="data_quality"` as a **string** where
> `AlertService` expects the `AlertType` enum, and every run logged
> `Alert gate error (failing open, alert sent): AttributeError: 'str' object has no attribute 'value'`.
>
> **That log line was false, and believing it is what hid the bug.** The gate did fail open — but the send then
> reached the Pub/Sub payload build, hit `.value` on the same string, and **raised again, out of `send_alert`
> entirely**. Verified against the pre-fix code: `RAISED: AttributeError`, nothing published. The script catches
> that into `(alert failed, non-fatal: …)` printed to a systemd unit nobody reads. So the real finding is not
> "alerts daily without dedup" (what this note said for most of a day) — it is **silence**.
>
> Three fixes, because one would have left the class open:
> 1. the call site passes `AlertType.DATA_QUALITY`;
> 2. **`send_alert` coerces a str at the boundary** — by value, then by member name, else the new
>    `AlertType.UNCLASSIFIED` — so the next call site that does this is delivered AND gated instead of lost;
> 3. the gate's log line now **derives** ("gate SKIPPED for this alert … delivery continues below") instead of
>    asserting an outcome it cannot know. Same defect class as the 2026-10-07 "log lines must derive" finding,
>    in a line whose wording actively misdirected this investigation.
>
> ℹ️ The **gating** sibling `audit_fleet_correctness` passes the enum and was never affected — only the
> non-gating telemetry check was silent. Pinned by `tests/test_alert_type_coercion_2026_11_16.py` (12 tests,
> including controls that reproduce BOTH failures — the gate's and the publish path's).

### Backtesting Database (`data/backtesting.db`)

SQLite populated live by HYDRA's `DataRecorder` + backfilled by HOMER. Current schema: **v21** (`daily_summaries.entries_failed`, added 2026-11-20). The live VM was on **v20** on every variant as of 2026-10-14; each one migrates itself on its next start.

> ⚠️ **This said v8 until 2026-10-14**, twelve versions stale, with a date (2026-04-21) that made it look current. Read the version from the database, not from here:
> `SELECT value FROM schema_info WHERE key='version';` — note the table is a **key/value** pair, so `SELECT version FROM schema_info` fails (a mistake made twice while writing this).

| Table | Content | Rows/day |
|-------|---------|----------|
| `market_ticks` | Heartbeat snapshots (~11s: SPX, VIX, trend, state) | ~1,500 |
| `market_ohlc_1min` | 1-min OHLC from ticks | ~390 |
| `trade_entries` | Entries (strikes, credits, signals, OTM, Greeks, bid-ask, slippage, margin, contracts) | ~3 |
| `trade_stops` | Stop events (debit, P&L, trigger, mid, slippage, salvage, contracts) | 0–3 |

> ⚠️ **`trade_stops.cascade_gap_seconds` was measuring OVERNIGHT time, not a cascade
> (fixed 2026-11-02).** `_last_stop_time` was set on every stop and never cleared at
> the daily rollover, so the FIRST stop of each day reported the gap to the PREVIOUS
> DAY's last stop. Measured on the live seat: n=9, max **86,433s = 24h 0m 33s**, with
> 2 of 9 over an hour. Rows written before the fix are affected — treat any
> `cascade_gap_seconds` above a few hundred seconds as an overnight artefact, not a
> cascade. It nearly supported a wrong conclusion during the exit-path slippage
> investigation that same day.
>
> ⚠️ **`trade_stops.slippage_on_close` is not pure execution either** — its
> `quoted_mid_at_stop` operand is the last monitor-loop snapshot, not a close-time
> quote, and the mean differs **4.6×** between `early_close` and `stop_loss`. Split
> by `exit_reason` and read the caveat under the Stop Anti-Spike Filter section
> before quoting any figure from this column.
| `daily_summaries` | EOD totals (SPX OHLC, VIX, P&L, entry/stop counts, contracts_per_entry, **`entries_failed`** v21) | 1 |

> 🔴 **`entries_placed=0` did NOT mean the bot sat the day out — read `entries_failed` too
> (v21, 2026-11-20).** Five live-seat days since the 2026-10-09 epoch — **10-27, 11-02, 11-04,
> 11-06, 11-10** — carry real P&L and real commission with `entries_placed=0`,
> `entries_stopped=0` and zero rows in `trade_entries`/`trade_stops`. On those days **every slot
> was attempted and every one failed part-way and was unwound**, which cost up to **$2,203 in a
> single session** while the books recorded the shape of a quiet day.
>
> ⚠️ **The totals were never wrong and no identity ever broke** — the failed attempt's round-trip
> price P&L is in `unattributed_overlay_pnl` (ORDER-010) and its fees in `commission`, and the I5
> audit *correctly* treats a day whose whole gross IS that residue as reconciled. Only the FACT
> was unrecorded. Measured epoch-wide on `bl`: **43 failed attempts over 14 days costing
> -$3,954.80 — 67% of its entire recorded loss came from entries that never became positions.**
> **22 of 43 failed at leg 3 (short call), 14 at leg 4 (short put)**: the protective longs are
> bought first *by design*, so a failure leaves the bot holding what it paid for. That ordering
> is NOT a defect (the alternative leaves a naked short) and was not changed.
>
> $3,434 of that was the already-fixed **Nov 2-11 OPRA option-feed lapse** — which is the point,
> not a mitigation: that incident took five sessions to find, and its own post-mortem concluded
> *"a blocked bot and an idle bot look identical on the dashboard."* Now `entries_failed` says
> which. **NULL on a pre-v21 row means "not recorded", 0 means "recorded, none" — do not read
> NULL as a clean day.** The nightly audit prints one non-gating NOTE naming such days.
| `spread_snapshots` | Per-entry cost-to-close every ~10s; leg-level mid/bid/ask | ~3,000 |

> ⚠️ **`BROKER-RECONCILE … LEG-FATE MISMATCH` is NOT proof of a booking error on a day with a failed entry attempt (corrected 2026-12-05).** The line used to say in its own text *"a non-empty set here is a real booking error, not noise"* — and on both days it ever fired it was noise:
>
> | day | flagged | what it actually was |
> |---|---|---|
> | 2026-11-30 | `[('P', 7305.0)]` | 1 failed attempt, failed at leg 2 — **Long Put 7305** |
> | 2026-12-04 | `('C',7335)`, `('C',7340)`, `('C',7345)` | 2 failed attempts, call legs **exactly those three** |
>
> A failed attempt buys legs and unwinds them, so IBKR realizes P&L at those conids — but it never becomes a `trade_entries` row, so `_classify_legs_vs_expiry` cannot see it and judges the strike from the **surviving** entry that shares it (a short that ran to settlement is one-directional → `expired`). One failure one key, two failures three keys. **The TOTALS were never wrong** — that money is in `unattributed_overlay_pnl`, and the `DECOMPOSED` line above already names the orphan legs.
>
> The alarm is now **split, because the two directions are not equally confounded**:
> - **`LEG-FATE MISMATCH (TRADED-NOT-REALIZED)` — ERROR always.** An unwound attempt can only ADD realizations, never remove one, so this direction is unconfounded.
> - **`(EXPIRED-BUT-REALIZED)` — ERROR when `entries_failed == 0`** (confound absent; the 16/16 prediction of 2026-11-13 holds) and **`LEG-FATE UNRELIABLE` at WARNING otherwise.**
>
> ⚠️ **The WARNING is a downgrade, not an all-clear, and says so.** Failed attempts' legs are recorded in **no table** — only the `entries_failed` COUNT (v21) — so their strikes cannot be subtracted. Cross-check the `Unwinding N partially filled legs` lines in the log before dismissing one. Suppressing the alarm outright would blind the only **broker-sourced** check of the 2026-10-14 family (−$12,710 of phantom record from OTM expiries booked ITM off a day-stale SPX).
| `skipped_entries` | Counterfactual (entries rejected by MKT-011) | 0–3 |
| `entry_mae_mfe` | Max Adverse / Favorable Excursion per side | 0–6 |

> 🔴 **`entry_mae_mfe.mae_value` is NOT a loss — it is the worst COST-TO-CLOSE.** The column holds
> `MAX(spread_value)` and `mfe_value` holds `MIN(spread_value)`. On a **credit** structure the two
> differ by the whole credit, so reading "Max Adverse Excursion" as "worst loss" overstates it by
> the premium collected. Worked example, variant G 2026-11-19 E#1 put: `put_credit` **$1,555**,
> `mae_value` **$1,625**, actual worst unrealized loss **$70**, realized **−$195**. Across G's 131
> entries, peak unrealized *loss* per side is **$302.50** while 6 sides show `mae_value ≥ $1,000`
> — every one a healthy high-credit day. **To get a loss, subtract that side's credit.** Same
> defect family as GEX printing STRIKES into a contracts slot and "SPX DELAYED" about a SPY quote:
> right number, wrong unit. It nearly shipped a GH3 alert that would have fired 6 times on good
> days and still missed the hazard (see `docs/migration/G_HALT_CRITERIA.md` §3.3).
| `shadow_entries` | OTM-based shadow selection (observation only) | 0–3 |
| `schema_info` | Schema version | — |

```sql
-- SPX price at a specific time
SELECT timestamp, spx_price, vix_level FROM market_ticks WHERE timestamp LIKE '2026-05-20 11:15%';

-- Daily P&L roll-up
SELECT date, net_pnl, entries_placed, entries_stopped FROM daily_summaries ORDER BY date DESC LIMIT 20;

-- Entries with OTM distances
SELECT date, entry_number, entry_time, spx_at_entry, short_call_strike, short_put_strike,
       otm_distance_call, otm_distance_put, total_credit, contracts
FROM trade_entries WHERE date = '2026-05-20' ORDER BY entry_number;
```

---

## HYDRA Dashboard (v2.0.0)

Real-time read-only monitoring. **100% read-only — zero changes to the bot.**

### Architecture

```
Browser → nginx:8080 → React SPA + /api/* proxy → uvicorn:8001 (FastAPI)
                                                      ↓ reads
                                              hydra_state.json (1s poll)
                                              hydra_metrics.json (10s poll)
                                              backtesting.db (30s poll, WAL mode)
                                              bot.log (2s tail)
                                              intel/*/*.md (agent reports)
```

| Service | Port | Description |
|---|---|---|
| `dashboard.service` | 8001 (localhost) | FastAPI backend (uvicorn, 1 worker) |
| nginx | 8080 (public) | Reverse proxy + static file server |

**Stack:** FastAPI + uvicorn, SQLite `PRAGMA query_only=TRUE`, WebSocket broadcaster. Frontend: React 19 + TypeScript + Vite, Tailwind CSS v4, Zustand, Recharts, TradingView Lightweight Charts. PWA-installable. iOS Scriptable widget at `dashboard/scriptable/HYDRA_Widget.js`.

### Pages

| Page | Route | Content |
|---|---|---|
| Dashboard | `/` | Header **strategy picker** (grouped dropdown, taxonomy-driven) switches the live view across variants; live entries, SPX chart, cushion bars, P&L w/ comparison context, position heatmap, perf metrics, agents, log feed. **EOD auto-update**: cumulative + end-of-day cards re-fetch at the close (no reload). Calendar variants (D/E) render a debit-calendar view instead of the IC view. |
| History | `/history` | Calendar heat map, week/month summary cards, day drill-down + session replay, CSV export |
| Analytics | `/analytics` | 4-tab: Performance / Entries / Stops / Market |
| Group comparison | `/comparison/:groupId` | Group-aware head-to-head — credit-IC renderer for `ic_0dte`, debit-calendar renderer for `calendar_multiday` (never mixes the two) |
| Double Calendar | `/dc` | D's calendar status from its isolated `dc_calendar.db` (debit-native, not comparable to the IC pages) |
| Long Gamma | `/long-strangle` | Variant H's native view from its isolated `long_strangle.db`. Its own page because every other renderer assumes premium was COLLECTED. Shows max loss as a **fact** (the debit, known before entry), the **peak next to the exit** (a long strangle can touch +50% and give it back in a minute — that gap is the measurement), and declined entries with their counterfactual. Tab renders only when the `long_gamma_0dte` group is registered. |
| Comparison (legacy) | `/comparison` | N-variant panels (gated by `DASHBOARD_COMPARISON_MODE_ENABLED`) |

### Key API endpoints

| Endpoint | Description |
|---|---|
| `GET /api/health` | Health check — `status`, `clients`, `state_loaded`, `state_date`, **`state_file_age_seconds`** (v2 2026-11-21). Reads the state file LIVE; it used to report a cache that went permanently stale (see the conditional-polling section's callout) |
| `GET /api/hydra/state` | Current HYDRA state |
| `GET /api/hydra/bot-config` | Config flags (read directly from `bots/hydra/config/config.json`) |
| `GET /api/hydra/entries?date=...` | Entries for a date |
| `GET /api/hydra/summary` | Daily summary (P&L, entries, stops, contracts_per_entry) |
| `GET /api/metrics/cumulative` | Lifetime metrics |
| `GET /api/metrics/daily?days=30` | Daily summaries for calendar |
| `GET /api/market/ohlc?date=...` | 1-min OHLC for SPX chart |
| `GET /api/agents/status` | Agent last-run times |
| `GET /api/metrics/{comparisons,performance}` | Historical context for the panel |
| `GET /api/variants/{health,list,comparison,aggregate}` | Variant discovery + cross-day analytics |
| `GET /api/strategies/{meta,{id}/snapshot,groups/{group_id}/comparison}` | Taxonomy boot payload, per-strategy live snapshot, group-scoped head-to-head (also `groups/{group_id}/aggregate`) |
| `GET /api/dc/status` | D's isolated calendar status (reads `dc_calendar.db` + `dc_open_trades.json` sidecar) |
| `GET /api/long-strangle/{status,recent}` | H's isolated long-gamma status (reads `long_strangle.db`). Debit-shaped payload — no `total_credit`, no spread width. `available:false` when H has never recorded a row, which is today's expected response. |
| `GET /api/widget` | Flat JSON for the iOS Scriptable **Small** widget (live seat only). One of two endpoints that also accept a scoped `X-Widget-Token` header (read-only, revocable) — see the widget-token note under Access & auth |
| `GET /api/widget/fleet` | All 9 strategies for the **Medium/Large** widget, grouped by comparability with per-row `days` of history. Deliberately **no global ranking** — cross-group P&L is not comparable, raw dollars rank by position size, lifetimes span different eras (bl 9 days vs c 94), and 8 of 9 are dry-run. Same widget-token scope. |
| `WS /ws/dashboard` | Real-time updates |

### Front-end performance budget (2026-11-16)

Three independent client-side faults made the dashboard feel "stuck on loading" on a phone.
None of them was the server: in the nginx access log for the reported session **every request
was answered 200 in ~3ms**, one WebSocket connected and stayed up, no reconnect loop, no
backend error. Read that order of elimination first next time — `/var/log/nginx/access.log`
gives you per-request status and bytes, and nginx logs a **WebSocket at CLOSE, not at open**
(the byte count is cumulative), which is easy to misread as a 69-second connect delay.

| fault | was | now |
|---|---|---|
| single JS chunk | **1,057,495 B** (313 kB gzip) parsed before *anything* rendered, login form included | **416,025 B** eager (133 kB gzip) — **−61%**; measured live over TLS at **153,856 B gzip vs 367,366 B** |
| whole-app re-render | 7 components called `useHydraStore()` with **no selector** = subscribe to the whole store; the worst was `useWebSocket()` in **`App`**, so every push reconciled the entire routed tree, at ~**1.5 pushes/s** (backend state 1.0s + logs 2.0s) | `useWebSocket` reads ACTIONS via `getState()` and subscribes to **nothing**; the other six use scoped selectors |
| no request deadline | **all 23** `fetch("/api/...")` sites had no timeout/AbortController/signal, **and** the service worker's `NetworkFirst` for `/api/*` had **no `networkTimeoutSeconds`** — an unbounded wait with a good cached response sitting there | every call goes through `src/lib/apiFetch.ts` (10s deadline); SW falls back to cache at **5s** |

Also fixed: the **2s** pollers could stack five requests under a 10s deadline (`src/lib/startPolling.ts`
skips a tick while one is in flight — deliberately **not** applied to the 30s pollers, where the
deadline is shorter than the interval so overlap is impossible); and `useBotConfig` fetched
`/api/hydra/bot-config` **twice** because its cache was written only on arrival while three
components call it on the same mount tick (`useStrategyMeta` already had the in-flight guard,
which is why `/api/strategies/meta` appeared once in the same log).

**Two gates now protect this, because every one of these regressions is a one-line change that
breaks nothing and no screenshot can see:**

- `npm test` — **vitest**, added with the fixes. The dashboard had six Playwright specs and
  **no unit runner**, so the one unassertable thing was component behaviour, above all
  re-render counts. 24 tests, and **every group carries a control that reproduces the original
  defect** so none can go vacuously green.
- `node scripts/check-bundle-budget.mjs` — sums only the JS `dist/index.html` references
  **eagerly** and fails over budget or if either chart vendor rejoins the eager path. Verified by
  mutation (static charts → 937,170 B, exit 1).
  ⚠️ It carries a **staleness guard** (fails if `dist/` is older than `src/`) because while
  writing that mutation control the mutant did not compile, the build failed, and the checker
  read the **previous** `dist` and printed a confident green with identical byte counts. **A size
  gate that measures the last successful build is worse than no gate.**

**Deploying the frontend prunes stale assets.** `cp -r` over `dist/` only ADDS, which is how a
1,054,800-byte orphan chunk from 2026-10-21 was still being served. Copy in first (so no request
can reference a missing file), then delete anything in `dist/assets/` the new build does not
contain.

Checked and found **clean**, so don't re-audit from scratch: `index.html` already has both font
preconnects + `display=swap`; every `addEventListener` has a matching `removeEventListener`;
`logLines` is capped at 500 and `toasts` at 5, and `stopEvents` is bounded by its dedup key;
every query against the growing tables (`market_ticks`, `spread_snapshots`, `market_ohlc_1min`)
is day-scoped; and every trading-DB connection really is `mode=ro` (the one writable SQLite
handle is `services/auth_db.py`, the dashboard's **own** accounts database, which is correct).

### Conditional polling (ETag / 304) — 2026-11-16, same evening

The three backend items the performance pass had deferred were done after the close that day. Measured first,
with the market shut so nothing was moving:

| | before | after |
|---|---|---|
| `/api/strategies/{id}/snapshot` (2s poll) | 64,521 B raw / **11,481 B gzip** every poll → **20.7 MB/h** | `304` while unchanged |
| `/api/strategies/groups/ic_0dte/comparison` (2s poll) | 93,511 B raw / **11,720 B gzip** → **21.1 MB/h** | `304` while unchanged |
| snapshot re-renders | a freshly parsed object handed to React **30×/min** regardless of content | only when content changes |

**The number that made the case:** diffing two polls 2.5s apart found **exactly one** differing field in the
snapshot and five in the group payload — every one of them the same key, **`state_file_age_seconds`**, a clock
reading taken at response-build time. After the close *nothing* changes, so a dashboard left open overnight was
re-downloading ~20 MB/hour of byte-identical data. (The "7,516 B / ~13 MB/hour" figure this section used to
carry was a midday gzip reading; the payload grows all session because it carries the accumulating 1-min
OHLC — 41 kB of the snapshot's 64 kB by the close.)

- **The validator is a hash of the content** (`dashboard/backend/services/http_cache.py`), so its only failure
  mode is an unnecessary `200`, never a wrong `304`. That property is the whole safety case for putting a cache
  validator on a live trading view: no TTL to tune, no invalidation to forget.
- **`state_file_age_seconds` is pruned from the validator by KEY NAME at any depth** (the group payload carries
  one per member, so a fixed dotted path would silently miss a new member) and **re-surfaced in an
  `X-State-Age-Seconds` header that rides on the 304 too** — the optimisation withholds nothing. No component
  reads the field today; the header keeps that from becoming a constraint.
- ⚠️ **`W/` handling is load-bearing, not boilerplate.** nginx gzips `application/json` here, and on-the-fly
  gzip **downgrades a strong ETag to weak**, so the validator the browser echoes really does arrive as `W/"…"`.
  Without stripping it, every revalidation through the real proxy would miss — dead in production, green
  locally.
- **The client sends `If-None-Match` itself** (`src/lib/conditionalJson.ts`) instead of leaving it to the
  browser's HTTP cache, because that makes "unchanged" *observable* to the page — worth more than the bytes,
  since a 304 now skips the state update entirely. Both endpoints are **`NetworkOnly`** in the service worker: a
  caching handler in front of a validator the page owns is wrong twice over, and its offline fallback would hand
  a live trading view a cached body as if it were current.
- **`_run_coro`'s throwaway executor is gone.** The routes offload their sync builders with
  `asyncio.to_thread`, so the nested reader calls find no running loop and take the cheap `asyncio.run` path.
  That also stopped `build_comparison` — the backend's biggest builder — from blocking the single uvicorn
  worker's event loop for the duration of every 2s poll.
- **The WS broadcaster now skips its work with nobody connected, SELECTIVELY.** `_poll_logs` is deliberately
  NOT gated: it advances the log tailer's file offset and feeds `live_ohlc`, the last-resort chart series, so
  gating it would put a hole in that series and then dump the idle backlog at the next client. `_heartbeat` is
  not gated either (already free, and it keeps live connections from being reaped). The gated loops' trackers
  are left deliberately stale while idle — the first round after a client connects sees "changed" and
  broadcasts once, which is the state that client needs, and its first payload always comes from a fresh
  `get_snapshot()` regardless.

- ⚠️ **The routes now return a `Response`, so anything that wants the PAYLOAD must use the builder seam** —
  `strategies.build_snapshot_payload` / `build_group_comparison_payload` (public names, for one external
  caller). `scripts/make_synthetic_fixtures.py` is that caller; it serialises these into the Playwright fixture
  set and broke the instant the routes stopped returning dicts. A test pins route-200 == builder output so the
  CI fixtures cannot drift from what the dashboard is actually served.
- 🔴 **Two self-inflicted regressions, both found by gates rather than review, both worth knowing:**
  (1) a **gated poll loop HANGS** a caller that drives it directly with zero clients — it broke a pre-existing
  `_poll_state` test into a **17-minute hang, not a failure** (fix: a sentinel in `manager._connections`; the
  trap is documented in `_skip_while_idle`'s docstring); (2) making a builder **sync** meant `_run_coro` took
  its `asyncio.run` branch on MainThread, and `asyncio.run` **closes its loop and unsets it**, which wiped the
  fixture generator's loop so **128 of 148 fixtures were silently dropped into a `save()` catch-all while the
  generator still exited 0**. The gate only asserted "wrote something"; it now names the two fixtures that must
  exist.

Pinned by `tests/test_dashboard_conditional_get_2026_11_16.py` (31 tests, incl. the real app through the real
auth guard), `tests/test_broadcaster_idle_gating_2026_11_16.py` (7), and vitest
`conditionalJson` + `useStrategySnapshot` (14). The invariant to read first if any of this is revisited is
**`test_a_real_content_change_is_never_masked_by_a_304`**. Mutation-verified both ways: removing the pruning,
the `W/` strip or the 304 branch fails 3–7 tests, and **over-gating the broadcaster's log poll fails too**.

> 🔴 **The idle gating above made `/api/health` report a stale date — and chasing that
> exposed a FIVE-DAY-OLD iOS widget (fixed 2026-11-21).** Six call sites read state/metrics as
> `reader.get_cached() or reader.read_latest()`. `get_cached()` returns `_last_data` *without
> touching disk*, and `read_latest()` was the only thing that filled it — so the **first** request
> read the file and every one after it got that same snapshot, the `or` arm unreachable, for the
> life of the process. `read_if_changed()`, the only method that re-reads on an mtime change, is
> called in **exactly one file** (`ws/broadcaster.py`) on the broadcaster's own readers; nothing
> refreshed the readers behind `routers/widget.py` or `routers/hydra.py`.
>
> **`/api/widget` is the ONLY data source the Scriptable widget has**, so the phone showed
> whatever was true at its first poll after each dashboard restart — plausible numbers, no error,
> no staleness marker. Measured: dashboard up since 2026-11-16, so 5 days. `/api/hydra/state` and
> `/api/hydra/summary` had it too (since 2026-09-17) but the React app doesn't poll them, and
> `/api/hydra/entries` is only ever called with a `date_str`, which takes the DB path. **No
> trading data was affected** — the dashboard is read-only and the state files were always right.
>
> Fixed with one method, `current()` (refresh on mtime change, else cache), at every such site.
> ⚠️ **`read_if_changed` is CONSUMING**: it advances the mtime memo, so the caller observes the
> change and the next caller does not. `/api/health` and `LiveStateProvider` had been handed the
> **broadcaster's own** reader — calling `current()` there would swallow the change `_poll_state`
> waits on and silence the WS round that should have pushed it. Both now hold their own reader
> over the same path; `test_the_broadcaster_signal_is_not_stolen` pins it and its CONTROL proves
> sharing really does steal the signal.
>
> 🔑 **The operator lesson: `state_date` alone could not distinguish "tracking" from "frozen on a
> plausible date".** That is how it survived — including past **Gate 6** in
> `LIVE_READINESS_CHECKLIST.md`, which reads this endpoint and whose literal assertion still
> passed. `/api/health` now also returns **`state_file_age_seconds`**; read that, not the date.

ℹ️ **Measured and deliberately NOT changed** (report, don't tune):
- `PerformanceMetrics` fetches `/api/metrics/performance` **twice** on load because its effect
  deps (`market.is_open`, `metrics.last_updated`) transition `null → value` on the first WS push.
  210 B, and the re-run is deliberate — not worth weakening a real refresh trigger.
- The snapshot's unchanged branch can still cost **one** React render on the transition (a State Hook set to
  its current value "may render once more before bailing out"). Bounded, not per-poll — measured 1 across five
  consecutive 304s and **0** across the next five. Chasing zero would mean carrying refs that re-derive state
  the hook already has.

### Per-entry P&L on the entry cards (2026-12-03)

> 🔴 **An entry that MADE money rendered as a loss, and the card contradicted the day total
> directly above it.** Reported from the live dashboard: variant G showed **+$500-odd for the
> day** while **E#1 read −$207**. Both numbers came from the same screen; the day total was
> right and the card was wrong.
>
> `EntryCard.computeEntryPnl` decided an entry was early-closed with
> `!!e.early_closed || !!e.close_reason`. At the 16:00 close the bot stamps
> `close_reason = "EXPIRED"` on the **ordinary** expiry (`strategy.py:16163/16201`) — truthy, so
> **every settled entry** took the early-closed path. That path only books a side's realized
> amount when a closing **debit was confirmed** (the deliberate 2026-08-19 guard against
> inventing a profit from `actual_*_stop_debit == 0`), and **a side that expired worthless has
> no debit by definition** — so its credit was silently dropped to $0.
>
> Measured on G's 2026-12-03 E#1 (one side stopped, one expired):
>
> | | credit | close | contribution |
> |---|---|---|---|
> | call — stopped | $117.50 | $320.00 debit | −$202.50 |
> | put — **expired worthless** | $405.00 | none | **+$405.00, counted as $0** |
>
> −$202.50 − $4.60 commission = **−$207.10**, exactly what was on screen, against the bot's own
> `realized_pnl` of **+$202.50**. **A $409.60 error on one card that reversed the sign.**
>
> ✅ Fixed by narrowing the predicate to exclude `'EXPIRED'`, and — belt and braces — treating a
> side carrying **both** `*_side_stopped` and `*_side_expired` as early-closed whatever the
> reason string says, because **that flag pair IS the hazard the guard exists for** (a Brandon
> TP/breach sets both). Encoding the hazard rather than a list of reason strings means a new
> `close_reason` cannot reintroduce the 2026-08-19 double-count.
>
> ℹ️ **It was an instance, not a class** — checked, don't re-audit: `icEntryModel.resolveSide`,
> `pages/Comparison.tsx` and the backend's `REAL_STOPS = {"STOP","BREACH"}` all already compare
> against **specific** reason strings and were never affected. EntryCard was the lone broad
> truthiness test, which is itself why it stood out.
>
> The function moved to `components/entries/entryPnlModel.ts` so it can be unit-tested at all —
> a module exporting both a component and a plain function breaks react-refresh, the same reason
> `icEntryModel.ts` exists. Pinned by `src/__tests__/entryPnlExpired.test.ts` (13 tests on the
> **real** G state values), mutation-verified **twice**: the original predicate fails 7 of 13,
> and removing only the both-flags guard fails 1.

### Safety guarantees
- 100% read-only — never writes to state, metrics, DB, or logs
- SQLite opened `query_only=TRUE`
- Does NOT import IBClient or any trading code
- Separate systemd service — `systemctl stop dashboard` has zero effect on HYDRA
- Resource capped: 256MB RAM, 25% CPU

### Access & auth (2026-08-03 — real accounts, not a shared key)

Public URL: **`https://domytrade.com`** (real Let's Encrypt cert via certbot, auto-renewing; nginx config `dashboard/deploy/nginx-dashboard-public.conf`). The old bare-IP self-signed-cert setup and the single shared `DASHBOARD_API_KEY` are retired — every visitor now has their own account (username + bcrypt password + TOTP 2FA), issued a DB-backed, instantly-revocable session cookie. Auth code: `dashboard/backend/{auth.py,routers/auth.py,services/auth_db.py,services/auth_crypto.py}`.

**Accounts are managed via SSH + CLI only** (no self-signup, no web admin panel — matches every other operational task in this doc):
```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -m scripts.manage_dashboard_users {add,list,disable,enable,reset-password,reset-2fa} [username]'"
```

**The iOS widget uses a separate scoped token** (added 2026-10-22). Scriptable cannot do a password + TOTP login, so when the 2026-08-03 migration retired the shared `DASHBOARD_API_KEY` the widget went dead — it kept sending `?api_key=` and receiving `{"detail":"Not authenticated"}` for ten weeks, silently. Issue one per device:

```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -m scripts.manage_dashboard_users widget-token {issue <username> --label <device>,list,revoke <prefix>}'"
```

Shown once (only the hash is stored). It is sent as the **`X-Widget-Token` header, never a query parameter** — nginx's combined log format writes the full request line, so `?api_key=` would persist the credential to disk in plaintext on every poll. Scope is structural, not a conditional: the token lives in its own `widget_tokens` table and the dependency is attached to the widget router alone, so it opens `/api/widget` and nothing else (pinned across 7 endpoints by `tests/test_widget_token_2026_10_22.py`). Revoking the token **or** disabling the owning account kills it on the next request.

`dashboard.service` **fails closed at startup** (`DASHBOARD_REQUIRE_ACCOUNTS_CONFIGURED=true`) if zero accounts exist — it will not silently serve an open dashboard. Bootstrap the first account with `add` before the service can start.

**Critical nginx invariant:** `_client_ip()` (the login rate limiter, `dashboard/backend/routers/auth.py`) trusts `X-Forwarded-For` because uvicorn only ever sees nginx's loopback address. This is only safe because `nginx-dashboard-public.conf` **overwrites** the header with `proxy_set_header X-Forwarded-For $remote_addr;` — never change that back to nginx's default `$proxy_add_x_forwarded_for` (which appends to client-supplied values), or the rate limiter becomes trivially spoofable (found + fixed in the 2026-08-03 security review).

### Commands

```bash
# Start/stop/restart
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl {start,stop,restart} dashboard"

# Status + logs
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl status dashboard"
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u dashboard -n 50 --no-pager"

# Deploy frontend (build locally, scp, swap)
cd dashboard/frontend && npm run build
gcloud compute scp --recurse dist/ calypso-bot:/tmp/dashboard-dist --zone=us-east1-b
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo cp -r /tmp/dashboard-dist/* /opt/calypso/dashboard/frontend/dist/ && sudo chown -R calypso:calypso /opt/calypso/dashboard/frontend/dist/ && rm -rf /tmp/dashboard-dist"

# Deploy backend (pull, clear cache, restart)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && git pull && find dashboard -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null; echo Cache cleared'"
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl restart dashboard"
```

---

## Quick Reference Commands

### Service lifecycle

> **Broker mode (deployed):** `calypso-broker` owns the IBKR session and the OAuth creds — the `hydra*` units talk to it over loopback. Stopping the `hydra*` units does NOT touch the IBKR session (the broker keeps holding it). A **session/auth fault is fixed by restarting `calypso-broker`**, not the `hydra*` units (see the [calypso-broker section](#calypso-broker-shared-session-service)). There is no Saxo `token_keeper` on this branch.

```bash
# Stop HYDRA + variants (broker keeps the IBKR session — strategies stop trading; session stays up)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra hydra_variant_bl hydra_variant_b hydra_variant_c hydra_variant_d hydra_variant_e hydra_variant_f hydra_variant_g hydra_variant_gf hydra_variant_h"

# Stop just HYDRA
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra"

# Start the broker FIRST (it owns the session the strategies depend on), then HYDRA + variants
# (run pre-start verification first — see deploy/IBKR_CREDENTIALS_SETUP.md)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl start calypso-broker hydra hydra_variant_bl hydra_variant_b hydra_variant_c hydra_variant_d hydra_variant_e hydra_variant_f hydra_variant_g hydra_variant_gf hydra_variant_h"

# Restart HYDRA (config / strategy change pickup — does NOT re-auth the IBKR session)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl restart hydra"

# Restart the broker (session/auth fault, OAuth re-auth — the strategies degrade gracefully through it)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl restart calypso-broker"
```

### Status / logs

```bash
# All active HYDRA-related services (calypso-broker = the shared IBKR session owner)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl status calypso-broker hydra hydra_variant_bl hydra_variant_b hydra_variant_c hydra_variant_d hydra_variant_e hydra_variant_f hydra_variant_g hydra_variant_gf hydra_variant_h dashboard"

# Broker session health + re-auth loop logs (where session/auth problems show up in broker mode)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u calypso-broker -n 50 --no-pager"

# HYDRA logs (50 lines)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra -n 50 --no-pager"

# Follow live
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra -f"

# Today
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra --since today --no-pager"

# Variant B/C
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra_variant_b -n 50 --no-pager"

# Agents
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u homer -n 50 --no-pager"
```

### Emergency stop (everything)

```bash
# Stop all trading immediately. The hydra* units are the ones that place orders;
# stopping them halts trading. calypso-broker is a passive session holder (it does
# not trade on its own) — add it to also drop the shared IBKR session.
#
# This listed only hydra + variant_b + variant_c until 2026-09-19, i.e. it left D, E,
# F and G running while claiming to stop everything. They are dry-run-locked so nothing
# was at risk, but a command labelled "emergency stop" must not need that caveat to be
# true. Add hydra_variant_bm once real money runs.
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra hydra_variant_bl hydra_variant_b hydra_variant_c hydra_variant_d hydra_variant_e hydra_variant_f hydra_variant_g hydra_variant_gf hydra_variant_h calypso-broker"
```

Stopping `calypso-broker` drops the one shared IBKR session; the `hydra*` units will fail their `ensure_connected()` health probe and `break` (then systemd retries them, but they stay down without a healthy broker). Bring the broker back FIRST when restarting.

There is **no** Saxo `token_keeper` to worry about on this branch — IBKR OAuth 1.0a is unattended and the broker's re-auth loop survives strategy restarts without external help.

---

## Deployment Workflow

### Pre-Commit Checklist

1. Run the affected test files: `python -m pytest tests/ -q`
2. Update `bots/hydra/__init__.py` version history if behavior changed
3. Update docstrings for any modified functions
4. Update relevant `.md` files (this file, `HYDRA_STRATEGY_SPECIFICATION.md`, `docs/migration/*` if migration-related)
5. **For shared/ib_client.py changes:** re-read [`docs/migration/P7_AUDIT_FINDINGS.md`](docs/migration/P7_AUDIT_FINDINGS.md) to confirm your change doesn't reopen any of the 49 closed findings.

### Push local → VM

```bash
# 1. Commit + push locally
git add -A && git commit -m "your message" && git push

# 2. Pull on VM and clear Python cache (must run as calypso user)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && git pull && find bots shared -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null; echo Cache cleared'"

# 3. Restart HYDRA (config / strategy change)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl restart hydra"

# 3b. ⚠️ MANDATORY when the change touches shared/ code that calypso-broker imports
#     (shared/ib_client.py, shared/broker_service.py, shared/ib_retry.py, shared/ib_oauth.py):
#     calypso-broker owns the ONE IBClient and holds LOADED BYTECODE until restarted — a
#     `git pull` does NOT update a running process. The strategies proxy data calls to it via
#     BrokerClient and forward new kwargs BLINDLY over /rpc, so an un-restarted broker on old
#     code raises e.g. `TypeError: unexpected keyword argument 'exchange'` → BrokerError → the
#     bot goes blind (no quotes/chains, all entries skipped). This is the 2026-06-08 modularity
#     deploy bug. Restart the broker FIRST, then the strategies:
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl restart calypso-broker && sleep 15 && curl -s http://127.0.0.1:8788/health"
#     Prove the new signature is live (resolves WITH the new kwarg):
gcloud compute ssh calypso-bot --zone=us-east1-b --command="curl -s -X POST http://127.0.0.1:8788/rpc -H 'Content-Type: application/json' -d '{\"method\":\"qualify_contract\",\"args\":[\"SPX\"],\"kwargs\":{\"sec_type\":\"IND\",\"exchange\":\"CBOE\"}}'"

# 3c. ⚠️ Newly-LIVE config knobs (modularity item 2, 2026-06-08): underlying_symbol /
#     volatility_symbol / trading_class / exchange / strike_increment / target_dte are now
#     read live (no longer cosmetic). The per-strategy config.json is gitignored/skip-worktree
#     on the VM, so a `git pull` does NOT correct a stale value in place. After any deploy that
#     makes a knob live, VERIFY the VM config: a stale Saxo value (e.g. underlying_symbol
#     "US500.I") passes the truthiness-only startup assertion but then fails qualify_contract →
#     SPX/VIX never resolve → blind. Confirm `underlying_symbol: "SPX"` per config.

# 4. Verify
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl status hydra"
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra -n 50 --no-pager"
```

### Cold deploy (first VM setup)

1. Encrypt 6 IBKR credentials with `systemd-creds encrypt --name=... > .cred` (see `deploy/IBKR_CREDENTIALS_SETUP.md` step-by-step)
2. `sudo cp deploy/hydra.service /etc/systemd/system/`
3. `sudo systemctl daemon-reload`
4. **Pre-start verification (mandatory):**
   - `sudo systemd-analyze verify /etc/systemd/system/hydra.service`
   - For each .cred: `sudo systemd-creds decrypt <file> - | wc -c` and confirm byte count matches expected (consumer_key 9, access_token/secret ~32, signature/encryption PEM ~1700, dhparam ~400-500)
   - `sudo systemd-creds decrypt /etc/calypso/ibkr/consumer_key.cred -` and confirm it matches 1Password
5. Only if all 3 pass: `sudo systemctl enable --now hydra`
6. `sudo journalctl -u hydra -f` to watch the connect handshake

---

## Troubleshooting

### Snapshot returns metadata-only forever

**Symptom:** Quotes are `{conid, conidEx, _updated}` rows with no price fields, even during regular market hours.

**Cause 1:** `_iserver_primed` flag bug. Verify `_ensure_iserver_primed()` is called before `live_marketdata_snapshot`. (P7-audit C2 fixed this in commit c5f43b3; should not recur.)

> ⚠️ **If you grepped for a delayed SPX feed and found thousands of hits, read the SYMBOL
> (fixed 2026-11-20).** Until then `MarketData.update_spx` hardcoded "SPX" in its freshness
> warnings, but **E and H trade SPY** (`underlying_symbol: "SPY"`, `sec_type: "STK"`) and call the
> same method — so they logged **"DATA: SPX quote is DELAYED" about a SPY quote 9,114 times over
> 2026-11-16..19** (E 5,585, H 3,529) while A/B/C/bl logged **zero**. The lag was real and is
> Cause 2 below; only the label was wrong. The line also had **no dedup** (its `Z/Y/N` sibling
> does), so it fired every ~10s tick — **25% of E's entire log**. Both now derive the symbol and
> rate-limit to one line per 5 min, disclosing the suppression. Control flow is unchanged: a `D`
> flag still accepts the price and advances the freshness clock.

**Cause 2:** a **missing or lapsed market-data subscription** — ours, self-serve, and it does not error. Run `scripts/probe_ibkr_market_data.py`, which dumps SPY and SPX/VIX side by side. **Account reality as of 2026-11-23: SPX, VIX *and SPY* are all real-time** (6509 first char `R`). SPX/VIX come from the CME S&P Indices bundle, SPX+SPY *options* from OPRA, and **SPY underlying from "NYSE American, BATS, ARCA, IEX, and Regional Exchanges (Network B)"**. Any of them reading `DP` is a **lapsed subscription to chase**, not a steady state.

> ⚠️ **Corrected 2026-11-24: this said a SPY `DP` was the "expected steady state, not a fault" — and it was wrong from the day it was written.** It was dated 2026-07-06, the evening *before* the operator subscribed to Network B; verification landed 07-07 and this line never followed. So for ~5 months the operator reference told readers to **ignore** the exact symptom of a lapsed equity feed — and when Network B really did lapse on 2026-11-02 it went unchased for **20 days**, helped by a log line that mislabelled the SPY quote as "SPX" (fixed 2026-11-20). Network B has now lapsed **twice** (2026-07-06, 2026-11-02; restored 2026-11-23, verified by E/H delayed-line counts going 158/162 → **0/0**), so treat it as a recurring billing/classification failure. **Three feeds, three separate subscriptions — one account event can drop several and they come back separately, so check each.**

**Cause 3:** No real-time entitlement for the conid (or stale conid). The `_snapshot_with_preflight` warmup-exhaustion WARNING logs distinguish: "metadata-only" = entitlement/conid issue, "empty list" = service outage (P7-audit M17).

### B (or C) places NO entries all day — "chain under-hydrated" on every slot

**Symptom:** every slot skipped with `delta-target put short NNNN is 1.3δ < 4.0δ
floor (target 8.0δ) — chain under-hydrated, picked near-worthless far-OTM
strikes`. One side (usually the call) looks sane at ~45–50pt OTM while the other
is absurdly far at ~120pt.

**The message is misleading — do NOT start with hydration.** Hydration misses
its 15s deadline in only 8 of 167 refreshes (4.8%) and has never produced a thin
chain (median 147 strikes contributed, minimum 111).

**Check this first:**

```sql
SELECT substr(timestamp,1,10) d, MAX(chain_total) FROM gex_profile_snapshots
GROUP BY d ORDER BY d DESC LIMIT 10;
```

`chain_total == 1000` means the Polygon chain was **TRUNCATED** — `limit=250`
× the old `max_pages=4`. A dropped tail leaves a hole in the delta ladder, and
the strike search picks the closest-to-8δ from whatever survived, which is why
the failure is **one-sided**. On 2026-09-18 and 2026-09-30 this was the only
cause, and B placed zero trades on both days while trading on all thirteen
untruncated days.

**Fixed 2026-10-01 (`1ab9222`):** cap raised to 20 pages (5000 contracts) and
hitting it now logs `Brandon GEX chain TRUNCATED`, with
`gex_provider.chain_was_truncated()` queryable. If that warning appears, raise
`max_pages` again — do not loosen the 4.0δ floor, which is the guard that
stopped bad trades being placed.

> 🔴 **That fix did NOT take effect in production until 2026-12-01, and this
> line is why it took two months to notice.** `1ab9222` raised the **provider's
> default** 4 → 20, but the only production caller —
> `BrandonHydraStrategy._brandon_get_gex_profile`, `brandon/strategy.py` —
> went on passing **`max_pages=4` explicitly**, so the effective cap never
> moved and the chain kept truncating at exactly 1000 contracts: `bl` hit it
> on **2026-10-16, 11-18 and 11-30**. Found while reading bl's 11-30 log for
> an unrelated question; the warning said *"hit the 4-page cap"* while both
> the code default and this doc said 20.
>
> 🔑 **The regression test was blind in the precise way this repo has recorded
> before.** `tests/test_chain_truncation_2026_10_01.py` asserted
> `"max_pages: int = 4," not in inspect.getsource(gp)` — the **provider**
> module — under a test *named* `test_the_caller_default_is_no_longer_four`.
> Both its assertions were true the whole time. Verified by reintroducing the
> defect: that file still reports **7 passed**. A source-text assertion cannot
> see a call site in another module.
>
> The override is now **removed** rather than set to 20 — one cap, one place,
> so the two cannot drift again. Pinned by
> `tests/test_chain_truncation_caller_2026_12_01.py` (12 tests), which asserts
> on **values** (`inspect.signature`, not source text), on the **live call
> site** via `ast` (so the comment that now warns against re-adding
> `max_pages=4` cannot be misread as a live override), and on the **real
> runtime call** by driving `_brandon_get_gex_profile` with a spy. Mutation-
> verified: reintroducing `max_pages=4` fails **3** of those tests, the
> runtime one naming the consequence ("will truncate at 1000 contracts").

> ⚠️ **Do not confuse that with `Brandon GEX hydration cap binding`, and do not
> read its old wording literally (fixed 2026-11-23).** Until then the line said
> e.g. *"286 candidates found, only 144 hydrated (cap=250)"* — which is
> **impossible on its face**, because 144 is BELOW the cap, so the cap cannot be
> what limited it. The second number was `len(profile.strikes)`, a **STRIKE**
> count, printed into a slot labelled "hydrated" beside two **CONTRACT** counts.
> At ~2 contracts per strike, 144 strikes ≈ 288 contracts, i.e. essentially
> everything hydrated. **It made a 12.6% exclusion look like a ~50% hydration
> collapse.** (Same units defect as the one fixed 2026-09-11 for `not_hydrated`,
> repeated in the adjacent block.) The line now names its units.
>
> ✅ **DECIDED 2026-11-24 — the cap STAYS at 250, and it is measured, not deferred.**
> The truncation sorts **by open interest, descending** (`gex_provider.py`:
> `candidates.sort(key=open_interest, reverse=True)` then `[:cap]`) — and **GEX is
> directly proportional to OI**, so the cap drops precisely the contracts that
> contribute least. Measured against the live SPX 0DTE chain (spot 7167.55, 247
> in-window qualifying contracts, 197,689 total OI):
>
> | tail dropped | share of total OI | median distance from spot | within 25pt |
> |---|---|---|---|
> | **36** (a day like 11-23) | **1.57%** | **142.6pt** | 2 of 36 |
> | 76 (a day like 11-18) | 5.92% | 192.6pt | 6 of 76 |
>
> The **top 36 by OI carry 46.5%**. Raising the cap would buy ~1.6% more of the
> quantity GEX is proportional to, concentrated 142pt out where gamma is
> microscopic. **Not worth a code change.**
>
> ⚠️ **Corrected 2026-11-24 — the note this replaces was wrong in four ways, and
> every one of them pointed toward raising the cap:**
> 1. *"~36 real **near-the-money** contracts"* — they are **far OTM**: 142.6pt
>    median, and only **2 of 36** within 25pt (OI 126 and 92, against 197,689).
> 2. *"excluded from **every** GEX profile"* — the cap **binds intermittently**.
>    From `bl`'s own `gex_profile_snapshots`: 11-23 cand 285–288 (binding), 11-18
>    314–326 (binding), but 11-17 207–216, 11-16 221–230 and 11-12 212–221 **did
>    not bind at all**, nor did 11-24 (247). It was generalised from one day.
> 3. *"a threshold under the 2026-09-27 config freeze"* — **it is a CODE DEFAULT.**
>    `max_contracts_to_hydrate`, `oi_threshold`, `spot_window_pct` and `max_pages`
>    are **all absent from config_variant_{bl,b,c}.json**, so the freeze never
>    applied and changing it would be a code change, not a config tweak.
> 4. *"raising it increases Polygon load **and rate-gate pressure**"* — Polygon is
>    a **different provider**; GEX hydration never touches IBKR's 5/s rate gate.
>
> 🔑 **Same units trap as the bug in the paragraph above, one level up.** That one
> printed STRIKES into a slot labelled CONTRACTS; this one reasoned about a
> **contract COUNT** (36 of 287 = 12.6%, which sounds material) when the decision
> turns on **OI SHARE** (1.57%, which is not). Check the denominator the mechanism
> actually uses before calling an exclusion material.
>
> ℹ️ The alert text still suggests raising the cap. That wording is now known to
> over-state the case — it reports counts, which is the wrong denominator — so
> **treat a `cap binding` line as informational, not as a recommendation.**

### Stop loss closed at wrong amount

**Cause:** Probably NOT the C1 bug anymore (action paths gate on `*_uic`, not `*_position_id`). Check: was the entry merged with another at the same strike? IBKR (like Saxo) merges positions at the same (conid, side); the older order_id gets deleted, the newer one keeps its ID with increased Amount. Look for `_get_position_amount` / `_is_position_shared` log lines around the stop time.

### Order rejected with "Order is filled or canceled"

**Cause:** Race — the order completed (filled or cancelled) between when the bot decided to cancel and the DELETE arrived. IBKR returns 4xx/503 with this body. `RetryPolicy.is_retryable` short-circuits these so we don't waste backoff (and don't trip the orders breaker). The `cancel_order()` method specifically returns `True` on this pattern since "no longer working" is the caller's intent.

### "Order X is not found" during stop confirmation

**Cause:** Same family as above — order was purged after reaching a terminal state. `place_and_wait_for_fill`'s poll loop catches this (`"is not found"`/`"no longer found"`) and surfaces as `status="cancelled"`.

### Bot can't connect — `IBAuthError: LST handshake failed`

**Cause:** Wrong consumer key (Saxo creds in a `.cred` file?), or the consumer key is pre-activation. Verify: `sudo systemd-creds decrypt /etc/calypso/ibkr/consumer_key.cred -` matches 1Password's paper consumer key (9 uppercase A–Z chars). If newly issued, IBKR can take up to several hours to activate.

### `ProtectSystem=strict` failing to start service

**Cause:** Almost certainly NOT this — `LoadCredentialEncrypted=` runs BEFORE sandboxing, so credentials are accessible. More likely: the bot is trying to write somewhere outside `/opt/calypso`. Check `journalctl -u hydra` for the actual write path.

### Empty `$CREDENTIALS_DIRECTORY` causes `RuntimeError`

**Cause:** systemd's credential load failed. Run `sudo systemd-analyze verify /etc/systemd/system/hydra.service` and check journalctl for the credential-load error. **Do not** unset `$CREDENTIALS_DIRECTORY` to "fix" this — that would fall through to dev creds.

### Bots running old code after deploy

**Cause:** Python bytecode cache. Always clear after pull:

```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && git pull && find bots shared -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null; echo Cache cleared'"
```

### Bot frozen, stop loss not firing

**Cause:** Some blocking call without a timeout. The Fix #64+#68 audit pass added timeout-protected wrappers for Google Sheets (10s), Secret Manager (10s), config token-coordinator file locks (10s polling on `LOCK_NB`), and `ib_oauth` request flows (30s). If the bot freezes again, identify the blocker via `py-spy dump --pid $(pgrep -f hydra.main)` and add a timeout. The IBKR side is already covered by `_ib_call`'s retry+breaker.

---

## Running Diagnostic Scripts on VM

Scripts that hit IBKR need a real (paper-authenticated) `IBClient` — they run on the VM, not locally (local dev path is fine for offline analysis).

### Requirements
1. Run as `calypso` user (file permissions + Secret Manager + credentials access)
2. From `/opt/calypso` (import path)
3. Use the virtualenv Python (`.venv/bin/python` has ibind + ibind-rsa-tools installed)
4. For IBKR-talking scripts: env vars OR systemd credentials must be visible. systemd's `LoadCredentialEncrypted=` files are only accessible inside `hydra.service` — scripts won't see them. For local-script use, either:
   - Export `IBIND_OAUTH1A_*` env vars in the shell first, OR
   - Run via `sudo systemd-run --unit=oneshot-probe --service-type=oneshot ...` borrowing the same `LoadCredentialEncrypted=` lines

### Pattern: heredoc multi-line script

```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python << \"SCRIPT\"
import sys
sys.path.insert(0, \"/opt/calypso\")
from shared.ib_client import IBClient, IBConfig
from shared.ib_oauth import load_credentials

client = IBClient(IBConfig(credentials=load_credentials(\"paper\")))
client.connect()
try:
    positions = client.get_positions()
    print(f\"Found {len(positions)} positions\")
    for p in positions:
        print(p)
finally:
    client.disconnect()
SCRIPT
'"
```

### The Step 2 probe

`scripts/probe_ibkr_market_data.py` is the canonical IBKR-data-flow diagnostic:

```bash
# Locally (env vars exported from 1Password)
source .venv/bin/activate
python scripts/probe_ibkr_market_data.py 2>&1 | tee scripts/probe_mktdata_$(date +%H%M%S).log
```

It dumps SPY and SPX/VIX side by side. Output interpretation (**account reality as of 2026-11-23: all three are real-time** — SPX/VIX via the CME index bundle, SPY via Network B):
- **SPX/VIX `R`, SPY `R`/`Rp`** → the healthy state. All three feeds entitled.
- **SPX/VIX `R`, SPY `DP`** → **Network B has lapsed** — chase it (self-serve, Client Portal → Market Data Subscriptions). This is NOT a steady state; the doc claimed it was until 2026-11-24, which is why the 2026-11-02 lapse went 20 days unnoticed. ⚠️ Cheaper check with no tooling: E and H log it themselves — `grep -c "quote is DELAYED"` over their RTH log, where **0 = live and ~77 = lapsed**.
- ⚠️ **A weekend probe proves nothing.** With no live ticks IBKR returns `6509='Z'` (frozen) for *everything*, so SPY not showing `DP` on a Saturday is not evidence. Read it during RTH.
- **SPX/VIX NO DATA / `DP`** → the real regression — index entitlement or data-sharing lapsed; chase this.
- **Everything NO DATA** → broader broker-data-sharing / session issue
- Always check field 6509 first char: `R`=real-time, `D`=delayed, `Z`=frozen.

---

## Backups (Polish Item 4)

Three files are backed up daily to Google Cloud Storage. A fourth (state file) gets sub-daily snapshots via `ExecStartPre` (Polish Item 5).

### Daily GCS backups via `db_backup.service` + `db_backup.timer`

Runs daily at **23:45 ET** — deliberately **post-settlement**, in ET, not UTC.

> 🔴 **Corrected 2026-12-03: this said 23:00 UTC "after market close + after HOMER's journal
> write", and every clause was wrong.** 23:00 UTC is **18:00 EST**, HOMER moved to 23:30 ET on
> 2026-09-10, and — the part that mattered — **0DTE SPX settles hours after the close, so at
> 18:00 ET the day being backed up did not exist yet.**
>
> **Measured by pulling the objects back out of GCS**, which is the only way this shows up:
> `variant_bl_backtesting_20261201.db` (written 18:01 ET on 12-01) held `MAX(date)=2026-11-30`
> — the **2026-12-01 summary row was ABSENT** and all 4 of that day's entries had
> `realized_pnl` NULL, against a live row of **+$615.10**. Variant b the same, +$1,610.70
> missing. **A backup named for a trading day did not contain that trading day.** Nothing on
> disk was ever wrong; it was a hole that only appears at restore time, which is the worst
> place to find one.
>
> ⚠️ **The journal is NOT in this backup and never was** — it is a git-tracked file HOMER
> commits and pushes, so **git is the journal's backup**. Any reasoning about HOMER's timing
> relative to this unit (including a day-stale-journal concern raised and retracted the same
> day) is beside the point.
>
> ⚠️ **Three files move together — timer, object name, and ARGUS Check 8.** The name is the
> **ET trading day**, because any post-settlement ET time is already the **next UTC date**:
> leaving `date -u` in `scripts/db_backup.sh` while moving the timer would stamp *tomorrow's*
> name on tonight's backup, and ARGUS Check 8 derives which dated object to demand from the
> timer's own hour. Pinned by `tests/test_db_backup_timing_2026_12_03.py` (19 tests;
> mutation-verified against the old timer, the old `date -u`, a hardcoded ARGUS due-time, and
> ARGUS left on UTC — each fails 1–5 tests).

> **Corrected 2026-09-19.** This section described three files copied by `gsutil cp` from an
> `ExecStartPost` in the unit. All three details were wrong: the logic lives in
> **`scripts/db_backup.sh`** (moved because `$(date +%Y%m%d)` expanded EMPTY in the systemd exec
> context, so backups landed on dateless objects with no history), the unit has a single
> `ExecStart` and no `ExecStartPost`, and the coverage became **seat-agnostic** in `ab63407` —
> which is the fix the first RB-7 rehearsal forced, after it found the live seat had no DB backup
> at all while a dry-run shadow did.

| Source on VM | GCS destination (under `gs://calypso-backups/`) | class |
|---|---|---|
| `data/backtesting.db` (variant A) | `backtesting_YYYYMMDD.db` | **gating** |
| `data/hydra_metrics.json` / `hydra_state.json` | `hydra_metrics_…` / `hydra_state_…` | best-effort |
| `data/variant_*/backtesting.db` — **every variant** | `variant_<id>_backtesting_YYYYMMDD.db` | **gating** |
| `data/variant_*/dc_calendar.db` (D/E) | `variant_<id>_dc_calendar_YYYYMMDD.db` | best-effort |
| `data/variant_*/hydra_metrics.json` / `hydra_state.json` | `variant_<id>_…_YYYYMMDD.json` | best-effort |

**Databases are copied with SQLite's own `.backup()`**, not `cp` — a file copy of a WAL-mode
database silently drops committed rows (there is a direct-`cp` fallback, and it logs loudly when
it takes it). **Any failed *gating* copy exits the unit non-zero**, so a missing database backup
is a failed service rather than a quiet gap; the JSON artefacts are best-effort because they can
be re-synthesised from the DB. Archived variant dirs (`variant_x.something`) are skipped.

### Verify the timer is enabled

```bash
# Check the timer's next + last run
gcloud compute ssh calypso-bot --zone=us-east1-b --command="systemctl list-timers db_backup.timer --no-pager"
# Expected: NEXT = today 23:45 ET (or tomorrow if already fired today); LAST = yesterday's 23:45 ET

# Confirm the service is enabled
gcloud compute ssh calypso-bot --zone=us-east1-b --command="systemctl is-enabled db_backup.timer"
# Expected: enabled

# Test gsutil works as the calypso user (read-only check)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso gsutil ls gs://calypso-backups/ | tail -5"
# Expected: 3-15 files visible (recent backtesting/metrics/state)
```

### Sub-daily state-file snapshots

`hydra.service`'s `ExecStartPre=` invokes `scripts/pre_start_snapshot.sh` before EVERY (re)start. Snapshots land in:

- HYDRA main: `/opt/calypso/data/state_snapshots/hydra_state.pre_restart_<UTC>.json`
- Variant B: `/opt/calypso/data/variant_b/state_snapshots/...`
- Variant C: `/opt/calypso/data/variant_c/state_snapshots/...`

Retention: 50 most recent snapshots per dir (~500 KB ceiling). Older are deleted by the retention sweep. The script ALWAYS exits 0 — a snapshot failure never blocks bot start.

### Restore procedure

See [`docs/migration/RUNBOOKS.md`](docs/migration/RUNBOOKS.md) **RB-5** (state-file corruption → restore from local snapshot) and **RB-7** (GCS-backed restore). RB-7's rehearsal cadence is once every 30 days; record the run in the trading journal per `LIVE_READINESS_CHECKLIST.md` Gate 7.

### Operator one-liner — confirm yesterday's backup landed

```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso gsutil ls gs://calypso-backups/hydra_state_$(TZ=America/New_York date -d yesterday +%Y%m%d).json 2>&1"
# The object name is the ET TRADING DAY (since 2026-12-03), not the UTC date.
# Expected: gs://calypso-backups/hydra_state_YYYYMMDD.json (single line, the path)
# If missing: gsutil prints 'BucketNotFoundException' or 'AccessDeniedException' or 'matched no objects'.
```

---

## VM System Commands

```bash
# SSH interactive
gcloud compute ssh calypso-bot --zone=us-east1-b

# Disk
gcloud compute ssh calypso-bot --zone=us-east1-b --command="df -h"

# Memory
gcloud compute ssh calypso-bot --zone=us-east1-b --command="free -h"

# Python processes
gcloud compute ssh calypso-bot --zone=us-east1-b --command="ps aux | grep python"

# Log directories
gcloud compute ssh calypso-bot --zone=us-east1-b --command="ls -la /opt/calypso/logs/"

# Data directory
gcloud compute ssh calypso-bot --zone=us-east1-b --command="ls -la /opt/calypso/data/"
```

---

## Config Files

**IMPORTANT:** `bots/hydra/config/config.json` (variant A's config) is `.gitignore`'d and edited directly on the VM. The variant configs (`config_variant_{b,c,d,e,f,g,bm}.json`) ARE tracked in git as samples/templates — they are edited directly on the VM too, and the VM's copy is deploy-authoritative. **Correction (2026-08-19, empirically verified):** these files carry the `skip-worktree` bit on the VM, but that bit only suppresses `git status`/`diff`/`add` from flagging local edits as dirty — it does **NOT** stop a `git pull`'s fast-forward from overwriting the on-disk file when the tracked branch advances a commit that touches that path (confirmed directly: a fast-forward pull silently applied a new tracked value to `config_variant_b.json`/`config_variant_c.json` despite `git ls-files -v` showing `S` on both, immediately before and after). Do not assume skip-worktree makes these files immune to `git pull` — verify VM-local values after every deploy that touches a `config_variant_*.json` sample in the same commit, don't rely on the flag alone. When a variant's live config changes materially (contracts, caps, schedule, live/dry status), refresh the tracked sample to match so the repo doesn't lie to the next reader **and** so a future pull can't silently revert an undocumented VM-only tweak. Real credentials come from Secret Manager (Telegram, Google Sheets) or systemd-creds (IBKR OAuth) — never from config files.

```bash
# View HYDRA config
gcloud compute ssh calypso-bot --zone=us-east1-b --command="cat /opt/calypso/bots/hydra/config/config.json"

# View variant configs
gcloud compute ssh calypso-bot --zone=us-east1-b --command="cat /opt/calypso/bots/hydra/config/config_variant_b.json"
gcloud compute ssh calypso-bot --zone=us-east1-b --command="cat /opt/calypso/bots/hydra/config/config_variant_c.json"

# Edit (then restart for changes to take effect)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso nano /opt/calypso/bots/hydra/config/config.json"
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl restart hydra"

# View service files
gcloud compute ssh calypso-bot --zone=us-east1-b --command="cat /etc/systemd/system/hydra.service"
gcloud compute ssh calypso-bot --zone=us-east1-b --command="cat /etc/systemd/system/hydra_variant_b.service"
```

### Mode (dry-run vs paper-live)

`config.json` is the source of truth. Set `"dry_run": true` (root level) for simulation, `false` for actual paper-money orders. CLI `--dry-run` flag overrides. Default is `false`.

> Reminder: even with `dry_run: false`, this branch trades the IBKR **paper account** only. There is no live-money path.

**Going live (flipping a variant dry-run → real paper orders):** this is a deliberate **manual operator action**, guarded on broker `/health` + a fresh same-ET-day paper-smoke PASS. There is intentionally **no auto-flip timer**.

- **Promoting G / rolling back to `bl` (CURRENT procedure, used 2026-12-14):** `scripts/flip_g_live.sh` (eight guards, `--check` rehearses them read-only and returns before the first mutation; demotes `bl` BEFORE promoting G because the two share a short strike on 42% of sessions) / `scripts/flip_g_rollback.sh` (hands the seat back to `bl` and REMOVES G's ack; refuses while any position is open).
- **Swapping which of B/C holds the live paper seat (SUPERSEDED — the seat is G's since 2026-12-14):** `scripts/flip_bc_swap.sh` (C→dry first, then B→live+alerts; guards: broker health, fresh ET smoke, overlay-fix-deployed, account-flat) / `scripts/flip_bc_rollback.sh` (hands the live seat back to C; hard-aborts unless flat). Runbook: [`docs/migration/RUNBOOKS.md`](docs/migration/RUNBOOKS.md) **RB-9**.
- **A+C go-live (historical, 2026-06-02):** `scripts/flip_ac_live.sh` (flips A+C from dry_run:true → false) after the close, having run `systemctl start broker-paper-smoke` the same ET day. Runbook: **RB-8**. This script now has a Guard 0 that refuses to run while B holds the live seat (would otherwise collide with B — two variants placing real paper orders at once); it exists for reference and possible future A+C-style flips, not as the current live-seat procedure. (`flip_a_live.sh` flips only A and is wired as the smoke's `ExecStartPost`.)

```bash
# Flip dry_run via heredoc
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python << \"SCRIPT\"
import json
with open(\"bots/hydra/config/config.json\") as f: c = json.load(f)
c[\"dry_run\"] = True
with open(\"bots/hydra/config/config.json\", \"w\") as f: json.dump(c, f, indent=2)
print(\"dry_run =\", c[\"dry_run\"])
SCRIPT
'"
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl restart hydra"
```

---

## Google Secret Manager

```bash
# List secrets
gcloud secrets list --project=calypso-trading-bot

# View a secret
gcloud secrets versions access latest --secret=SECRET_NAME --project=calypso-trading-bot
```

**Active secrets on this branch:**
- `calypso-telegram-credentials` — bot token + chat id
- `calypso-alert-config` — alert email (optional)
- `calypso-google-sheets-credentials` — service-account JSON
- `calypso-anthropic-api-key` — agent suite (Claude API)
- `calypso-polygon-api-key` — Brandon variants B/C (Options Starter tier)

IBKR OAuth is **not** in Secret Manager on this branch — it's in systemd-creds for paper, accessed only from within `hydra.service`'s sandbox.

---

## Key IBKR Symbols + Conids

Conids are not stable across IBKR's environments and can change without notice. Always resolve via `qualify_contract()` — never hard-code. For reference (paper, late 2025 / early 2026):

| Symbol | sec_type | Approximate conid | Description |
|--------|----------|-------------------|-------------|
| SPX | IND | 416904 | S&P 500 index (cash-settled) |
| SPXW | OPT trading_class | — | SPX Weekly options (0DTE PM-settled) |
| VIX | IND | 13455763 | CBOE VIX index (verified via Step 2 probe 2026-05-24) |
| SPY | STK | 756733 | SPDR S&P 500 ETF (used as control instrument in probes) |

The `IBClient._conid_cache` keys on `(symbol, expiry_iso, strike, right, trading_class, sec_type)` and is cleared on `disconnect()`.

---

## Migration history

Saxo → IBKR migration spans 7 functional phases (F1–F7) + 7 cleanup passes (P1–P7). Code-complete on this branch as of 2026-05-22. Phases:

| Phase | Scope |
|---|---|
| F1 | Auth + LST handshake (`IBClient.connect`) |
| F2 | Contract qualification (`qualify_contract` + conid cache) |
| F3 | Option chain (`get_option_chain` via probed secdef behavior) |
| F4 | Position read + reconciliation (conid-quantity model — IBKR has no per-leg position id) |
| F5 | Closed-position price (`/iserver/account/trades` → `get_closed_position_price`). See the Fill-prices correction above: the deferred-lookup companion named here never existed, and the endpoint returns nothing on paper. |
| F6 | Order write path (`place_order`, `place_and_wait_for_fill`, `cancel_order`, `modify_order`, cOID dedup) |
| F7 | Strategy-layer broker abstraction (read helpers + balance + ORDER-004 BP gate) |
| P1–P7 | Imports, dead-Saxo-helper purge, method ranges audit, broker-abstraction flattening, streaming subsystem, retry + per-family circuit breakers, go-live (re-auth gate, systemd creds, multi-agent code audit) |

P7 multi-agent code audit found and closed 49 issues (4 Critical, 13 High, 17 Medium, 15 Low) across 3 audit rounds. The senior-overseer Round 3 verdict was PASS — branch is cleared for VM deploy + paper smoke test. See [`docs/migration/P7_AUDIT_FINDINGS.md`](docs/migration/P7_AUDIT_FINDINGS.md) for the full register.

Detailed plan: [`docs/migration/HYDRA_STANDALONE_REWRITE_PLAN.md`](docs/migration/HYDRA_STANDALONE_REWRITE_PLAN.md). Per-phase design docs under `docs/migration/F*_*.md` and `docs/migration/P*_*.md`.

---

## Key Lessons Learned

### From the IBKR migration (this branch)

1. **IBKR has no per-leg position id.** Every action path that used to gate on `*_position_id` must gate on `*_uic` (= conid). 6 of 13 P7-audit High findings (C1, H1, H2, H9, M7, M8) were this pattern.

2. **The `/iserver/accounts` preflight is mandatory.** Without it, `live_marketdata_snapshot` and `/iserver/account/trades` silently return metadata-only forever. `portfolio_accounts` does NOT satisfy this — it's a different namespace (P7-audit C2).

3. **Place-response status field is `order_status`, not `status`.** Reading the wrong key means instant fills look like "submitted" and the bot retries → double-positions (P7-audit C3).

4. **Place-response doesn't carry fill detail.** On instant fill, fetch `get_order_status(order_id)` for authoritative `filledQuantity` / `avgPrice`; the place-response only has the status (P7-audit C4).

5. **IBKR uses 503 for some 4xx-semantic permanent errors** (`is not found`, `already filled`, `already cancel`, `order is filled or canceled`). The retry policy must short-circuit these or it wastes backoff and trips the breaker (`shared/ib_retry.py:is_retryable`).

6. **`AveragePrice` / `ExecutionPrice` / `Price` — not `FilledPrice`.** Activities endpoint field naming. The closed-position lookup (`/iserver/account/trades`) is the authoritative fallback when activities returns 0.

7. **Crossed quotes happen during fast moves.** `mid = (bid+ask)/2` on a crossed market is nonsense; `_parse_quote_row` returns `mid=None` instead (P7-audit L9).

8. **Snapshot warmup is real.** First poll for a fresh conid returns metadata-only; 12 × 0.5s = 6s warmup is calibrated. Less is brittle (H10).

9. **cOID dedup is the only safe retry strategy for order placement.** `_ensure_coid` guarantees every order carries a `client_order_id`. IBKR dedupes server-side so a timed-out place that secretly succeeded won't double-fill on retry. Tests pin that the same cOID flows through every retry attempt of the same call (P7-audit H12).

10. **systemd `LoadCredentialEncrypted=` is the right answer for the 6 IBKR creds.** Host-key bound, off-process-env, tmpfs at runtime, runs before sandboxing so `ProtectSystem=strict` doesn't block reading. Pre-start verification (3 mandatory checks before `systemctl enable`) catches encrypt-step errors at the operator level.

### Operator gotchas (preserved from Saxo era, still apply)

11. **Always clear Python bytecode cache after `git pull` on VM.** Stale `__pycache__` was the cause of multiple "fix isn't running" incidents.

12. **Daily summary only at market close, not calendar day reset.** Calendar days change at midnight UTC (7 PM ET); trading days end at 4 PM ET. Never send a daily summary from `_reset_for_new_day()` — only from main.py after-hours check.

13. **Google Sheets API can hang indefinitely.** All `gspread` calls are wrapped in `_sheets_call_with_timeout()` (10s) so a 503 doesn't freeze the trading loop. Same pattern applied to Secret Manager (10s) and file locks (10s polling on `LOCK_NB`).

14. **Profit target must not exceed credit received.** Otherwise it's literally unreachable. `_calculate_profit_target` caps the target at credit.

15. **HOMER's fallback chain matters.** When Sheets logging times out, stop events still need to land in the journal. HOMER falls back to log-file parsing of MKT-025 events, then P&L identity derivation for the missing piece.

For the full 86-fix history including all Saxo-era bugs and resolutions, see `bots/hydra/__init__.py` Version History.

---

## Documentation

### By problem type

| Problem | Document | Key sections |
|---|---|---|
| **🚀 Going live (START HERE)** | [docs/GO_LIVE_MASTER.md](docs/GO_LIVE_MASTER.md) | Umbrella: the two go-live levels, the A/B/C/D/E status matrix, the tests+pass-criteria appendix, and the flip procedure — links out to RB-8, the flip scripts, `broker_paper_smoke.py`, the D trio, and the readiness checklist |
| IBKR migration history | [docs/migration/HYDRA_STANDALONE_REWRITE_PLAN.md](docs/migration/HYDRA_STANDALONE_REWRITE_PLAN.md) | F1–F7 + P1–P7 phases |
| P7 audit findings (49 issues, all closed) | [docs/migration/P7_AUDIT_FINDINGS.md](docs/migration/P7_AUDIT_FINDINGS.md) | Round 1 register + Round 2/3 verifications |
| Credentials setup | [deploy/IBKR_CREDENTIALS_SETUP.md](deploy/IBKR_CREDENTIALS_SETUP.md) | One-time setup + pre-start checklist |
| HYDRA strategy spec | [docs/HYDRA_STRATEGY_SPECIFICATION.md](docs/HYDRA_STRATEGY_SPECIFICATION.md) | Full spec: decision flows, MKT rules, stop math |
| Deciding WHICH strategy to build next | [docs/STRATEGY_CANDIDATES.md](docs/STRATEGY_CANDIDATES.md) | Scored backlog (ease/differentiation/uncorrelatedness/credibility/overhead) of candidate strategies not yet implemented; supersedes `docs/THETA_PROFITS_STRATEGY_ANALYSIS.md` |
| Adding a NEW strategy (playbook + audit) | [docs/NEW_STRATEGY_PLAYBOOK.md](docs/NEW_STRATEGY_PLAYBOOK.md) | Step-by-step (Steps 0–10) distilled from Strategy D; coexistence checklist; go-live gate; audit log |
| Strategy grouping + new-calendar design | [docs/STRATEGY_GROUPING_REDESIGN.md](docs/STRATEGY_GROUPING_REDESIGN.md) | Why the taxonomy/groups exist; comparability rules; D/E calendar design |
| Living next-steps tracker | [docs/NEXT_STEPS.md](docs/NEXT_STEPS.md) | What's done / in-flight / next across this work |
| Strategy D go-live (runbook + scope + plan) | [docs/migration/D_GOLIVE_RUNBOOK.md](docs/migration/D_GOLIVE_RUNBOOK.md) | Canonical go-live runbook; [scope+audit (NO-GO verdict)](docs/migration/D_GOLIVE_SCOPE_AND_AUDIT.md); [MVL-D phase-1 plan](docs/migration/D_MVL_PHASE1_PLAN.md) |
| Strategy H go-live (scope + audit) | [docs/migration/H_GOLIVE_SCOPE_AND_AUDIT.md](docs/migration/H_GOLIVE_SCOPE_AND_AUDIT.md) | **NO-GO** verdict + 15-item risk register + the HG-1..HG-10 gate + halt criteria. H has **zero observations** — the next step is to run the dry run, not to flip it. MVL plan and runbook deliberately deferred with stated preconditions. |
| HYDRA trading journal | [docs/HYDRA_TRADING_JOURNAL.md](docs/HYDRA_TRADING_JOURNAL.md) | Daily results (updated by HOMER) |
| Buffer optimization | [docs/HYDRA_BUFFER_OPTIMIZATION.md](docs/HYDRA_BUFFER_OPTIMIZATION.md) | Per-VIX-regime buffer study |
| Early close analysis | [docs/HYDRA_EARLY_CLOSE_ANALYSIS.md](docs/HYDRA_EARLY_CLOSE_ANALYSIS.md) | Why MKT-018 is disabled |
| MEIC base strategy | [docs/MEIC_STRATEGY_SPECIFICATION.md](docs/MEIC_STRATEGY_SPECIFICATION.md) | Tammy Chambless's MEIC |
| Variant testing (superseded — stub points to archive) | [docs/HYDRA_VARIANT_TESTING_PLAN.md](docs/HYDRA_VARIANT_TESTING_PLAN.md) | Historical context only; use `docs/STRATEGY_GROUPING_REDESIGN.md` + `docs/NEW_STRATEGY_PLAYBOOK.md` for adding new variants |
| Alert system | [docs/ALERTING_SETUP.md](docs/ALERTING_SETUP.md) | Pub/Sub + Cloud Function deploy |
| Multi-bot Position Registry | [docs/MULTI_BOT_POSITION_MANAGEMENT.md](docs/MULTI_BOT_POSITION_MANAGEMENT.md) | Vestigial on this branch but still loaded |
| Scripts inventory | [scripts/README.md](scripts/README.md) | Which script to use for which task |

### Saxo-era docs (historical, on `main`)

| Document | Note |
|---|---|
| `docs/SAXO_API_PATTERNS.md` | Saxo-era API patterns — superseded by this file's "IBKR Integration" section |
| `docs/IRON_FLY_*.md` | Iron Fly bot — **deleted on this branch** (P5a); kill-switched on `main` |
| `docs/DELTA_NEUTRAL_*.md` | Delta Neutral bot — **deleted on this branch** (P5a); kill-switched on `main` |
| `docs/MEIC_EDGE_CASES.md` | 79 MEIC edge cases (still relevant — HYDRA inherits from MEIC) |

---

## Important Notes

1. **Git on VM:** must run as `calypso`: `sudo -u calypso bash -c 'cd /opt/calypso && git pull'`
2. **Service names use underscores:** `hydra`, **`hydra_variant_g`** (the LIVE seat since 2026-12-14), **`hydra_variant_bl`** (held it 2026-10-09 → 2026-12-14), `hydra_variant_b`, `hydra_variant_c`, `hydra_variant_d`, `hydra_variant_e`, `hydra_variant_f`, `hydra_variant_g`, **`hydra_variant_gf`**, **`hydra_variant_h`**, `dashboard` (plus `hydra_variant_bm` + `calypso-broker-live`, built but not installed). ⚠️ **`hydra_variant_h` was missing from every list in this file until 2026-09-28** — including the emergency stop, which therefore did not stop it. It is dry-run-locked so nothing was at risk, but that is the same defect this file already recorded for D/E/F/G on 2026-09-19, repeated. It was also found `systemctl is-enabled` = **disabled** (running, but would not survive a reboot) and on older bytecode than the rest of the fleet; both fixed 2026-09-28. **When adding a variant, grep this file for `hydra_variant_g` and add the new unit to every hit.**
3. **Log locations:** `/opt/calypso/logs/hydra/bot.log`; variants under `/opt/calypso/logs/hydra_variant_{bl,b,c,d,e,f,g,gf,h}/` (⚠️ `bl` and `bm` shipped pointing at `logs/hydra_variant_b/` — the config's `logging.log_dir` BEATS `HYDRA_VARIANT_ID`; fixed 2026-10-09, pinned by `tests/test_variant_log_isolation_2026_10_09.py`); the real-money broker would write to `logs/broker-live/broker.log`
4. **State files:** `data/hydra_state.json`, `data/variant_{bl,b,c,d,e,f,g,gf,h}/hydra_state.json`. Calendar variants D/E also keep a sidecar `data/variant_{d,e}/dc_open_trades.json` (open calendars) + an isolated `data/variant_{d,e}/dc_calendar.db` (calendar tables, separate from the shared `backtesting.db`).
5. **Position Registry:** `data/position_registry.json` — vestigial on IBKR (always empty), kept loaded for back-compat
6. **Token Keeper:** dead on this branch. The `services/token_keeper/` code and the `deploy/token_keeper.service.disabled-on-this-branch` unit (suffixed so no `deploy/*.service` install loop can pick it up) exist only for back-compat with `main` and must never be started. IBKR OAuth 1.0a is unattended.
7. **All four sibling bots:** **deleted on this branch** (P5a/P5b). `git ls-tree HEAD bots/` shows only `__init__.py` + `hydra/`. The kill-switched versions live on `main`.
8. **The legacy `--live` CLI flag:** retained for back-compat as a no-op. The bot logs a NOTE at startup if it sees the flag.
9. **Branch policy:** non-trivial work happens on a feature branch off `hydra-ibkr-standalone`. Merge back via PR. Pre-merge: full test suite (`python -m pytest tests/ -q`) must pass.
10. **Memory:** `bots/hydra/__init__.py` Version History is the authoritative log of behavior changes. CLAUDE.md (this file) is the operator reference and intentionally summarizes — historical fix detail belongs in the version history, not here.
