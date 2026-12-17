"""
HYDRA 0DTE Trading Bot — IBKR Web API

Multi-Entry Iron Condors (SPX 0DTE) with credit gates, progressive OTM
tightening, and hold-to-expiry. Based on Tammy Chambless's MEIC strategy.

Broker: Interactive Brokers Web API (ibind OAuth 1.0a, no gateway).
Account: paper only on this branch. Saxo Bank has been removed end-to-end
— see Version History 2.0.0-rc.1 and `docs/migration/HYDRA_STANDALONE_REWRITE_PLAN.md`.


### 2026-12-17 — **TWO REPORTING-INTEGRITY FIXES.** Neither changes a trading
### decision; both stop a reader being misled by a number that looks exact.
###
### **1. `trade_stops.quoted_mid_age_seconds` (schema v22).**
### `quoted_mid_at_stop` is `entry.{call,put}_spread_value` — a PROPERTY
### derived from the per-leg prices the monitor loop last refreshed, NOT a
### quote taken at close time. At an MKT-047 EOD flatten it can be minutes
### old, so `slippage_on_close` silently blends execution quality with market
### movement since that sample. Measured on `bl` 2026-12-11: the column read
### **297.50, captured 15:46:40**, four minutes before a 15:49:48 flatten
### whose real cross-the-spread cost was **~$420** — and 5 of its 6 legs
### filled AT OR BETTER than our own marketable limit, so a reader taking the
### column at face value concluded the opposite of what happened.
###
### Deliberately **provenance, not re-measurement**: re-quoting inside
### `_record_stop` samples the book AFTER our own fill, which is a different
### (and also wrong) number. Recording the age makes every row
### INTERPRETABLE — filter to fresh marks — and changes nothing that decides.
### `None` = never marked, distinct from `0.0` = marked this very tick (the
### falsy-zero trap this file already records fixing twice).
###
### 🔑 **The first attempt was INERT and a test caught it.** The ALTER was
### appended to `MIGRATION_V5_SQL`, which is gated on `current_version < 5` —
### so every live database (all at v20/v21) would never have run it and the
### column would have existed only on freshly-created DBs. It now has its own
### `MIGRATION_V22_SQL` with a `current_version < 22` gate, and a test pins
### that it is NOT in the v5 list. An ALTER in the wrong list is a fix that
### looks deployed, which is this file's most-repeated defect class.
###
### **2. A PARTIAL Telegram chunk delivery no longer reports TOTAL failure**
### (`cloud_functions/alert_processor/main.py`). `send_telegram` ANDed its
### per-chunk results, so a long message whose first chunk sent and second
### failed returned False. `process_alert` then raises `AlertDeliveryFailed`
### when every REQUESTED channel failed, the push answers non-2xx, and
### Pub/Sub redelivers — but **a retry cannot resume mid-message.** It
### re-sends the WHOLE alert, including the chunk that already arrived: the
### 2026-11-11 duplicate-alert defect, which is exactly why the raise was
### narrowed to total failure in the first place. This counter was the one
### remaining way a partial could be smuggled in as a total.
###
### Now: nothing through → False (a retry is a clean re-attempt, no
### duplication); some through → True, with an ERROR line naming how many
### chunks were lost. **The missing tail is LOST, not retried** — read that
### line, not the return value. A single-chunk message is unaffected (sent=0,
### failed=1 → False), which is the common case, so ordinary failed alerts
### keep retrying exactly as before.
###
### ⚠️ `cloud_functions/` is **NOT** in the VM `git pull` deploy path — this
### half needs its own `gcloud functions deploy`, with NO trigger flags, and
### `deadLetterPolicy` + `eventTrigger.retryPolicy` re-read afterwards.
###
### Pinned by `tests/test_mark_age_and_telegram_chunks_2026_12_17.py` (16
### tests, incl. real-SQLite fresh-create AND v21→v22 upgrade). Mutation-
### verified three ways: the ALTER back in the v5 list fails 2, re-ANDing the
### chunk results fails 2, removing the LIVE-path stamp fails 1.

### 2026-12-17 — 🔴 **A CANCELLED ORDER REPORTING `0/0 filled` WHILE NAMING
### `avgPrice: 3.30` STRANDED AN UNTRACKED NAKED SHORT ON THE LIVE SEAT FOR
### ~17 MINUTES.** ORDER-010-PRICE. Variant G, 2026-12-15, entry #2.
###
###     11:16:07  Attempt 1: LIMIT @ $3.30                  (rung 1)
###     11:16:47  Cancelling working order 1760501598 (0/1 filled)
###     11:16:53  Attempt 2: LIMIT @ $3.20                  (rung 2)
###     11:16:55  ✓ Filled Put 6895 1/1 @ avg $3.20          (booked ONE)
###               ... the broker held TWO, avg cost $3.2339 ...
###     11:32:12  POS-003: conid 953588952 expected -1, broker shows -2
###               QTY-LEDGER: est $323.39 of premium OUTSIDE the booked record
###
### Order 1760501598 still reports, days later, `filledQuantity: 0.0,
### totalSize: 0.0, sizeAndFills: '0/0', Cancelled` **while carrying
### `avgPrice: '3.30'`** — it says it filled nothing AND names the price it
### filled at. So the cancel at 11:16:47 was a faithful read of a record that
### lied, and rung 2 doubled a position nothing was tracking. On an
### undefined-risk seat that is a naked short with no stop monitoring it.
###
### **Why all three existing guards were structurally blind.**
### * MONOTONIC (2026-11-10, `c43f4cfe`) preserves a high-water mark. This
###   order NEVER reports a non-zero count — 0 → 0 → Cancelled — so there is
###   no mark to preserve. The rule is not wrong; it has nothing to act on.
### * `ib_client._build_fill_result_dict`'s sibling guard keys on
###   `status == "filled"`. This record says `Cancelled`.
### * The A2 position check read `+0` TWICE, including a deferred pass 120s
###   later, because the IBKR position feed lagged — measured 2m40s that day
###   against the ~20s assumed elsewhere in the docs.
###
### **Fix.** `_fill_price_contradicts_count` reads the one field in the record
### that cannot be faked: IBKR does not invent an average fill price for an
### order that never executed. Wired at the two sites that decide whether a
### post-cancel count may be trusted — `_await_terminal_fill`'s terminal-status
### return (the strict branch, a partial already banked) and the rung loop's
### single-read path (the branch THIS incident took, nothing banked yet).
###
### It does **NOT** guess a quantity. A price proves something executed, never
### how much, so both sites fail closed into machinery that already exists:
### `settled=False` → ORDER-010-SETTLE → `cancelled=False` → L-C3, which
### orphans the order, flattens any prior partial and aborts the leg for
### reconciliation. Effect on the real incident: a CRITICAL at 11:16:50
### instead of a HIGH at 11:32:12 — ~15 minutes earlier — and the broker left
### at −1 instead of −2.
###
### **Scope is deliberately wide here and that is not a contradiction of the
### 2026-11-14 decision.** That one narrowed `snapshot > 0` to
### `filled_so_far > 0` because breadth cost 255 extra six-second waits on the
### thread the stop monitor shares, against a measured 54s stop warning time.
### This check costs nothing: the status dict is already in hand at both
### sites, no extra request, no extra waiting. A positive count still short-
### circuits it, so the monotonic fallback is untouched and an honest
### zero-fill cancel (255 measured) still escalates to the next rung.
###
### ⚠️ **1 contract is NOT a defence against this class.** It arrived through
### multi-RUNG pricing, not a partial fill — each rung requests a whole
### contract — so sizing down does nothing. And **reconciliation remains the
### working detector**: POS-003 caught it from cost-basis arithmetic ($3.2339
### across two contracts cannot come from one fill), independent of any order
### record. The 15-minute latency was its hourly interval plus a deliberate
### 60s confirmation window, not a failure to look.
###
### Pinned by `tests/test_order010_price_contradiction_2026_12_17.py` (15
### tests), which drives the REAL rung loop through `_place_option_order_ib`
### rather than reimplementing it, and carries a control that removes only the
### price field to prove ordinary entries still escalate. Mutation-verified
### three ways: neutralising the helper fails 5 tests, removing only the
### strict-branch check fails 1, removing only the rung-loop check fails 1.

### 2026-12-15 — 🔴 **THE LIVE SEAT PRINTED `$0` AS THE MAX LOSS OF AN
### UNBOUNDED STRUCTURE.** Found on variant G's FIRST REAL POSITION, hours
### after it took the live paper seat.
###
### G opened SC 7025 / SP 6895 for $755 credit at 10:46:18 ET. Every heartbeat
### from then on read:
###
###     Max Loss: $250 (stops) / $0 (no stops)
###
### The `$250` is correct ($1,005 of per-side stops less $755 of credit). The
### `$0` says an undefined-risk naked short strangle **cannot lose anything if
### its stops fail** — the exact inverse of this strategy's defining property,
### printed on the one seat in the fleet placing real orders, on day one.
###
### **Cause — third instance of one defect class.**
### `MEICStrategy._calculate_max_loss_catastrophic` derives the figure from
### `spread_width * 100 * contracts`. A permanently wingless structure has
### width 0, so it computes `0 - total_credit`, which is NEGATIVE, and the
### closing `max(0.0, ...)` clamps it to **0.0**. The same base-derives-from-
### width assumption already produced G's capital-of-0 (fixed in `_entry_margin`,
### D2) and the calendars' own override. The difference, and why this one is
### worse: those produced an obviously ABSENT number, this produces a confident
### WRONG one that a reader has every reason to trust.
###
### **Fix:** `StrangleStrategy._calculate_max_loss_catastrophic` returns
### `float("inf")` while any naked short side is still live, and the heartbeat
### renders that as **UNBOUNDED**. `inf` is deliberate over a large sentinel —
### it is the true answer, cannot be mistaken for dollars, and forces consumers
### to handle it rather than silently print a plausible figure.
###
### ⚠️ **Do NOT gate this on `requires_protective_wings`** — the obvious fix,
### and it is wrong. Variant **H sets the same flag for the OPPOSITE reason**
### (a LONG strangle: both legs bought, max loss IS the debit, bounded and known
### before entry), and the calendars set it while overriding this method with
### their own debit. The flag means "no wings", not "unbounded"; only a wingless
### SHORT is unbounded. A test mutation that extends the override to H fails,
### on purpose.
###
### ℹ️ **Display-only, verified not merely asserted.** `_build_daily_summary`
### computes its own `max_loss_catastrophic` from
### `capital_deployed - total_credit` and never calls this method, so no DB
### column, no `daily_summaries` row and no state file can receive `inf`; the
### only reachable consumers are log lines. `shared/logger_service` gained
### `_fmt_risk_dollars` as belt-and-braces for the (fleet-wide disabled) Sheets
### risk columns, since `f"{inf:.2f}"` renders the string `"inf"`.
###
### ⚠️ **A/B/C/F are untouched** — a defined-risk IC has a real bounded max loss
### and the base arithmetic is right for it (pinned: 75pt / $1,000 credit ->
### $6,500).
###
### Pinned by `tests/test_unbounded_max_loss_2026_12_15.py` (22 tests),
### mutation-verified four ways: removing the override fails 6, extending it to
### H fails 1, reverting the heartbeat format fails 2, dropping the formatter's
### inf guard fails 1.
###
### 🔑 **Operator lesson, and it is this file's own:** the bug was not found by
### a test or an alarm. It was found by READING the live seat's first heartbeat
### line by line, because it was the first one that had ever mattered. Nothing
### in 131 dry-run entries surfaced it — the figure was equally wrong all along
### and nobody had reason to look.

### 2026-12-13 — TWO MEASUREMENTS, NO CODE CHANGE. Both are recorded here
### because the next reader will otherwise re-derive them from a wrong baseline,
### which is exactly what happened to me on the first pass.
###
### 1. **`slippage_on_close` is NOT an execution metric — `quoted_mid_at_stop`
###    is a STALE snapshot.** `_record_stop` takes it from
###    `entry.call_spread_value` / `entry.put_spread_value`, which the monitor
###    loop refreshes on its own cadence — so at an MKT-047 EOD flatten the
###    "quoted mid" can be MINUTES old and the column silently blends execution
###    quality with market movement since that sample.
###
###    Measured on the live seat 2026-12-11, whose three `early_close` events
###    are `bl`'s **worst three of 47**: `quoted_mid_at_stop` read **297.50**
###    for E#1/E#2, captured at **15:46:40** — four minutes before the flatten.
###    The live book at 15:49:48 was short put 0.95/1.00, long put 0.40/0.45,
###    i.e. a cross-the-spread cost of **$0.60/share = $420**, not $297.50.
###    Against the ACTUAL touch rather than the stale mid:
###
###      E#1  paid $0.65/sh vs $0.60 touch  ->   +$35   (normal)
###      E#2  paid $0.94/sh vs $0.60 touch  ->  +$238
###      E#3  paid ~$0.94/sh vs $0.35 touch ->  +$413
###
###    So ~$650 of the $732.50 recorded sits in two events and E#1 was fine,
###    where the raw column spreads the cost evenly across all three.
###
###    🔑 **The execution itself was good**: 5 of 6 legs filled AT OR BETTER
###    than our own marketable limit (1.20->1.10, 0.40->0.45, 0.70->0.71,
###    1.00->0.95, 1.50->1.34, 0.40->0.40). A reader who takes
###    `slippage_on_close` at face value concludes the opposite.
###
###    ⚠️ **This also caveats every cross-variant fill comparison**, including
###    the 2026-12-12 G-vs-`bl` one (G simulated +$8.34/contract against `bl`
###    real +$9.31, B-A +$12.98). Both sides of that use this column, so the
###    comparison stands — but neither figure is purely execution.
###
###    ⚠️ **And it corrects a benchmark I quoted wrong**: Friday was first
###    measured against **$65.19**, which is `bl`'s BLENDED all-exits mean. Split
###    by `exit_reason` the right baseline is **`early_close` n=47, mean
###    +$44.57, median +$35.00** (`stop_loss` n=7, mean +$203.57) — so Friday
###    was **5.5x** its own exit class, not the 4x first reported, and above
###    even bl's stop-loss mean. **Always split exit_reason before quoting a
###    close-cost average**; the two populations differ by 4.6x.
###
###    NOT fixed. Sampling the book at close time is the correct fix, but it
###    lands in a money-path file (resetting the strict clean-day streak that
###    gates real money) for a reporting-only column. Bundle it; do not spend
###    the clock on it alone.
###
### 2. **Same-strike merges are ROUTINE, and the "we moved our own market"
###    story does NOT generalise.** E#1 and E#2 held the identical 7060/7050
###    put spread on 2026-12-11, so IBKR merged them at `(conid, side)` — the
###    log shows `short_put (conid 943284162) sits at -14 against an expected
###    -7` — and the A2 guard correctly read it as an incomplete fill rather
###    than an over-fill to correct. E#2 then paid **$1.65 for the contract E#1
###    had just bought at $1.10, 31 seconds earlier**, which looks like our own
###    14-lot footprint in a thin 0DTE option.
###
###    Tested across `bl`'s whole history and **unsupported**:
###      - shared short strikes on **11 of 18 multi-entry days (61%)**
###      - of the 6 groups where both sides closed: first close
###        **$36.67/contract**, later close **$41.19/contract**
###      - direction **FLIPS in 3 of 6** (10-14, 11-12, 12-08 got CHEAPER)
###    n=6 with mixed sign is not a mechanism. 2026-12-11 is the largest
###    instance, not evidence of a pattern — do not cite it as one.
###
###    🔑 The 61% self-collision rate is the useful number, and it is operator
###    context for the G promotion: CLAUDE.md records G and `bl` choosing the
###    same short strike on **42% of shared sessions**, and this says `bl`
###    collides with ITSELF more often than that. The merge hazard is ordinary,
###    the A2 guard is what makes it survivable, and `flip_g_live.sh` demoting
###    `bl` BEFORE promoting G is the right ordering.
###
###    Also measured and benign: E#3 was first SKIPPED by MKT-047 ("every alive
###    short >= 20pt OTM") and then caught by `MKT-047-RECHECK` drifting back
###    inside the cushion 13 minutes later. Its short put partial-filled 1 of 7
###    at $0.95 and the residue was cancelled and re-sent with the limit raised
###    **$1.00 -> $1.50**, filling at $1.34 (~$234 on 6 contracts). The RECHECK
###    is a safety feature working; its cost is buying later and worse than the
###    primary flatten would have. One observation — NOT a basis for tuning the
###    retry escalation, which the 2026-09-27 config freeze exists to prevent.
###
###    🔑 **The flatten was correct risk management, not a leak.** SPX fell into
###    the close to **7069** against short puts at **7060 and 7055** — 9 and 14
###    points OTM, minutes from cash settlement, $7,000 max loss per entry. The
###    heartbeat read "Put: 89% cushion" throughout, which is a misleading risk
###    readout at that distance.
###
### 3. **Skip-reason attribution: the whipsaw filter runs BEFORE the FOMC T+1
###    gate** (`strategy.py` ~8726 vs ~8744), so on a day that is both whipsawy
###    and an FOMC T+1 the recorded reason is `WHIPSAW_SKIP` and the blackout
###    never evaluates. Neither the decision nor the P&L changes — the entry is
###    skipped either way — only `skipped_entries.reason` and the safety-event
###    label do. Affects roughly 8 days a year.
###
###    Deliberately NOT reordered: `strategy.py` is ECONOMIC to
###    `scripts/measurement_clock.py`, so a pure-attribution reorder would reset
###    the strict clean-day streak that gates real money. Read the DATE against
###    `shared/event_calendar.py` before attributing any skip on a T+1.

### 2026-12-09 — ARGUS, the health monitor, was being KILLED mid-check on up to
### 11 ticks a day, and nothing anywhere reported it.
###
### Found by a routine two-day sweep, five days before variant G takes the live
### paper seat with undefined-risk naked shorts — i.e. in the window where the
### freeze detector matters most.
###
### 1. 🔴 **33 kills in 10 days, invisible.** `argus.service` is `Type=oneshot`
###    with `TimeoutStartSec=60`; a run that crosses it is SIGTERMed, and a
###    killed health check writes no `health_log.jsonl` line, no incident file
###    and sends no alert — it reports NOTHING. The only trace was
###    `Failed with result 'timeout'` in the journal, and `systemctl --failed`
###    goes clean the moment the next tick passes. Rate: 1–2/day through 12-05,
###    then **11 on 12-08 and 5 by midday 12-09**, and **20 of the 33 landed in
###    the UTC-14 hour — the market open**, all but one inside RTH. Cause is
###    growth, not a new call: a clean run measures **24s** (14 venv-interpreter
###    forks + one network call) and RTH contention pushed it past 60s.
###    Budget raised to **180s** (~7x the clean baseline, still inside the
###    15-minute period) and the script now mirrors the number so the two
###    cannot drift.
###
### 2. **The run now reports its own near-misses, and its own kills.** A marker
###    is written at start and removed only on the two NORMAL exit paths —
###    deliberately NOT via a `trap`, which would run on SIGTERM and erase the
###    evidence of the exact event it exists to record — so the NEXT run says
###    "that cycle is UNKNOWN, not healthy". Separately the run times itself and
###    warns at 90s, and `run_elapsed_s`/`run_budget_s` go into the health log,
###    so slowness becomes a series instead of a surprise.
###
### 3. **Check 8's `gsutil` probe: ~96 network calls a day for a once-a-day
###    fact.** Measured 2.1–2.5s each, and UNBOUNDED — a hung probe could eat
###    the whole budget and get the check killed. Now memoized on SUCCESS only
###    (a past date's object cannot stop existing; the memo self-invalidates at
###    the ET roll-over) and bounded by `timeout`. A probe that is KILLED reports
###    `unchecked` — not `ok`, which would invent an all-clear, and not
###    `missing`, which would invent an incident. Same rule as the
###    feed-freshness audit: a zero nobody measured is not a healthy zero.
###
### 4. **ARGUS could not see swap at all.** Its memory check reads `free`'s
###    `Mem:` row only — and the kernel evicts cold pages precisely IN ORDER to
###    keep RAM available, so a filling swap makes the RAM figure look BETTER.
###    Measured: **1,128 MB of 2,047 MB swap in use, 94 MB of it the live seat's,
###    while RAM read 39% against a higher warn threshold and ARGUS said ok.**
###    Now `swap_pct` + `swap_in_pps` + `swap_out_pps` are recorded every run.
###
### 5. 🔴 **FOUND BY CI, and it would have made fix 2 useless: on a PASSING run
###    ARGUS emitted the warning COUNT and never the warning TEXT.**
###    `WARNINGS[@]` was iterated only inside the FAIL branch, so a passing run
###    printed `ARGUS: PASS (3 warnings)` and nothing else — in the journal or
###    anywhere. The new "previous run never completed" line would therefore
###    have been invisible in production, which is the exact defect class this
###    whole change is about. It also covered PRE-EXISTING warnings, including
###    **"GCS backup missing"** — a warning, not a failure, so a night with no
###    backup reported as PASS with a number beside it. The PASS path now prints
###    each warning as `ARGUS WARN: …`. Fixing only the test would have shipped
###    a report nobody could read.
###
### 🔑 **MEASURED AND DELIBERATELY NOT ACTED ON — the swap is not hurting us,
### and the obvious fix (resize the VM) is not justified by the evidence.**
### RTH heartbeat cadence, 2026-12-08: the live seat `bl` ran **mean 27.3s
### against an expected 25s** (pacing 2.5), max 242s, and its only two
### in-session gaps over 120s (214s at 14:18, 242s at 14:48) coincide EXACTLY
### with its A2 deferred-settle windows — by design, not memory. Variant **G,
### the incoming live seat, ran mean 12.9s with ZERO gaps over 60s** — the
### best-behaved process in the fleet, and structurally lighter than `bl`
### because a 1-contract order cannot partially fill and so cannot trigger the
### ORDER-010 escalation that starves the monitor. Swap-in averages **1 page/s
### over 274 days of uptime** and 0–4 pages/s over 60s windows: the pages are
### COLD, parked by the kernel, costing nothing. So the swap warning fires only
### on ACTIVE paging (100 pages/s on a 15-minute average, ~100x the long-run
### rate) and never on usage — warning on 55%-parked would be an alert that
### says the system is working, which is the noise class this file keeps
### recording.
###
### ⚠️ **A 15-SECOND sample read 136 pages/s and would have crossed that
### threshold.** It is a burst; the 60s and long-run averages are 0–4. Stated
### because it nearly set the threshold an order of magnitude too low, and
### because it is the same denominator trap recorded for the GEX cap (a contract
### COUNT where the decision turns on OI SHARE): check the AVERAGING WINDOW the
### mechanism actually uses before calling a rate alarming.
###
### FOUR PROCESS NOTES, all worth more than the fix:
###
### - 🔴 **CI caught a defect that NO local run could have.** `health_check.sh`
###   needs `declare -A` (bash 4+) and macOS ships 3.2, so the five
###   whole-script tests SKIP locally — they had never executed anywhere until
###   CI ran them, and two failed immediately: the warning-text gap above, and a
###   test of mine that borrowed the platform's real `timeout` BINARY and
###   `read_text()` it into a shim (fine on macOS, which has none; an ELF read
###   as text on Linux). Both were then verified on the VM under bash 5.2.15
###   with a standalone driver, rather than spending a second CI cycle guessing.
###   A green local suite is not evidence CI passes.
###
### - 🔴 **Editing a file under a running mutation sweep left a MUTANT in the
###   working tree.** The sweep restores from a backup taken before the edit, so
###   stopping it mid-cycle left mutant #3 — "a MISSING backup is memoized too",
###   which silences the alarm until midnight — sitting in `health_check.sh`.
###   The suite was green at the time only because it had not been re-run. Caught
###   by diffing against the stray `.mutbak`, not by review. Never edit files
###   under a live mutation run.
### - **The test suite found a real defect in the fix itself.** The first version
###   ran `timeout … gsutil …` with no fallback; on a platform without `timeout`
###   the pipeline exits 127 — neither 0 nor 124 — so it landed in the `missing`
###   branch, and **a missing TOOL produced a phantom backup incident**. Now
###   prefers `timeout`, then `gtimeout`, else probes unbounded: an unbounded
###   call is a performance problem, a false "missing" is a false alarm.
###
### - **The mutation sweep found two TIMING-DEPENDENT tests of a timing guard.**
###   The same-second test set the previous timestamp to `int(time.time())` and
###   trusted the block to run inside that second; it did not, dt became 1, and
###   the division-by-zero path was never executed — so removing the dt guard
###   left all 52 tests GREEN. A neighbouring rate test asserted 10 pages/s and
###   got 9 for the same reason. Both now run against a FROZEN `date`, with a
###   control proving the freeze takes effect. A timing-dependent test of a
###   timing guard is no test at all, and only mutation testing showed it.
###
### Tests: tests/test_argus_run_budget_2026_12_09.py (60, + 5 that need bash 4+
### and so run in CI rather than on macOS). The three new decision blocks are
### EXTRACTED FROM THE SCRIPT and executed, and the CI set runs the whole script
### end to end — including a SIGTERM mid-run asserting the marker survives.
### `VMSTAT_FILE` is overridable for the same reason `CALYPSO_DIR` is: the rate
### arithmetic has a division and a reboot guard, and neither is testable with a
### literal path. Mutation-verified: 19 mutants, all caught.
### 2026-12-08 (later) — `flip_g_live.sh --check`, and the rehearsal immediately
### found a line of the flip script that bash was EXECUTING.
###
### 1. **`--check`: a read-only rehearsal of the flip.** Eight guards, and until
###    now the only way to learn that one would abort was to run the real flip at
###    22:45 on flip night. Two guards had already needed correcting for exactly
###    that (Guard 2's RTH sequencing trap, Guard 6's missing taxonomy row), and
###    both were found by reading rather than running. `--check` runs every guard
###    read-only and returns BEFORE the first mutation; exit 0 = would proceed,
###    exit 1 = would abort, and the summary names every blocker. It deliberately
###    CONTINUES past a failing guard (the one behavioural difference from a real
###    run) so one rehearsal names them all; all eight are read-only probes, so
###    nothing downstream depends on an earlier one having passed.
###
### 2. 🔴 **An unknown argument used to fall through to a real flip.**
###    `flip_g_live.sh --dry-run` — a flag that does not exist — was ignored, and
###    the script armed an undefined-risk strategy anyway. Now exits 2.
###
### 3. 🔴 **Found BY RUNNING IT: a line of bare box-drawing characters that bash
###    executes.** Inserting Guard 8 earlier the same day split the
###    `# ── Config edit helper ────` banner across two lines, leaving the second
###    without its `#`. `bash -n` accepts it (a stray command is valid syntax) and
###    all 25 Guard-8 tests passed against it, because they PARSE the script. Only
###    executing it produced `line 290: ────: command not found`. Harmless by luck
###    — no `set -e`, and the characters are not a real command — but a line of the
###    flip script was being executed rather than read, and it would have printed
###    a confusing error into the one log an operator reads while arming naked
###    shorts. This is the `source-grep tests are blind` lesson again, in a file
###    written the same day as the lesson was re-recorded.
###
### 4. **Telegram poll noise: 33 WARNINGs a day that all meant "recovered".**
###    `_consecutive_errors % ERROR_LOG_INTERVAL == 1` is true at 1, so the FIRST
###    failure of every run always warned; the suppression only ever covered
###    attempts 2..60 of a sustained outage. Measured on variant A 2026-12-08:
###    **33 poll failures in one session, every single one of them "error #1"** —
###    i.e. recovered on the next 5s poll. So the rate limiter had never
###    suppressed anything, while the only population that actually occurs filled
###    the log an operator greps for real faults. Now: a run shorter than
###    `ERROR_WARN_AFTER` (3 ≈ 15s) is DEBUG, at/above it is a WARNING naming the
###    consequence ("commands are not being received") and still rate-limited, a
###    run that warned gets an explicit RECOVERED line, and the DEBUG-suppressed
###    blips are disclosed as an hourly INFO aggregate — suppressed must not mean
###    unexamined (the FEED_DELAYED/UNCHECKED rule). Variant A only; the poller
###    keys on raw `HYDRA_VARIANT_ID`, not on `status`/`is_primary`, so the G
###    promotion does not move it.
###
### 5. **A test's slice was anchored on prose.** `idx(t, "Guard 5")..idx(t,
###    "Guard 6")` took FIRST matches, so a header sentence mentioning Guard 6 put
###    that match above Guard 5 and silently collapsed the slice to "". The test
###    then failed on "no ERR-handling branch found" — true for an empty string,
###    and nothing to do with the guard it claimed to check. Now anchored on the
###    `# ── Guard N` banner.
###
### MEASURED, NOT CHANGED (report, don't tune): the rate gate after `gf` started
### runs at **73.7% of calls waiting, mean 234.7 ms** (was 72% / 195 ms with nine
### processes). `portfolio:positions` is **36.6% of all calls (48,120)** — about
### 24k per trading day, ~1.03/s across RTH against ~0.42/s if it were one read
### per heartbeat, i.e. roughly 2.5 reads per heartbeat. A per-iteration memo
### would be the obvious lever and is deliberately NOT being taken: position
### reads lag a fill ~20s, and a stale pair of them is precisely what falsified
### the guard premise in the 2026-10-19 A2 over-close incident. Not before a
### naked-short promotion, and not without its own audit. Sampled over 448s after
### the close the whole fleet made **2** IBKR calls, so there is no after-hours
### leak — the load is entirely RTH.
###
### Tests: tests/test_flip_g_check_mode_2026_12_08.py (25, which EXECUTE the
### script: --help, an unknown arg, and a full --check all terminate before
### touching anything) + tests/test_telegram_poll_noise_2026_12_08.py (25, which
### execute the real failure/success methods and include four controls that
### reproduce the original predicate). Mutation-verified: 6 mutants on the flip
### script (removing the --check gate, re-splitting the banner, a guard exiting
### directly, an unknown arg falling through, the shim returning in a real run,
### the shim hardcoding exit 0) and 7 on the poller — all 13 caught. Full suite
### 7,129 passed, 17 skipped, 0 failed.


### 2026-12-08 — variant G promoted to the live paper seat (effective 2026-12-11),
### and the promotion found a SIXTH instance of the fleet-list defect plus a
### settlement-timing hazard in the flip script itself.
###
### No trading behaviour changed in this commit. G is still dry-run until
### `flip_g_live.sh` runs; this is the mechanism the flip needs in place.
###
### WHY G. Re-measured the whole fleet epoch-honoured on 2026-12-08: G is the
### ONLY variant with a positive lifetime P&L (+$3,922.55 / 73 days / t = 1.04)
### and the only one whose record survives leave-one-month-out (t stays +0.57 to
### +1.26 dropping ANY month — B's old positive record flipped sign dropping
### October). It is also the only variant that could be RESOLVED inside a year:
### ~250 traded days to |t| = 2, against ~950 for `bl` and ~10,700 for `b`.
### t = 1.04 is NOT proof of an edge; G holds the seat because it is the one
### strategy that can be FOUND OUT, not because it is proven.
###
### 1. `shared/strategy_taxonomy.py`: g -> "live", bl -> "dry_run_shadow".
###    Deployable AHEAD of the flip, and that is verified rather than asserted:
###    `live_seat_id()` resolves from the CONFIGS (`_dry_run_false_ids`) and only
###    TIE-BREAKS on this field, so the seat does not move until `dry_run` flips.
###    A test now pins that ordering, because the safety case rests on it.
###
### 2. 🔴 The fleet-wide EMERGENCY STOP in RUNBOOKS.md named
###    `hydra_variant_bl hydra_variant_bm` — it would have stopped a shadow and
###    left a NAKED, UNDEFINED-RISK seat trading. SIXTH recurrence of "a fleet
###    list written against the variants that existed when the line was authored"
###    (after `systemctl stop hydra` 09-19, the GCS backup `ab63407`, the gating
###    audit 11-16, eight runbook stop commands 11-22, and ARGUS 12-07) — and the
###    FIRST one caught by a test instead of a human: swapping the taxonomy made
###    `test_runbook_names_the_live_seat_2026_11_22.py` fail on all nine stop
###    commands in the file. That test derives the seat from the taxonomy, so the
###    next swap breaks the build until the docs follow.
###
### 3. 🔴 Guard 8 added to `flip_g_live.sh` — SETTLEMENT, not just flatness.
###    Guard 7 proved the account was FLAT, which on a 0DTE fleet is true from
###    ~16:00 ET when positions expire. Settlement books 21:45-22:37 ET, and the
###    script RESTARTS both `bl` and G — the exact stale-SPX restart that once
###    booked a phantom -$6,036.92. So a 16:30 run passed all seven guards green
###    and walked into it; the only control was a sentence in the script header
###    saying "run after settlement". Guard 8 requires a `daily_summaries` row
###    for today ET per restarted variant (written at settlement, and written
###    even on a zero-entry day, so "no row" means "not settled", never "quiet
###    day"). `SETTLE_IDS` is pinned by parsing the script's own
###    `systemctl restart hydra_variant_*` lines, so adding a restart without
###    extending the list fails the suite.
###
### 4. A SEQUENCING defect in RB-11 that would have aborted the flip: it said
###    "after the close + settlement" and THEN ran the paper smoke, but
###    `broker_paper_smoke.py --place` is RTH-only — outside regular hours it
###    exits 75 and writes NO PASS sentinel, which Guard 2 requires. Smoke during
###    RTH, flip after settlement, same ET day (the sentinel is ET-dated).
###
### 5. Tests that pinned the seat's IDENTITY rather than the invariant were
###    rewritten to derive it (dashboard `primary_id`, `_primary_id()`,
###    `is_primary`, the taxonomy live-seat lists). Each had already been edited
###    once per swap — "c" until 09-18, "bl" until today — which is how a test
###    stops being read and starts being updated. Where a literal was load-
###    bearing it was kept and scoped: the live seat's `display_name` IS its
###    Telegram identity, so it is pinned PER SEAT in `_ALERT_IDENTITY` — a
###    rename of the current seat still fails, but a swap needs one deliberate
###    entry instead of three edits. ⚠️ G's alert identity is
###    "Strangle (0DTE Naked)", not "HYDRA_*": Telegram wording changes at the flip.
###
### 6. 🔴 NOT done here, deliberately, and it is MANDATORY straight after the
###    flip: the tracked `config_variant_bl.json` ships `dry_run: false,
###    alerts: true`. The flip edits the VM copy, not the repo, and
###    skip-worktree does NOT stop a fast-forward pull overwriting it — so a
###    later pull would resurrect `bl` as a SECOND live seat, which is precisely
###    the 42%-strike-collision failure the swap ordering exists to prevent.
###    It cannot be done BEFORE the flip either: refreshing G's sample would arm
###    G on disk at pull time, and any `Restart=always` restart before the flip
###    would then put naked shorts on the wire while `bl` was still live. Safe
###    direction is sample-disarmed before, sample-truthful after. RB-11 STEP 3
###    carries the procedure, including the test that catches it being forgotten.


### 2026-12-08 — the daily-summary skip line named a cause that was
### demonstrably absent (three defects in one log line)
###
### Reported from variant GF's first start, which logged at ERROR:
###   "Daily summary SKIPPED — stale prior-day state
###    (state_date=2026-12-07, today=2026-12-07, spx_close=0.0)"
###
### `_daily_summary_is_stale` returns True for TWO INDEPENDENT reasons, and the
### message hard-coded the second one:
###   1. The two dates printed are IDENTICAL, so the new-day reset had NOT
###      failed. It fired on "no live SPX captured for today". The line
###      ASSERTED a cause instead of DERIVING it — the 2026-10-07 finding,
###      again.
###   2. It interpolated `strategy.current_price` while the predicate was
###      evaluated with `_spx_close` (the RESOLVED close). A DIFFERENT
###      VARIABLE — and `_resolve_spx_close` exists precisely because the two
###      diverge. In the divergent case the old line printed the value the
###      decision did NOT use, contradicting its own cause label.
###   3. ERROR regardless of consequence. One severity cannot be right for both
###      a brand-new variant with no session data (nothing is lost) and the
###      06-03 phantom (real aggregates discarded).
###
### Fix: `_daily_summary_stale_reasons()` returns the specific reason(s);
### `_daily_summary_is_stale` delegates and still returns a real bool, because
### four existing test files compare it with `is True` / `is False` (a mutant
### returning the list instead fails 14 tests). The message now joins the actual
### reasons, reports the close the decision used (plus the live price beside it
### when they differ), states `traded_today`, and DERIVES severity: ERROR when
### STALE_NO_RESET fired or the day traded — i.e. when something is genuinely
### lost — and WARNING otherwise. The sibling DB-write call site, which already
### printed the right variable, now names its reason too.
###
### Tests: tests/test_summary_skip_names_its_cause_2026_12_07.py (30).
### Mutation-verified: restoring the asserted cause fails 2, printing
### current_price again 1, a fixed ERROR severity 2, dropping
### had_trading_activity from the loss test 1, making the two reason strings
### indistinguishable 2, and returning the list instead of a bool 14.
###
### ⚠️ My own first version of the "old wording is gone" test searched main.py's
### TEXT and failed on this very entry's explanatory comment, which quotes the
### retired string. A text search cannot tell a live literal from a comment
### about it — and in the presence-asserting direction that mistake passes
### SILENTLY. The call-site tests now read string literals and f-string
### references off the AST.

### 2026-12-07 (part 2) — the operator's four decisions executed, and a DATED
### SILENT FAILURE found 25 days out: the FOMC calendar ran out at 2026-12-31
###
### Operator answers: adopt the halt criteria as drafted (Claude to commit),
### flip Fri 12-11 after the close for a clean Mon 12-14 start, build the FOMC
### shadow now, and make GH3 alert-only.
###
### 1. 🔴 shared/event_calendar.py had NO DATA PAST 2026, and said nothing.
###    ``FOMC_DATES.get(year, [])`` returns an empty list for an unknown year,
###    so from 2027-01-01 every ``is_fomc_announcement_day()`` call would have
###    answered False and EVERY FOMC skip in the fleet would have gone inert
###    without a single log line: A/B/C's ``fomc_announcement_skip``, the
###    ``fomc_t1_skip_enabled`` blackout on every variant, variant G's
###    live-seat skip (the whole G-1 resolution shipped hours earlier), and
###    ``flip_g_live.sh`` Guard 5 — which would then have waved G live into a
###    Fed announcement. Found while computing when the new FOMC shadow would
###    first produce unique data.
###
###    Fixed three ways, because adding dates alone would leave the class open:
###      - FOMC_DATES_2027 added, verified against the Fed's own calendar page
###        (8 meetings; the originally-announced Dec 7-8 meeting was DROPPED in
###        the revised schedule and is deliberately absent — an older source
###        would re-add it).
###      - An unknown year now logs an ERROR once per year naming the
###        CONSEQUENCE ("every FOMC skip in the fleet is INERT") and where to
###        get the dates, not merely that data is missing.
###      - ``has_fomc_data(year)`` so a caller can tell "not an FOMC day" from
###        "we have no idea". Guard 5 now uses it and FAILS CLOSED, checking
###        both the session's year AND the previous day's year (T+1 reads
###        backwards across a year boundary).
###
###    ⚠️ Oct 26-27 2027 is a "Monetary Policy Strategy Meeting" with NO policy
###    decision, so its day 2 is excluded from the announcement list via
###    NO_POLICY_DECISION_DATES — kept as an explicit exclusion rather than by
###    omitting the meeting, so the informational ``is_fomc_meeting_day`` still
###    sees a meeting that is really happening. Treating it as an announcement
###    would ALSO black out Oct 28 via T+1, costing two sessions a year for an
###    event that does not occur. 2027 therefore has 8 meetings and 7
###    announcement days.
###
### 2. GH3 implemented as an ALERT-ONLY detector (StrangleStrategy).
###    Never closes anything. CRITICAL Telegram when live; a distinct
###    GH3-DRYRUN log line in dry-run so there is no alert noise about a
###    simulated position. Wrapped so a detector fault can never break the stop
###    path, and it LOGS that fault rather than swallowing it.
###
###    🔑 THE QUANTITY IS A LOSS, NOT A COST-TO-CLOSE, and getting this wrong
###    was a live possibility rather than a hypothetical: my own first draft of
###    the GH3 row said "cost-to-close". Measured on G's 131 entries, the LOSS
###    form fires 0 times (peak ever $302.50) while the cost-to-close form
###    would fire on 6 put sides — every one a HEALTHY HIGH-CREDIT DAY.
###    Worked example, 2026-11-19 E#1 put: credit $1,555, cost-to-close peak
###    $1,625, actual worst unrealized loss $70, realized -$195. The
###    cost-to-close reading would have called that side $1,625 under water.
###    ⚠️ ``entry_mae_mfe.mae_value`` IS the cost-to-close form
###    (= MAX(spread_value); mfe_value = MIN(spread_value)). "Max Adverse
###    Excursion" reads like a loss and is not one. Same defect family as GEX
###    printing STRIKES into a contracts slot and "SPX DELAYED" about a SPY
###    quote: right number, wrong unit.
###
###    GH3's expected production firing rate is ZERO and that is correct BY
###    CONSTRUCTION — the per-side stop triggers at credit + buffer ($75-$250),
###    so $1,000 of unrealized loss is unreachable unless the stop FAILED to
###    execute. It is a stop-failure backstop, not an adverse-move trigger. A
###    detector that never fires is indistinguishable from a broken one, so it
###    logs its armed threshold at startup in BOTH modes and the tests make it
###    fire rather than resting on production silence.
###
### 3. Variant GF — the FOMC-event shadow of G (new variant, permanently
###    dry-run). Identical StrangleStrategy code and identical parameters to G
###    with exactly ONE difference, ``fomc_announcement_skip=false``, so the
###    event-day data the G-1 split gives up on the live seat is still
###    recorded at zero risk.
###    ⚠️ NOT an independent strategy: on all but the ~7-8 announcement days a
###    year it is a REDUNDANT COPY of G, so a GF-vs-G comparison compares a
###    strategy with itself. Its first UNIQUE observation is 2027-01-27 at the
###    earliest — 2026-12-09 is NOT one, because G is still dry-run with the
###    flag false that day and records it too.
###    Runs api_pacing_multiplier 4.0, the slowest heartbeat in the fleet,
###    because the shared IBKR rate gate measured 72% of 62,946 calls waiting
###    with a 195ms mean on 2026-12-07 and a 10th process is a real cost.
###    Wired into the taxonomy, both NIGHTLY AUDIT variant lists, the dashboard
###    settings, and all four CLAUDE.md fleet commands including the EMERGENCY
###    STOP — pinned by a test that derives the requirement from the taxonomy,
###    because this repo has recorded a fleet list written without a variant
###    FOUR times.
###
### 4. 🔴 ARGUS was NOT health-checking the LIVE PAPER SEAT, for ~2 months.
###    Found while adding GF to the fleet lists. services/argus/health_check.sh
###    had VARIANT_IDS=("b" "c" "d" "e" "f" "g") — no "bl" (live seat since
###    2026-10-09) and no "h" (created 2026-09-23). The HEALTH MONITOR was
###    watching a dry-run shadow and not the bot placing real paper orders.
###    The list's own comment claimed "all six are watched regardless so a
###    future live-seat swap needs no code change here"; that promise failed on
###    the very next swap because `bl` was a NEW id, not one of the six — a
###    comment asserting a property it did not have.
###    FIFTH recorded instance of this defect (2026-09-19 emergency stop;
###    ab63407 GCS backup; 2026-11-16 the GATING audit; 2026-11-22 eight
###    runbook stop commands; this). Now pinned against the taxonomy, so a new
###    variant fails a test until ARGUS watches it.
###
### Tests: test_gh3_naked_exposure_2026_12_07.py (25),
### test_fomc_calendar_coverage_2026_12_07.py (28),
### test_variant_gf_shadow_2026_12_07.py (22). Mutation-verified against the
### real files: GH3's cost-to-close form 1, a missing dedup 1, an unscaled
### threshold 1, alerting on a stopped side 1, a swallowed detector fault 1, a
### detector that breaks the stop path 1; dropping 2027 from the calendar 10,
### dropping the October exclusion 3, a silent missing-year 3, per-call spam 1,
### re-adding the dropped Dec-2027 meeting 3; GF drifting from G 1, GF carrying
### the acknowledgement 2, GF's one flag set wrong 1, GF dropped from the
### emergency stop 1, GF dropped from the gating audit 2.
###
### Two of my own errors, recorded because both are the file's own lesson:
###   - I updated a comment to claim the announcement list filtered
###     NO_POLICY_DECISION_DATES and did not change the return statement. The
###     comment asserted behaviour the code did not have.
###   - GH3's ``value <= 0`` guard is DEFENSIVE, NOT DECISIVE: mutation showed
###     deleting it fails nothing, because with value <= 0 the loss is -credit
###     and a short premium's credit is never negative. Both the comment and
###     the test now say so, rather than implying the guard is load-bearing.

### 2026-12-07 — variant G (undefined risk) prepared for the live paper seat:
### a two-key arming gate, its own halt criteria, and the flip/rollback pair
###
### G is the fleet's only UNDEFINED-RISK strategy (two naked shorts, no
### protective wings, no loss cap). It was hard-locked: __init__ raised
### ConfigError on any dry_run=false. That lock is replaced by a gate that
### still cannot be opened by accident, plus the two blockers that made the
### promotion unsafe. NO trading behaviour changed; G remains dry-run until an
### operator runs the flip.
###
### 1. The lock is now a TWO-KEY gate (strangle_strategy.py).
###    dry_run=false is deliberately NOT sufficient. The operator must ALSO set
###    strategy.undefined_risk_live_ack to an exact prose sentinel, and sizing
###    is capped at MAX_LIVE_CONTRACTS=1 in code. Why two keys: config_variant_*
###    .json is tracked in git and a fast-forward pull CAN overwrite it in place
###    despite skip-worktree (verified 2026-08-19), so a single-key arm is one
###    bad merge away from arming naked shorts. Both checks run BEFORE
###    super().__init__ (item 10) so an illegal construction never touches the
###    broker, and the identical gate re-runs after it in case dry_run resolves
###    differently downstream. Unparseable contracts_per_entry RAISES rather
###    than defaulting to 1 and sailing through the cap.
###
### 2. G-3 closed as a draft: docs/migration/G_HALT_CRITERIA.md (GH1-GH11),
###    derived from G's own 73 sessions / 67 traded / 113 stops, not from B.
###    The finding that matters: THREE of B's ten rows are not merely imprecise
###    for G but WRONG, and two would have halted it on day one.
###      - B's H3 (>=3 stops) fires on 20.5% of G's sessions; 4-of-4 sides
###        stopped is 9.6%. G saturates at max_entries x 2 = 4 naked sides.
###      - B's H4 (>=4 consecutive stop-days) against G's measured streak of
###        FOURTEEN sessions (2026-11-06..11-25).
###      - B's H6 ("naked short detected -> halt") is vacuous: G is naked by
###        design. Restated as GH7 (naked by an amount we did NOT place).
###    So G gets NO count-based hard halt. Its thresholds are dollar- and
###    integrity-based, and the one structural anchor is the per-side stop
###    TRIGGER (max(credit,$50) + buffer, buffer <= $250/contract) -- a trigger,
###    NOT a cap, because B's bounding wing does not exist here. Measured:
###    113 of 113 stops filled WORSE than the level that triggered them (mean
###    1.156x, worst 3.2x, and all four worst ratios call-side). GH1 is stated
###    as a RATIO to that pre-committed trigger so it does not move as the
###    sample grows -- the failure mode LIVE_HALT_CRITERIA.md §2 records for
###    "k x worst observed".
###
### 3. G-1 decided by SPLITTING it. The live seat skips FOMC announcement days;
###    the event-day data is recoverable at zero risk by a dry-run shadow with
###    the flag false (the bl/B-A control pattern). flip_g_live.sh Guard 5
###    additionally refuses to flip when the FIRST live session would be an
###    announcement day or T+1, and FAILS CLOSED if it cannot evaluate that.
###
### 4. scripts/flip_g_live.sh + flip_g_rollback.sh (were NOT BUILT).
###    This is a SWAP, not an addition: G and bl both anchor to 8 delta on the
###    one shared paper account and picked the SAME short strike on 42% of
###    shared sessions (e.g. both P 7175 on 2026-12-07). IBKR merges at
###    (conid, side) while bl reconciles on (conid, quantity), so two live seats
###    sharing a strike inflate quantity and misdirect stop closes. bl is
###    therefore demoted and restarted BEFORE G is armed, the ack is written
###    BEFORE dry_run goes false (an interrupted run must not leave a
###    live-but-unarmed config, which crash-loops under Restart=always), and the
###    live script auto-rolls-back if the unit does not come up. The rollback
###    REMOVES the ack, restoring the two-key property. Guards: broker health,
###    fresh same-ET-day smoke PASS, gate deployed, G-3 approval commit present,
###    FOMC window clear, taxonomy already swapped, account FLAT -- all failing
###    closed, and all before the first config edit. STEP 3 repoints
###    agents_config.json read_db, the one manual step every seat swap has
###    needed.
###
### Tests: tests/test_g_live_arming_gate_2026_12_07.py (44) +
### tests/test_flip_g_scripts_2026_12_07.py (28). Mutation-verified against the
### REAL files: a truthy-ack gate fails 10, no sizing cap 4, the gate moved
### after super() 1, the post-super re-check dropped 1, unparseable contracts
### read as 1 -> 4, and RESTORING the original hard lock fails 19 (so the suite
### pins that the gate can open, not only that it closes). On the scripts:
### reversed demotion order fails 5, ack-written-last 1, a hardcoded sentinel 1,
### a rollback that keeps the ack 1, and each fail-OPEN guard 1.
###
### An EXISTING gate caught this work and was right to:
### test_runbook_names_the_live_seat_2026_11_22 forbids a `systemctl stop`
### command naming a non-live variant, and RB-11's "stop hydra_variant_g"
### tripped it. Rather than loosen the gate, the exemption is HEADING-SCOPED --
### a section explicitly ABOUT a variant may stop that variant -- which is
### narrow enough that it would NOT have excused the original 2026-11-22
### defect, whose eight commands sat under GENERAL-fault headings
### ("All orders timing out", "Session stolen by another client"). That
### property has its own control, and the file goes 8 -> 10 tests.
###
### One of my own assertions was passing vacuously and mutation caught it: the
### "FOMC guard fails closed" test asserted "ABORT" appeared anywhere in the
### guard SEGMENT, which stayed true against a warn-and-continue mutant because
### the OTHER branch's ABORT kept the substring present. It now parses the
### specific ERR branch and asserts it exits. A substring search over a region
### containing several branches cannot test any one of them.

### 2026-12-05 — three self-reporting defects: a false alarm, a daily false
### notification, and an ERROR line that asserted the opposite of what the
### module knows

None of the three touched trading, orders or money. All three degraded the one
thing an operator needs from this system when something is actually wrong: the
ability to tell a real fault from a routine one. That is the failure mode this
file has recorded more often than any other.

**1. `LEG-FATE MISMATCH` was crying wolf while insisting it could not be.**

The alarm fired at ERROR on exactly two days — 2026-11-30 and 2026-12-04 — and
its own text said *"a non-empty set here is a real booking error, not noise."*
It was noise both times.

A FAILED entry attempt buys legs and unwinds them, so IBKR realizes P&L at
those conids. But a failed attempt never becomes a `trade_entries` row, so
`_classify_legs_vs_expiry` cannot see it at all and classifies the strike
purely from the SURVIVING entry that happens to share it. A surviving short
that ran to cash settlement is one-directional, hence `expired` — and the key
then turns up in IBKR's realized set anyway:

    2026-11-30  1 failed attempt (failed at leg 2, Long Put 7305)
                -> flagged exactly [('P', 7305.0)]
    2026-12-04  2 failed attempts, call legs at 7335 / 7340 / 7345
                -> flagged exactly those three

One failure one key, two failures three keys, both days a strike-for-strike
match. **The TOTALS were never wrong** — that money is in
`unattributed_overlay_pnl` and the DECOMPOSED line directly above already names
the orphan legs. Only the FATE inference was unsound.

The alarm is now **split in two, because the two directions are not equally
confounded**:

  * `LEG-FATE MISMATCH (TRADED-NOT-REALIZED)` — ERROR, unconditionally. An
    unwound attempt can only ADD a realization to IBKR's set, never remove
    one, so this direction cannot be caused by one.
  * `LEG-FATE MISMATCH (EXPIRED-BUT-REALIZED)` — ERROR when
    `entries_failed == 0` (the confound is absent, so the strong claim holds
    and the 16/16 prediction of 2026-11-13 still applies), and
    `LEG-FATE UNRELIABLE` at WARNING when it is not.

⚠️ **Downgraded, never suppressed, and the WARNING says so in those words.**
The legs of a failed attempt are recorded in NO table — there is only the
`entries_failed` COUNT (schema v21) — so their strikes cannot be SUBTRACTED
from the set. Suppressing the line would blind the only broker-sourced check of
the 2026-10-14 family (-$12,710 of phantom record from OTM expiries booked ITM
off a day-stale SPX). A per-leg record of failed attempts would let this be
decided rather than qualified; that is a schema change and was deliberately not
bundled in here.

**2. The morning re-auth alert notified on the FIRST failed probe.**

`main.py`'s broker-outage latch is edge-triggered, so it alerted the moment one
`ensure_connected()` probe failed. The brokerage session does not survive
IBKR's ~01:00 ET reset, so the 09:30 probe routinely catches `calypso-broker`
mid-recovery. Measured on the live seat over 19 occurrences
(2026-10-12 .. 2026-12-04):

    18 of 19 lasted 20-46 SECONDS   -- one 20s re-check, then recovered
     1 of 19 (2026-11-13) lasted    -- 09:30:18 -> 11:16:20, i.e. 6,362s
                                       and was genuinely actionable

So the alert was notifying a routine self-healing blip on 18 of 19 days, and at
the moment it fired it could not distinguish those from the one that mattered.

Now `BROKER_OUTAGE_ALERT_AFTER_S = 120`: the notification waits for the outage
to PERSIST. 120s sits 2.6x above the worst benign episode and 53x below the
real one, so the separation is measured rather than guessed, and it is >= two
20s re-checks so a single slow probe cannot trip it.

⚠️ **The WARNING log line still fires immediately** — it is free, it is what
makes a 20s blip visible at all, and the nightly audit greps for it. Only the
notification waits. A 2-minute delay costs nothing here: this alert is LOW and
informational by construction (the bot does not exit and cannot repair the
session), and the actionable alert is the BROKER's own HIGH, which it raises
only after >=2 failed re-auth cycles.

Applied at the LATCH, which the morning gate and the intraday re-check SHARE,
so the two cannot drift apart — the mistake recorded on 2026-10-28 when H's
blocker was fixed as an instance instead of a class and E then hit it too.

**3. `send_alert` reported a probable SUCCESS as a failure, at ERROR, and
leaked the operator's email doing it.**

The publish-exhaustion branch logged
`ERROR "Failed to publish alert to Pub/Sub: TimeoutError"` — while the
ALERT-DUP analysis fifty lines above it, added 2026-11-11, establishes the
opposite: a `concurrent.futures.TimeoutError` means OUR WAIT expired. The
publish is still in flight, the library is still retrying internally, and the
future can be neither cancelled nor re-queried, so the message was most likely
accepted and delivered.

That is not a hypothetical. LOW/MEDIUM get `max_attempts = 1`, i.e. a SINGLE
5s wait, which the first publish of a process routinely exceeds while the gRPC
channel, DNS and auth token warm up. Measured fleet-wide: **54 exhaustions,
every one a TimeoutError on a LOW or MEDIUM alert** (40 `bl` LOW, 12 `b` LOW,
2 MEDIUM) and **none on a CRITICAL or HIGH**. Fourteen were one alert — the
09:30 morning re-auth gate, i.e. the first publish of each trading day.

So the most likely reading of that line was *"an alert that was delivered,
reported as lost"*, at ERROR, in the exact log line an operator would grep to
find a REAL delivery failure. Third instance of this repo's own
"log lines must DERIVE, not assert" finding.

  * a wait timeout now logs WARNING `Pub/Sub publish UNCONFIRMED`, states that
    a duplicate is possible and a silent loss is not established, and
    dead-letters with reason `unconfirmed: ...`
  * a genuine publish exception keeps ERROR and now says the alert did NOT
    reach Pub/Sub
  * the local content dump is **redacted** (`_redact_contact_details`): that
    line wrote the operator's email address and phone field into a rotating log
    54 times. The channel BOOLEANS are kept — "was email even requested?" is
    the diagnostic part and is not personal data — and the dead-letter file
    still holds the complete payload, because it is the forensic record. The
    redactor fails CLOSED: if the copy raises it emits nothing rather than
    risking the raw payload.

ℹ️ **The CRITICAL/HIGH Telegram bypass is deliberately UNCHANGED on the
timeout path.** After a wait timeout the original publish is uncancellable, so
a bypass send CAN duplicate a CRITICAL — the 2026-11-11 family. We send anyway:
a duplicate CRITICAL is an annoyance, a LOST one can be a naked position nobody
is told about, and unlike the retry this is a DIFFERENT channel, so it adds
real delivery assurance instead of a second copy on the same one. No CRITICAL
or HIGH has ever reached that branch. The bypass message now says when
delivery was unconfirmed, so an unavoidable duplicate is explicable rather than
looking like a new defect.

**Tests.** `tests/test_selfreport_honesty_2026_12_05.py` (35 tests). Every
group carries a mutation control, and all six reverts were verified against the
real production code: the single-ERROR LEG-FATE fails 8, alerting on the first
probe fails 2, the asserted publish failure fails 5, dropping only the
redaction fails 1, dropping the bypass flag fails 2, and a fail-OPEN redactor
fails 1.

🔑 **Two of my own assertions were passing vacuously and the controls caught
both.** `ast.dump` output does not contain the source text `paused=True` (a
keyword renders as `keyword(arg='paused', value=Constant(value=True))`) nor
`time.monotonic` (it renders as `Attribute(value=Name(id='time'),
attr='monotonic')`), so two structural tests had silently matched NOTHING. Both
now read values through the AST, and each carries an explicit
"the selector matched >= N sites" guard, because a selector that quietly
matches zero is indistinguishable from a passing test.

⚠️ `tests/test_session_alert_wording_2026_10_22.py`'s call-site tests were
**rewritten structurally** rather than patched. They found the alert call with a
regex and then required the string "NOT exiting" within 1,400 characters AFTER
it — measuring text proximity and ORDER, neither of which is the property. That
broke here (the alert now sits below the log line) and had already broken once
on 2026-10-24 when a comment was inserted; in both cases the code was correct
and the measurement was not. Worse, a non-matching regex made its sibling
"at least two such sites exist" guard vacuous. The property is now read off the
AST — inside `if _is_broker_mode:` every call passes `paused=True`, outside it
none does — which also expresses the complement the old test could not. Verified
still to catch the original 2026-10-21 defect by reintroducing it.


### 2026-11-23 (second same-day change) — ARGUS could never persist its dedup state

**Found by my own deploy, which is the only reason it surfaced.** A 9-way fleet
restart at 22:57 ET made ARGUS fail for one 15-minute cycle (it polls the bot
process and caught the fleet mid-restart; it passed again immediately after, and
the three runs before it were PASS). That single failure was the first time in
the journal's retention window that ARGUS had tried to WRITE anything — and the
write failed:

    Could not persist ARGUS alert state: [Errno 30] Read-only file system:
    '/opt/calypso/data/argus_alert_state.json.tmp'

`services/argus/notify.py` wrote its alert-dedup state into `data/`.
`deploy/argus.service` runs `ProtectSystem=strict` with
**`ReadOnlyPaths=/opt/calypso/data`** and `ReadWritePaths=/opt/calypso/intel/argus`.
So every write had always failed, was swallowed by the deliberately fail-open
handler, and **`argus_alert_state.json` had never existed on the VM.**

**What it cost.** `ARGUS_DEDUP_WINDOW_S = 3600` promises "re-ping a persistent
failure at most once/hour". With nothing persisted, `_recently_alerted()` always
returns False, so a SUSTAINED health failure alerts on **every timer tick — 96
alerts/day where 24 was intended.** Latent, because it needs a failure lasting
more than one cycle to show.

**The fix moves the file to the directory the unit already grants** rather than
adding `data/` to `ReadWritePaths`. A health checker has no business with write
access to the trading data directory, and that `ReadOnlyPaths` entry is
deliberate — the lazy fix would have traded a dedup bug for a sandbox hole.

Pinned by `tests/test_argus_state_is_writable_2026_11_23.py` (7 tests). The test
**derives the answer from the unit file** — it parses `argus.service` and asserts
the state path falls under a granted `ReadWritePaths=` and not under a
`ReadOnlyPaths=`. Hard-coding "intel/argus" would re-break the moment either
side moved, which IS the bug: the code and the sandbox disagreed and nothing
compared them. One test explicitly rejects the widen-the-sandbox fix. 5
mutations verified.

⚠️ **My own slip, recorded because the mutation pass caught it and review did
not:** the edit inserted the new `os.makedirs(...)` line TWICE, adjacently.
Functionally harmless (it is idempotent) but it meant mutation R3 deleted one
copy and left the other, so "drop the makedirs" passed and looked like a test
gap rather than a duplicated line. Deduped; R3 then failed correctly.

ℹ️ The ARGUS failure itself needs no fix — it was my restart, and a HIGH
`Health Check Failed` alert went out at 22:58 ET as a result. That alert is
correct behaviour reporting a real (if self-inflicted) condition.


### 2026-11-23 — two telemetry lines reported the wrong number

Both found in Monday's logs during an end-of-day review. Same family: the
NUMBERS came from the wrong variable, so each line was internally impossible and
a reader acting on it would have acted wrongly. Neither changed a trading
decision; both changed what an operator would have believed.

**1. MONITOR-STARVED counted exposure AFTER the blocking call.**
`main.py` timed `run_strategy_check()` and, on a long block, read
`daily_state.active_entries` to report how many entries were at risk — reading
it *afterwards*. So a block that WAS the placement of the day's first entry
reported "1 open entry" for a window in which the book was flat, then took the
`> 0` branch and escalated to a WARNING plus a `MONITOR_STARVED` safety event,
while the else-branch three lines below correctly says a flat book "carries no
stop risk".

Measured on the live seat 2026-11-23: three events, 161s / 185s / 246s. The
246s block ran **13:44:58 → 13:49:04** and e#1 filled at **13:49:02**, so the
position existed for **2 of 246 seconds** and nothing was left unmonitored. The
other two had 2 and 3 entries genuinely open, with 5 and 4 ENTRY-CHECKPOINT stop
checks inside them. **All three rendered identically**, so the false alarm was
indistinguishable from the real ones — which is the whole cost.

Exposure is now sampled BEFORE the call. An entry born mid-block is reported
separately (`+N opened during it, not exposed for most of the window`) rather
than ignored: the checkpoint cannot protect a position that does not exist yet,
so counting it as exposed overstates the risk, while hiding it would understate
what the block did.

**2. The GEX cap warning mixed CONTRACTS with STRIKES.**
`brandon/strategy.py` printed `contributed` — `len(profile.strikes)`, a STRIKE
count — into a slot labelled "hydrated", beside `candidates_found` and the cap,
which are CONTRACT counts:

    "286 candidates found, only 144 hydrated (cap=250)"

Impossible on its face: **144 is below the cap**, so the cap cannot be what
limited it. At ~2 contracts per strike, 144 strikes is ~288 contracts —
essentially the whole candidate set — so a **12.6% exclusion (36 of 286) read as
a ~50% hydration collapse.**

🔴 This is the SAME units defect the comment above `not_hydrated` records fixing
on **2026-09-11**, repeated in the adjacent block ~40 lines later. That comment
even states the rule it broke: *"A chain carries ~2 contracts per strike, so the
two counts are never directly comparable."*

**Both were extracted into named functions** — `main.monitor_starved_report` and
`brandon.strategy.gex_cap_binding_message` — because inline in a loop the only
available assertion was a source grep, and **a grep cannot tell whether the
right VARIABLE reached the right SLOT**, which is the entire defect. The wiring
tests parse the call sites with `ast` and assert the actual arguments, so
passing the strike count as `hydrated_contracts` is now a test failure.

Pinned by `tests/test_monitor_starved_and_gex_units_2026_11_23.py` (22 tests);
10 mutations verified. ⚠️ One of those mutations found a flaw in the TEST: a bare
`"0 were EXCLUDED" in msg` is satisfied by `"-150 were EXCLUDED"`, because the
0 of 150 substring-matches — so removing the `max(0, …)` floor passed until the
assertion was anchored on the preceding `"so "`.

**Deliberately NOT changed, and reported instead:** the cap VALUE itself
(`strategy.brandon.gex.max_contracts_to_hydrate` = 250) against ~287 qualifying
candidates. 36 real near-the-money contracts are genuinely excluded from every
refresh, and the alert text even suggests raising it — but that is a THRESHOLD,
i.e. a tune, and the 2026-09-27 config freeze governs it. Raising it also
increases Polygon load and rate-gate pressure. Measured and written up for the
operator; not moved overnight on one day's logs.

🔴 **The extraction broke SEVEN pre-existing tests, and that is the most
useful thing in this entry.** `tests/test_monitor_starved_2026_10_22.py`
asserted on main.py's inline SOURCE TEXT — `"if _open > 0:" in tail`,
`"{_cover}" in tail`, `"{_iter_elapsed:.0f}s" in tail`. Moving the identical
logic into a function broke all seven while every invariant they existed to
protect still held.

And they could never have caught the defect: the text was exactly as they
demanded, and the NUMBER in it was wrong. A test that pins the spelling of a log
line cannot see that the wrong variable is being spelled.

They are now behavioural assertions against `monitor_starved_report`, keeping
their original names and intent, plus two new ones the conversion made possible
(an unreadable book must not escalate, and the message must VARY with checkpoint
coverage rather than merely contain a placeholder). The timer-bracketing test
became an ordering check instead of a regex, because bookkeeping lines
legitimately sit inside the bracket and a brittle pattern over them is what made
it fail a behaviour-preserving change. All 10 mutations still fail against both
files, so the gate was strengthened rather than loosened.

**Also added:** `scripts/sample_rate_gate_rth.py` plus a one-shot
`rate-gate-sample.timer`, to close §A-oct's last open item. `/health`'s
`rate_gate` counters are cumulative since broker start, so the only way to get
an RTH rate is to difference two reads a known interval apart — which requires
being alive during RTH. The timer uses a **single absolute date** rather than a
recurring expression: an earlier draft paired `Tue..Fri` with
`ExecStartPost=-systemctl disable` to self-remove, which could not have worked
(the service runs as `calypso`; `disable` needs root), so the `-` would have
swallowed a permission error every run while the unit claimed to be one-shot.
A unit file can assert something false just as easily as a log line can.


### 2026-11-21 — the iOS widget had been frozen since the last dashboard restart

**What was wrong.** Six dashboard call sites read state/metrics as

    reader.get_cached() or reader.read_latest()

`get_cached()` returns the reader's `_last_data` "without touching disk", and at
these sites `read_latest()` was the only thing that ever filled it. So the FIRST
request read the file and every request after it was served that same snapshot —
the `or` arm became unreachable. The readers are module-level singletons keyed on
the resolved path, so this persisted for the life of the process.

`read_if_changed()` — the one method that re-reads on an mtime change — is called
in exactly one file, `ws/broadcaster.py`, on the broadcaster's own readers.
Nothing refreshed the readers behind `routers/widget.py` or `routers/hydra.py`.

**Found** while sweeping the fleet: `/api/health` reported `state_date:
2026-11-17` on 2026-11-21 while every state file on disk read 2026-11-21.

**What it cost.** `/api/widget` is the ONLY data source the Scriptable widget
has, so the phone widget served whatever was true at its first poll after each
dashboard restart — a plausible P&L, no error, no staleness marker. The
dashboard had been up since 2026-11-16, so it had been 5 days. `/api/hydra/state`
and `/api/hydra/summary` carried the same defect (landed 2026-09-17) but the
React app does not poll them. `/api/hydra/entries` is reached only with an
explicit `date_str`, which takes the DB path, so it was never affected. Nothing
about the trading record is touched — the dashboard is read-only and the state
files themselves were always correct.

**Two distinct causes, which is why it hid.** The router readers were never
refreshed at all (since 2026-07-22). `/api/health` read the BROADCASTER's cache,
which WAS refreshed until the 2026-11-16 idle-gating change stopped the poll
loops from reading with no client connected — so health went stale that day,
and that newer symptom is what exposed the older defect behind it.

**The fix.** One named method, `current()`, on both readers: refresh when mtime
moved, else serve the cache. Every "give me the file as it is now" site uses it.
Freshness costs a `stat()` (0.003 ms) unchanged, or a 1.7 KB read + parse
(0.046 ms) changed — measured on the live seat, so there was nothing to trade
away.

⚠️ **`read_if_changed` is CONSUMING** — it advances the mtime memo, so whoever
calls it observes the change and the next caller does not. `/api/health` and
`LiveStateProvider` had been handed the broadcaster's OWN reader; calling
`current()` on that instance from a request handler would swallow the change
`_poll_state` waits on and silence the WebSocket round that should have pushed
it. Both now hold their own reader over the same path.
`test_the_broadcaster_signal_is_not_stolen` is the pin, and its CONTROL proves a
shared reader really does steal the signal.

`/api/health` also now returns `state_file_age_seconds`. A date alone cannot
distinguish "tracking" from "frozen on a plausible date" — which is exactly how
this survived, including past the Gate 6 check in `LIVE_READINESS_CHECKLIST.md`
that reads this endpoint and whose literal assertion still passed.

Pinned by `tests/test_dashboard_stale_reader_2026_11_21.py` (22 tests);
10 mutations verified, including both race reintroductions.


### 2026-11-21 — the last two `monotonic() - 0.0` throttles

Closes the two sites reported on 2026-11-20. `time.monotonic()` is seconds since
BOOT, so a throttle defaulting to `0.0` compares against machine uptime: on a
freshly-booted host `now - 0.0` falls inside any short window and the guard
reports "done recently" for something that has never run, swallowing the FIRST
occurrence. On this VM (~256 days up, monotonic ≈ 22,000,000) the same code
always fires, which is why only a fresh CI container could expose it.

* `base_strategy._entry_checkpoint` — the safety-adjacent one. It runs a stop
  check at each quiescent rung of entry placement, cutting a blind window from
  78% of a stop's 54-second warning time to 24% (2026-10-25). Skipping the first
  checkpoint of a process meant a bot restarted into a moving market had no
  checkpoint protection for its first 15 seconds of placement — the exact
  scenario the mechanism exists for.
* `strategy._alert_rate_penalty` — swallowed the first HIGH operator alert for an
  IBKR 429 penalty box when the process started within 120s of a boot, i.e.
  during a restart storm, which is when a 429 is most likely.

Fix: a `None` sentinel — "never happened" must not be representable as a
timestamp, because every timestamp is a real point on the monotonic clock.
Pinned by `tests/test_monotonic_uptime_throttles_2026_11_21.py` (16 tests),
including a scan asserting no `_last_*` throttle defaults to a number again.
4 mutations verified, both reverts AND both over-corrections (removing the
throttle entirely fails too, so the fix cannot become a no-op).


### 2026-11-20 (second same-day change) — "SPX quote is DELAYED" about a SPY quote, 9,114 times

**What was wrong.** `MarketData.update_spx` / `update_vix` are SPX-shaped NAMES
on a parameterized fleet. Variants **E and H both run `underlying_symbol:
"SPY"`** (`sec_type: "STK"`) and call the same `update_spx`, so every freshness
warning they emitted named the wrong instrument:

| session | E | H |
|---|---|---|
| 2026-11-16 | 855 | 580 |
| 2026-11-17 | 1,692 | 1,044 |
| 2026-11-18 | 1,739 | 1,088 |
| 2026-11-19 | 1,299 | 817 |
| **total** | **5,585** | **3,529** |

**A/B/C/bl emitted ZERO**, which is the control that makes it a mechanism and
not a coincidence: the live seat trades SPX and its quotes are real-time.

**The lag itself is real and already understood** — this account holds the index
real-time subscription but not a US-equity one, so SPY returns `DP` by design
(CLAUDE.md Troubleshooting "Cause 2"). Only the SYMBOL was wrong, which is the
worse half: an operator grepping for a delayed SPX feed would find 9,114 hits
belonging to two dry-run variants trading a different instrument. Same class as
the 2026-10-07 "log lines must DERIVE, not assert" finding.

**Second defect in the same line: no dedup.** The `Z/Y/N` branch twenty lines
above has a 5-minute rate limit whose own comment says *"this would otherwise
flood every ~10s tick"*. The `D` branch had none — and unlike `Z/Y/N` it does
NOT `return`, because a permanently-delayed feed is a steady state here rather
than an incident. So it logged on every tick for the whole session: **25% of E's
entire log output and 23% of H's.** The comment was right one branch up and
nobody had looked one branch down.

**FIX.** Both labels now come from `MarketData.underlying_symbol` /
`volatility_symbol`, new dataclass fields defaulting to the SPX/VIX literals the
call sites used to hardcode (so a MarketData built without them logs exactly as
before). `MEICStrategy.__init__` passes the configured values in — it runs
`_load_instrument_params()` at line ~1390, well before it constructs MarketData
at ~1490, so the labels are known at construction and nothing mutates them
later. Both `D` branches gained the same 5-minute dedup, and the surviving line
DISCLOSES the suppression.

🔴 **THE FIRST VERSION OF THIS FIX DID NOTHING, and the lesson is the one worth
keeping.** It read `getattr(self, "underlying_symbol", None)` inside the
helper — but `update_spx` is a **MarketData** method and MarketData has no such
field, so it silently took the `"SPX"` default on every variant. It parsed, it
looked right, it was reviewed, and it changed not one log line. **The tests
caught it, review did not** — and only the tests that drove the REAL constructor
could, which is why a wiring test now exists alongside the isolated ones.

**CONTROL FLOW DELIBERATELY UNCHANGED.** On a `D` flag the price is still
accepted and the freshness clock still advances; only the log is rate-limited. A
test pins that 50 suppressed ticks still produce 50 `price_history` entries and
an advanced `last_spx_update`, because suppressing a warning must never become
suppressing the data it describes — that would make DATA-001 trip on a feed that
was working. A paired test pins that `Z/Y/N` still refuses the price, proving the
edit did not blur the two branches together.

**Tests:** `tests/test_delayed_quote_label_2026_11_20.py` — 27 across 4 groups
(label, flood, wiring, capture robustness), each with a control reproducing the
original defect. **Nine mutations verified to fail them**, including `__init__`
ceasing to forward the labels (the bug that shipped), the dedup swallowing the
price, and each of the three lines that make the log capture robust.

🔴 **CI WENT RED THREE TIMES while the full local suite passed (6,666, then
6,674, then 6,673). The cause was a REAL BUG IN THIS DEDUP, and all three of my
diagnoses were wrong.**

**The bug: `time.monotonic()` is seconds since BOOT, and `0.0` is not "never".**
The throttle read `monotonic() - getattr(self, attr, 0.0) >= 300`, so on a
freshly-started host that subtraction is the machine's **UPTIME**: under 300 it
compares as "warned recently" and the FIRST warning is silently swallowed — the
one that matters most, a bot coming up against a bad feed.

This laptop had **23 days** of uptime (`monotonic` = 1,989,553) so it always
fired; a GitHub runner has seconds. **Reproduced exactly**: pinning
`monotonic()` to 150.0 against the pre-fix tree gives **19 failed / 7 passed**,
which is CI's number to the test, and the same tree at this laptop's uptime
gives 26 passed.

🔴 **The evidence was in the first CI log and I walked past it.**
`test_it_logs_again_after_the_window` failed with `AttributeError: 'MarketData'
object has no attribute '_last_spx_delayed_warn_at'` — the timestamp was never
even SET, which can only mean the branch never ran. Instead of following that,
I spent three pushes on the log-capture mechanism:

| attempt | theory | verdict |
|---|---|---|
| 1 | `LoggerService` clears root handlers, blinding `caplog` | **WRONG** — pytest re-installs its handler per phase; the pre-fix file passes 19/19 under that condition |
| 2 | the module logger's level / `disabled` / a `Filter` | **WRONG** — an attached handler would have seen the record |
| 3 | the logging framework is unmeasurable here; swap the logger | **UNNECESSARY** — the capture was never broken |

Attempt 3's logger-swap fixture is KEPT, because it is strictly more hermetic
and the fresh-boot tests need deterministic capture. But it fixed nothing: the
product code was swallowing the warning, exactly as the tests reported.

**FIX: `None` means never-warned, at all FOUR freshness sites.** Two were mine;
**the `Z/Y/N` branches PREDATE today and carried the identical flaw** — the
branch mine was modelled on, which is how it was inherited. So a bot restarted
into a frozen or unsubscribed feed stayed silent about it for five minutes,
and had done all along. Mutation-verified per site (reverting any one fails
1–3 tests), and the whole file passes with `monotonic()` pinned to 150.0.

⚠️ **TWO MORE SITES CARRY THIS EXACT DEFECT AND ARE DELIBERATELY NOT TOUCHED
HERE** — both pre-existing, both reported rather than changed mid-session:

* `base_strategy.py:~3344` `_last_entry_checkpoint_at` — the ENTRY-CHECKPOINT
  stop-check throttle. On a fresh boot the first checkpoint is SKIPPED, so the
  blind-window protection added 2026-10-25 is absent for its first interval.
  Safety-adjacent, so it wants its own change and its own tests.
* `strategy.py:~5344` `_last_rate_penalty_alert_at` — a HIGH operator alert on
  IBKR rate-penalty. On a fresh boot the first one inside 120s is swallowed.

Both are harmless on the production VM, whose uptime is enormous — which is
precisely why neither would ever surface there, and why this one needed a CI
runner to find.

🔑 **Three lessons, all paid for.** (1) `monotonic() - 0.0` is UPTIME, never
"long ago"; a never-happened sentinel must be `None`. (2) When a test reports
an attribute was never set, the branch never ran — follow that before
theorising about anything downstream. (3) A green local suite is not evidence
about CI, and when the difference is environmental, the environment may be
telling you about a real bug rather than hiding one.

ℹ️ **Deployed to E and H only.** They account for 9,114 of 9,114 occurrences;
A/B/C/bl/D/F/G emit none, so restarting them mid-session for a cosmetic log
change would be pure risk for no benefit. They pick it up on their next restart.


### 2026-11-20 — a day on which EVERY entry attempt failed was recorded as a quiet day

**What was wrong.** Five days since `bl`'s 2026-10-09 epoch — 10-27, 11-02,
11-04, 11-06 and 11-10 — carry real P&L and real commission with
`entries_placed=0`, `entries_stopped=0`, zero `trade_entries` rows and zero
`trade_stops` rows. The recorded shape is byte-for-byte that of a day the
strategy chose to sit out.

**Nothing was lost and no identity was broken.** The money was always booked:
a failed attempt's round-trip price P&L goes to `unattributed_overlay_pnl`
(ORDER-010) and its fees to `commission`, and the I5 audit *correctly* treats a
day whose whole gross IS that residue as reconciled rather than as missing
per-entry detail. The totals were right the whole time. What no column held was
**the fact that it happened**.

**Measured on the live seat over its epoch** (from its own rotated logs plus
`daily_summaries`):

| | |
|---|---|
| failed attempts | **43** across 14 days |
| cost | **-$3,954.80** (price P&L -$2,515.00 + commission $1,439.80) |
| epoch total for comparison | -$5,882.75 |
| share of the recorded loss | **67%**, from entries that never became positions |

By leg: **22 at leg 3 (short call), 14 at leg 4 (short put)**, 5 at leg 1, 2 at
leg 2. The protective longs are bought first *by design* (the alternative
leaves a naked short), so 84% of failures leave the bot holding the two legs it
paid for and selling them back into the same spread. **That ordering is not a
defect and was NOT changed** — flipping it would trade a known cost for an
unbounded one. Its cost was simply invisible.

$3,434 of the total was the 2026-11-02 to 11-11 **OPRA option-feed lapse**,
already diagnosed and fixed. That is the argument for this change rather than a
mitigation of it: that incident took five sessions to find, and its own
post-mortem concluded *"a blocked bot and an idle bot look identical on the
dashboard"*. At the summary level they still did.

**FIX — `daily_summaries.entries_failed` (schema v21).**

* Counted at `base_strategy._execute_entry`'s except handler, the single site
  that detects a failed attempt, and incremented **before** the naked-short
  check and the unwind — the whole value of the counter is that it is recorded
  even when the handling that follows goes wrong.
* **A COUNT, not just the dollars**, because the dollars can legitimately be
  $0.00: both 2026-10-12 and 2026-10-21 failed an attempt for exactly nothing
  (leg 1, nothing filled). The money channel therefore cannot be read as a
  presence flag, which is why five years of looking at it would never have
  shown this.
* `getattr` + `try/except`, never a bare `+=`. Same lesson as the 2026-09-10
  Brandon accumulator: an attribute access added to a handler that must not
  raise is not a small change. A control test drives a `__slots__` state object
  through the real handler and asserts the unwind still runs.
* **Persisted with the dollars it accompanies**, in the same save/restore. A
  restart that preserved the amount but reset the count would write a summary
  asserting money was lost on zero failed attempts — the exact contradiction
  the column exists to rule out.
* **Nullable INTEGER, not `NOT NULL DEFAULT 0`.** A historical row genuinely
  does not know its failure count, and 0 would assert it was clean. NULL says
  "not recorded"; 0 says "recorded, and there were none". The five known days
  predate the column and must keep saying so.
* `audit_fleet_correctness` no longer hits a silent `continue` on these days:
  it emits one aggregated **non-gating NOTE** per variant naming the days, the
  total and the attempt count. Non-gating is deliberate — the day reconciles,
  and turning a reconciled day red would make the gate that guards real money
  cry wolf. A separate test pins that a gross which does NOT equal its residue
  is **still I5**, so the note cannot swallow a real break.

**Tests:** `tests/test_failed_entry_visibility_2026_11_20.py` — 28 tests across
6 groups, every group carrying a control that reintroduces the original defect.
**Ten mutations verified to fail them**, including the two that matter most:
reverting the audit to its silent `continue` (3 failures) and letting the NOTE
swallow a real mismatch (1 failure). The payload test drives the REAL
`_record_daily_summary_to_db` and asserts the recorder was reached, so it
cannot pass by mocking the body away.

**NOT done, deliberately:** HOMER's own `insert_daily_summary` does not write
the new column. It is `INSERT OR IGNORE` and the bot writes first, so HOMER's
row only ever lands when the bot crashed before settlement — in which case the
count is unknown and NULL is the correct value. Backfilling the five known days
from the rotated logs was also not done: the logs rotate, the amounts are
already right, and a hand-written count is indistinguishable from a recorded
one once it is in the column.


### 2026-11-16 — a str `alert_type` did not bypass the gate, it LOST the alert

**What was wrong.** `scripts/audit_telemetry_health.py` passed
`alert_type="data_quality"` — the STRING — where `AlertService.send_alert`
expects the `AlertType` enum. Every gate downstream reads `alert_type.value` or
tests membership in a set of enum members, so the string raised
`AttributeError` inside the anti-spam gate, which fails open and logged:

    Alert gate error (failing open, alert sent): AttributeError:
    'str' object has no attribute 'value'

**That log line was false, and believing it is what hid the bug for a day.** The
gate did fail open — but the send then reached the Pub/Sub payload build, hit
`.value` on the same string, and **raised again, out of `send_alert` entirely**.
Verified against the pre-fix code: `RAISED: AttributeError`, nothing published.
The script catches that into `(alert failed, non-fatal: ...)` printed to a
`oneshot` systemd unit's output, which nobody reads. So the finding is not
"alerts daily without dedup" — it is that **this check's `--alert` had never
delivered a single alert**.

**Three fixes, because any one alone leaves the class open.**

1. The call site passes `AlertType.DATA_QUALITY` (the member already existed,
   with the exact matching value).
2. **`send_alert` normalises a str AT THE BOUNDARY** — by value, then by member
   name, else the new terminal fallback `AlertType.UNCLASSIFIED`. Fixing only
   the call site would leave the next one free to do the same thing silently,
   and no test could see it; the gate is a chokepoint, so the normalisation
   belongs there. The `UNCLASSIFIED` member exists so an unknown type is still
   DELIVERED (and still gated) rather than lost — losing the message is the one
   outcome an alerting path must never have.
3. The gate's error log now **derives** instead of asserting: "gate SKIPPED for
   this alert (no dedup/rate limit applied); delivery continues below". It
   cannot know that the alert was sent — the send happens afterwards and had its
   own way of dying. Same defect class as the 2026-10-07 "log lines must derive,
   not assert" finding, this time in a line that actively misdirected the
   investigation into it.

**Scope.** The GATING sibling `audit_fleet_correctness` passes the enum and was
never affected; only the non-gating telemetry check was silent. No strategy code
path passes a string (checked repo-wide: the only other hit was a docstring
example).

**Tests.** `tests/test_alert_type_coercion_2026_11_16.py` — 12 tests, with
controls that reproduce BOTH failures: `_alert_fingerprint` raising on a str
(the gate's) and `.value` being unavailable on a str (the publish path's). The
decisive pin is that 20 identical alerts sent with the STRING now collapse to
one, exactly as the enum does.

### 2026-11-15 — a failed alert delivery is now retried instead of dropped

**What was wrong.** `cloud_functions/alert_processor/main.py:process_alert`
wrapped its whole body in `except Exception` and returned normally on EVERY
input. functions_framework therefore always answered the Pub/Sub push 2xx,
Pub/Sub acked, and `deliveryAttempt` never left 1 — so the subscription's retry
policy (10s–600s backoff) and its `maxDeliveryAttempts=50` dead-letter policy
**could never engage on an application failure.** An alert lost to a Telegram or
Gmail outage was dropped with nothing but a log line, both before and after the
2026-10-07 DLQ wiring. So CLAUDE.md's "a persistently-failing alert retried for
the 24h retention window" was wrong about the retried half: it was acked on
attempt 1.

**Measured, not inferred.** One alert published with Gmail forced to reject the
recipient (`553 5.1.3`): exactly ONE invocation, no retry at the 10s minimum
backoff nor in the 150s after, DLQ still empty.

**The fix is deliberately narrow — only TOTAL failure raises.** A blanket
re-raise would be a duplicate-alert bug: the handler delivers Telegram and email
in one invocation with no per-channel state, so if Telegram succeeded and email
failed, the retry would redeliver the whole message and send Telegram AGAIN —
the duplicate-notification defect of 2026-11-11. Raising only when every
*requested* channel failed means there is nothing to duplicate. `results` holds
`None` for a channel never requested, so filtering `None` is what makes the
predicate "all REQUESTED" rather than "all". Email is CRITICAL-only, so most
alerts are Telegram-only and for those "all failed" simply *is* "Telegram
failed" — full retry coverage for the common case.

**The raise sits OUTSIDE the try/except, and that placement is load-bearing.**
Inside it, the catch-all would swallow it and ack — the very defect being fixed.
`tests/test_alert_delivery_retry_2026_11_15.py::test_raise_is_outside_the_try`
pins the position, backed by behavioural `pytest.raises` tests so it is not a
blind grep; mutation M2 (raise moved inside) is caught.

**Non-retriable inputs still do NOT raise** — empty message, bad JSON, and
unexpected internal errors return as before, because a retry cannot fix
malformed data (and per GCP's own guidance a non-retriable failure should return
without throwing).

**Also added:** a `logger.warning` when email is requested but no recipient is
configured. That state was previously invisible — no attempt, no log,
`results["email"]` left `None` — so a CRITICAL asking for email and silently not
getting one left no trace.

**Retry alone would only move the silence later**, because the DLQ is forensic
and nobody watches it. So the companion half is a log-based alert policy
(`deploy/monitoring/`) — the project's FIRST alert policy and notification
channel, there having been zero of each. Its filter matches `textPayload`, not
`severity`, because every application log line from this function lands at
severity **DEFAULT** in `run.googleapis.com/stderr` with no `severity` field —
a `severity>=WARNING` query matches nothing it logs, which produced a false
"zero errors in 30 days" reading during this very audit until the probe's own
ERROR line came back with a blank severity column.

**Known wart, not fixed:** `_split_telegram_message` ANDs its chunk results, so a
long message whose first chunk sent and second failed counts as total failure and
the retry re-sends chunk 1. Bounded and rare; chunk-level state is not worth the
complexity.

🔴 **The raise alone did NOTHING — `RETRY_POLICY_DO_NOT_RETRY` swallows it at
the FRAMEWORK layer and answers 200.** Found by probing the deployed fix rather
than trusting it: `raise AlertDeliveryFailed` propagated all the way through
functions_framework and flask (full traceback in the log) and the request log
still recorded **HTTP 200**, so Pub/Sub acked and there was exactly ONE attempt.
That is the actual mechanism of `DO_NOT_RETRY` on gen2 — not a Pub/Sub-level
setting, but the framework converting an unhandled exception into a success
response. The subscription's own `retryPolicy` (10s-600s) and dead-letter policy
were live the whole time and could never be reached.

So the fix required **`gcloud functions deploy --retry`** (`eventTrigger.retryPolicy`
→ `RETRY_POLICY_RETRY`). Re-probed after: **5 delivery attempts with growing
backoff (20s, 19s, 23s, 26s), HTTP 500 each**, then purged with
`gcloud pubsub subscriptions seek --time=now` before it could exhaust 50 and
dead-letter. Enabling retry is only safe BECAUSE the fix is narrow: the catch-all
still returns for unexpected internal errors, so a code bug cannot now retry 50
times — only a genuine total delivery failure raises.

ℹ️ **`--retry` IS sticky — tested, because the opposite was worth fearing.** A
redeploy that deliberately OMITTED `--retry` left `eventTrigger.retryPolicy` at
`RETRY_POLICY_RETRY`, so a future deploy cannot silently revert the fix. (This
paragraph first claimed the reverse, as a warning; it was checked and the claim
was false.) Still pass it explicitly, and still re-read it after any deploy,
because it is the single setting the whole fix depends on and no test can see it:
`gcloud functions deploy process-trading-alert --gen2 --region=us-east1 --source=cloud_functions/alert_processor --runtime=python312 --entry-point=process_alert --retry`
then `gcloud functions describe ... --format="value(eventTrigger.retryPolicy)"`.

⚠️ `cloud_functions/` is NOT in the VM `git pull` deploy path — it needs its own
`gcloud functions deploy` with NO trigger flags (`--trigger-topic` can mint a
SECOND eventarc trigger and double every alert). Re-check `deadLetterPolicy`
after.


### 2026-11-15 — the broker drift was never one number: IBKR excludes EXPIRED legs

`BROKER-RECONCILE` has logged an "unexplained" drift between IBKR's ledger
`realizedpnl` and our gross at **every settlement since 2026-09-24**, and the
drift FLIPS SIGN (+$622 on 09-23, −$543 on 09-24, −$123 on 11-12, −$791 on
11-13). That sign flip was read, repeatedly, as evidence of a defect, and the
hunt was pinned first on commission conventions and then on orphan legs.

**It is neither. The two numbers do not measure the same thing.** IBKR's
per-position `realizedPnl` contains ONLY positions closed or offset by an
opposing **TRADE**; a leg that runs to cash settlement never appears in it at
all. Our gross books every leg. So

    ours_gross − IBKR = (our gross on legs that EXPIRED)
                      + (IBKR commission on the legs that TRADED)

The first term carries either sign — that IS the sign flip — and the second is
always positive.

**Both halves measured on the live seat, not asserted:**

* **CATEGORICAL, 2026-11-13.** Of our 16 (right, strike) positions, 9 were
  predicted present in IBKR's realized list and 7 predicted absent. **All 16
  correct, zero false positives either way.** That includes `7595 C`, whose
  absence had itself been carried as an open question — it is E#5's long call,
  never offset, so IBKR never realized it. Not a data gap; the mechanism.
* **ARITHMETIC, 2026-11-12** (no orphan, no over-fill): expired legs −$245.00
  plus implied commission +$121.68 = **−$123.32** against a logged drift of
  **−$123.31**. To the cent. Implied commission came out $1.242/contract-side,
  and three individual legs matched $1.235 exactly.

**NEW — `_classify_legs_vs_expiry` + the EXPIRY-SPLIT and LEG-FATE lines.** The
reconcile now splits our own legs into offset-by-trade and ran-to-expiry
(keyed on (right, strike), since `trade_entries` stores strikes and
`close_leg_executions` stores conids), names both halves, and reports the
implied commission per contract-side — a clean day measures ~$1.24, so a figure
far from it says the day does not reconcile rather than inviting another
convention theory.

⚠️ "Traded" is **min(bought, sold) > 0**, NOT "has a close row". `7670 C` on
11-12 had no closing order at all: E#2 sold it and E#3 bought it, the conid
netted flat intraday, and IBKR realized it (+$577.71, which is our +$595 gross
less exactly 14 × $1.235).

**The part that is an ALARM, not a diagnostic.** The dollars are
informational; the two SETS are not. IBKR realizing a position we booked as
EXPIRED means we booked a traded close as a worthless expiry — the same family
as the 2026-10-14 settlement defect (OTM expiries booked ITM off a day-stale
SPX, −$12,710 of phantom record) — and it is the **only check of that family
whose evidence comes from the broker rather than from our own price feed.** The
converse set catches a close we recorded that never executed. Both log ERROR.

**Confirmed in passing, no action needed:** the 11-13 over-fill is fully
priced — conid 935332834 is `7595 C` LONG, broker 9 against a tracked 7, so 2
extra at $0.6285714 = **$125.71** paid and never booked, which independently
reproduces the ~$127 figure. Because it expired, it is absent from IBKR's
realized too, so it is **not** part of the broker drift. And the $315 by which
11-13's `daily_summaries.gross_pnl` ($1,205) sits below the per-entry sum
($1,520) is the already-tracked `unattributed_overlay_pnl`, which the existing
`RECONCILE realized_pnl` line names — not a new defect.

**STILL OPEN, narrowed.** 11-13 does not fully close: −$157.30 on `7580 C` and
−$85.63 on `7585 C` beyond commission, i.e. **exactly the two call conids shared
by multiple entries**, plus FIFO ambiguity on the partially-offset `7590 C`.
Deliberately NOT modelled — fitting a FIFO attribution to two observations
would be overfitting, and the implied-commission figure now flags such a day by
itself ($3.32/side on 11-13 against $1.24 on 11-12).

### 2026-11-15 — the over-fill, at all three layers (prevent / record / observe)

2026-11-13 left **2 untracked long calls** in the live account (conid 935332834,
broker 9 against a tracked 7). Root-caused and fixed at each layer. All figures
below were measured across every retained log on 2026-11-14, not estimated.

**THE MECHANISM.** Entry #5, Call 7595:

    14:16:22  cancel order ...522 (5/7 filled)   partial banked
    14:16:33  Attempt 2 @ $0.55                  sized for 2
    14:17:08  cancel order ...523 (0/2 filled)   <-- read 0; it FILLED 2
    14:17:12  Attempt 3 @ $0.70                  sized for 2 AGAIN
    14:17:14  "Filled Call 7595.0 7/7"           broker held NINE

**(1) PREVENT — `base_strategy`, one line.** The terminal-fill wait was scoped
to `snapshot > 0`. The reasoning behind that scope was RIGHT ("the over-fill
arises only when we size a REMAINDER") and the TEST for it was wrong: it asked
"did THIS rung fill?" when the hazard is "do we already hold a partial the next
rung will complete?". Those differ in exactly the case that cost money —
snapshot 0, `filled_so_far` 5. Now `snapshot > 0 or filled_so_far > 0`.

Same category error as the monotonic clamp of 2026-11-10 (`c43f4cfe`) —
believing a post-cancel count — in the one branch that fix did not cover, and
it recurred three days later.

⚠️ **I first removed the scope ENTIRELY and that was wrong twice over.** Each
wait costs the whole `ORDER_SETTLE_TIMEOUT_S`, because a cancelled order rarely
reaches terminal inside it (the strict path's cancel-to-next-rung median IS
6.0s, the full budget). Dropping the scope would have added that to **255**
full-leg rungs that cannot over-fill, lengthening the window in which entry
placement BLOCKS the stop monitor — against a measured 54s stop warning time —
and on a terse status read it aborted legs, breaking `test_order010_settle`'s
pinned "unsettled is treated as a FAILED CANCEL". Breadth is not free safety.
Scoping to the hazard covers it at **11** extra waits instead of 255.

Measured: 11 zero-read remainder rungs · 255 zero-read full-leg rungs · 66
already-strict partial rungs · 7 over-fill incidents, **+29 contracts**
(+7, +6, +6, +5, +2, +2, +1) · strict path has run 66 times with ZERO
`ORDER-010-SETTLE` and ZERO `L-C3`, so IBKR does populate the count in practice.

**(2) RECORD — new QTY-LEDGER.** POS-003 already detected this reliably (it read
9 at 14:32, the only check that ever saw the truth) but stopped at "manual
review", so ~$127 of premium sat outside the books and the day still reported
+$866.90. A confirmed mismatch is now priced from the broker's own `avgPrice`,
kept at its FIRST sighting, persisted (the figure is unobservable after expiry —
every leg reads `q=0.0`) and cleared daily.

Also corrected: BROKER-RECONCILE's `is_ours` split is by **STRIKE membership
only**, so a surplus at one of our own strikes reads as "ours" and is invisible
to the orphan category — which is why the 7595 call never appeared as an orphan.
And the DECOMPOSED line claimed orphans "**is** the drift"; **2026-11-12 is the
control that falsifies it** — zero orphan legs, per-leg sum matching IBKR to ONE
CENT (−1066.68 vs −1066.69), and our gross still $123.31 adrift. It now names
two contributors and prints the remainder as an explicit RESIDUAL.

**(3) OBSERVE — A2.** A deferred decline now logs `A2-UNRESOLVED` instead of
repeating the first pass's line verbatim. On 11-13 both passes read +5 (the
second 121s later, against a true 9) and logged identically, so nothing
distinguished "confirmed fine" from "gave up". ⚠️ The 120s settle window is
**deliberately NOT tuned**: that would fit a constant to a single observation,
and the design requires the deferred decline to be terminal.

**Three defects of my own, caught in the loop and worth recording:**

* A `@staticmethod` THEFT. The new method was inserted directly above
  `_actual_position_quantities`, landing between its decorator and its def —
  so the new method silently became a staticmethod and the neighbour lost its
  decorator, breaking 7 settlement tests. Every one of my own tests still
  passed, because they called it UNBOUND. There are now two controls that call
  it through an instance and assert the neighbour kept its decorator.
* The call site resolved `self._record_qty_mismatch` OUTSIDE the method's own
  try, so an AttributeError on a partial object took the POS-003 alert and the
  discrepancy resolution down with it (4 dedup tests: `send_alert` 1 -> 0). The
  docstring promised it could not break reconciliation; now it cannot.
* `est_unbooked` is a MAGNITUDE, and the aggregate printed `-abs(...)` —
  asserting a cost for UNDER-fills too, which pull the other way. Over and
  under are reported separately and never netted.

Tests: `tests/test_overfill_hardening_2026_11_14.py` (19). Nine mutation
controls on the final design, all caught; two of my first-draft tests PASSED
against their own mutation and were rewritten, and one brittle
digits-in-a-comment test was deleted rather than contorted. 6,471 pass.

### 2026-11-11 — two false alarms: H's phantom CRITICAL, and duplicate alert emails

**1. H reported a false CRITICAL on every restart that followed a skip.** The
shared `_record_skipped_entry` deliberately appends a minimal
`HydraIronCondorEntry` to `daily_state.entries` so the dashboard can show a
skip. H's restart recovery upgrades anything that is not a `LongStrangleEntry`
by reading its cost basis out of `ls_entries` — and a SKIP is recorded in
`ls_skipped`, so no `ls_entries` row exists, by design. The placeholder hit the
"no row" branch:

    CRITICAL  LS: entry #1 restored with NO ls_entries row — its debit is
              unknown, so its P&L is not computable.

H has opened exactly two real positions (09-24, 09-25). The CRITICAL fired on
three restarts — 09-30, 10-01, 11-10 — each following a skip, so all three were
false. Reconstructed in full from the pre-restart snapshot for 11-10:
`date=2026-11-10, entries=1`, entry #1 at 09:45:33 (the skew-veto timestamp)
with `long_call_strike=0.0`. New `_is_skip_placeholder` requires BOTH sides
skipped AND a reason — either test alone would misread a genuine one-sided IC
entry as a placeholder. The genuine "missing cost basis" alarm is unchanged and
test-pinned.

Second, LATENT defect in the same function: the `ls_entries` lookup keyed on
TODAY rather than on the date the restored entries belong to. Invisible on a
same-day restart; a restart crossing midnight with a live position would have
produced the same false CRITICAL for a real entry. Now keys on
`daily_state.date` with a fallback to today.

**2. A publish WAIT timeout re-published, sending duplicate alert emails.**
`send_alert` waited with `future.result(timeout=5)`, which raises
`concurrent.futures.TimeoutError` (the builtin `TimeoutError` on 3.11) purely
because OUR WAIT expired — the publish is still in flight, and this file's own
2026-08-18 note already established the future CANNOT be cancelled. So the
retry's second `publisher.publish()` did not replace the first message, it added
one. Pub/Sub delivered both, and the alert Cloud Function has no idempotency and
no shared state to build it on (the duplicates landed on different instances),
so two identical emails went out.

Measured, 2026-11-09 10:45 ET: the fleet logged TWO alert sends while the alert
function recorded THREE invocations at 15:45:11.712 / 15:45:11.726 /
15:45:13.023 UTC with three DISTINCT `cloud_event_id`s — which RULES OUT a
Pub/Sub redelivery, because a redelivery reuses the id. `bl`'s log named the
third: "Pub/Sub publish attempt 1/2 failed (TimeoutError) — retrying".

A wait timeout now RE-WAITS on the same future; only a genuine publish error
starts a new one. The wall-clock budget is unchanged (still at most
`max_attempts` waits of 5s), so no `TimeoutStopSec` implications.

⚠️ **Four existing tests asserted `publish.call_count == 2` on a TimeoutError —
they PINNED this defect.** Updated to the correct behaviour with the reasoning
recorded inline, and a new sibling test keeps the genuine-error re-publish path
explicit. Also noted while diagnosing: the alert Cloud Function emits NO
application logs to Cloud Logging at all (138 system + 97 request entries over
14 days, zero stdout), which is why this needed the request log to crack. Not
fixed here — logged as a separate observability gap.

Tests: `tests/test_h_skip_placeholder_false_critical_2026_11_11.py` (18),
`tests/test_alert_duplicate_publish_2026_11_11.py` (6); all seven mutation
controls caught, including the two that silence the real alarms.

### 2026-11-11 — DATA-002b: the OPTION feed blocks entries, and the halt stops crying wolf

TWO defects, found while root-causing why `bl` completed 0 of 6 entries on 11-10.

**1. The halt watched SPX and VIX but NOT option quotes.** The account's OPRA
subscription lapsed on 2026-11-02 alongside the CBOE index one. The index half
was restored 11-09; options were not. Measured from `bl`'s own logs, controlling
for entry attempts:

    Oct 20-27   15 attempts    0 failed     0 delayed-option reads
    Nov 02-10   30 attempts   30 failed   343 delayed-option reads

Zero failures in 15 attempts before the lapse; **30 of 30 after**, flipping on
the exact day. Mechanism: every short leg sat unfilled at a limit computed from
a 15-20-minute-old quote while the real market moved away from it, the
protective longs DID fill, and each attempt unwound at a loss (-$1,865 on 11-10
plus a stranded orphan leg). `_option_quote_is_realtime` already existed but
only skipped individual STRIKES (MKT-020/022), so the entry proceeded on
whatever strike survived.

Added `note_option_feed_availability` / `option_feed_degraded` on MEICStrategy,
recorded from BOTH option-quote readers (the entry path prices off the batch
one), and a veto in `_check_credit_gate` returning `option_feed_not_realtime`.

⚠️ **The veto is in the credit gate, NOT the DATA-002 entry gate, and that
placement is load-bearing.** A cached option flag in the entry gate DEADLOCKS:
a blocked entry never reads an option quote, so the observation can never
refresh and the halt can never lift. The credit gate runs immediately after
`_estimate_entry_credit`, which is what reads the quotes — so the observation
is milliseconds old and self-heals the moment the feed recovers. SPX/VIX are
safe in the entry gate only because they refresh every tick regardless.
Observations also EXPIRE (20 min), because option reads are sporadic and a
morning reading must not speak for the afternoon.

**2. The DATA-002 halt flagged a healthy feed every evening.**
`_refresh_market_data_health` was gated on `_is_regular_session_or_later()`,
which means "at-or-after 9:30 TODAY" — still true at 22:00. So after every
close it evaluated the broker's legitimately FROZEN quotes and latched
"Trading HALTED" until the next day's reset. Observed live on `bl`:
`md_degraded: True`, "SPX feed is FROZEN", since 22:02:03. New
`MarketData._session_is_live()` is a true during-session check (weekends,
holidays and the 1:00 PM early closes all excluded — `is_within_market_hours`
hardcodes 4:00 PM, so an early-close afternoon would otherwise read as live).

The banner now also lights on the OPRA reason, with SPX/VIX taking precedence
in the message when both are degraded.

Tests: `tests/test_data002b_option_feed_2026_11_11.py` (23), all six mutation
controls caught. Two fixtures in
`test_data002_degraded_feed_halt_2026_11_09.py` stubbed the OLD helper name;
once the gate was renamed the AttributeError was swallowed by the refresh's own
try/except and the two "outside the session" tests PASSED VACUOUSLY on the
early return while the in-session ones failed loudly — a stub that lags the
code under test can assert the opposite of what it reads.
Before each entry, checks 20 EMA vs 40 EMA on SPX 1-minute bars.
The EMA signal (BULLISH/BEARISH/NEUTRAL) is logged and stored for analysis
but is informational only — base entries are full iron condors or put-only via MKT-011.

Credit Gate (MKT-011): Before placing orders, estimates credit from quotes.
MKT-029 graduated fallback for BOTH sides: -$0.05, -$0.10 (call floor $0.75, put floor $2.00).
MKT-035/MKT-038 call-only entries also use MKT-029 call floor ($0.75).
- Both sides viable: Proceed with full iron condor
- Call non-viable, put viable, VIX < 15.0: Place put-only entry (MKT-032/MKT-039 VIX gate)
- Call non-viable, put viable, VIX >= 15.0: Skip entry (no call hedge in volatile conditions)
- Put non-viable, call viable: Retry with tighter put strikes (5pt closer, max 2 retries), then call-only entry (MKT-040, v1.15.1)
- Both non-viable: Skip entry entirely

Conditional Entry Trigger (MKT-035 / Upday-035 / Downday-035):
- Base-entry down-day call-only DISABLED (2026-04-19, base_entry_downday_callonly_pct=null — negative EV in A/B sweep)
- Conditional entry E6 (14:00): fires as put-only when SPX rises >= 0.25% above session open (Upday-035)
  OR call-only when SPX drops >= 0.25% below session open (Downday-035, deployed 2026-04-19)
  Stop = credit + side_stop_buffer (see Option B per-VIX-regime values below)
- E7: DISABLED

Stop Buffers (Option B per-VIX-regime, deployed 2026-04-27):
- Global fallback: call_stop_buffer $0.75, put_stop_buffer $1.75
- Zone 0 (VIX<18) and Zone 3 (VIX>=28): null — fall back to global values
- Zone 1 (VIX 18-22): call $1.50, put $2.50 (wider both — calm regime)
- Zone 2 (VIX 22-28): call $1.00, put $1.50 (wider call, TIGHTER put — stress regime)
- See docs/HYDRA_BUFFER_OPTIMIZATION.md for the 28-day Saxo study + forward-looking review triggers

Version History:
- 2026-12-03 TWO DISPLAY/OPERATIONS DEFECTS, BOTH FOUND FROM THE OUTSIDE.
  (1) DASHBOARD: an entry that MADE money rendered as a LOSS. Variant G
      2026-12-03 E#1 showed -$207.10 on its card against the bot's own
      realized_pnl of +$202.50, while the day total above it was correct.
      EntryCard.computeEntryPnl treated `!!close_reason` as proof of an EARLY
      close, but the ordinary 16:00 expiry stamps close_reason='EXPIRED'
      (strategy.py:16163/16201). The early-closed path only books a side when
      a closing DEBIT was confirmed, and a side that expired worthless has no
      debit -- so its $405.00 credit was dropped to $0. A $409.60 error that
      reversed the sign. Predicate narrowed to exclude 'EXPIRED', plus a
      per-side both-flags guard (stopped AND expired) which is the actual
      hazard the guard exists for, so a future close_reason cannot reintroduce
      the 2026-08-19 double-count. Verified an INSTANCE not a class: every
      sibling (icEntryModel.resolveSide, Comparison.tsx, the backend's
      REAL_STOPS set) already compared specific strings. Function extracted to
      components/entries/entryPnlModel.ts to make it testable. NO trading
      behaviour touched -- the dashboard is read-only.
  (2) BACKUPS: db_backup ran at 23:00 UTC = 18:00 EST, BEFORE the day it was
      backing up had settled. Proven by pulling the objects out of GCS:
      variant_bl_backtesting_20261201.db held MAX(date)=2026-11-30, with the
      12-01 summary row absent and 0 of 4 entries carrying realized_pnl,
      against a live +$615.10. Moved to 23:45 ET (post-settlement; worst
      observed settlement 22:37 ET) and the object name now computed in ET,
      because any post-settlement ET time is already the NEXT UTC date and
      `date -u` would have stamped tomorrow's name on tonight's backup. ARGUS
      Check 8 derives its due time from the timer's own hour so the two cannot
      drift. Nothing on disk was ever wrong -- this was a restore-time hole.
- 2026-12-01 THE 2026-10-01 CHAIN-TRUNCATION FIX HAD NEVER TAKEN EFFECT. That
  fix (`1ab9222`) raised the Polygon pagination cap 4 -> 20 pages because
  `limit=250` x `max_pages=4` capped the chain at exactly 1000 contracts,
  leaving a hole in the delta ladder that aborted every entry on the 4.0d
  floor and cost B two entire trading days (09-18, 09-30). It raised the
  PROVIDER's default. The only production caller -
  `BrandonHydraStrategy._brandon_get_gex_profile` - kept passing
  `max_pages=4` explicitly, so the effective cap stayed 4 for two months and
  the chain went on truncating: `bl` hit it on 10-16, 11-18 and 11-30.
  Found by reading bl's 11-30 log for an unrelated question - the warning
  said "hit the 4-page cap" while the code default and CLAUDE.md both said
  20.
  THE TEST WAS BLIND IN A WAY THIS FILE HAS RECORDED BEFORE. The guard,
  `tests/test_chain_truncation_2026_10_01.py`, asserted
  `"max_pages: int = 4," not in inspect.getsource(gp)` - the PROVIDER module
  - under a test named `test_the_caller_default_is_no_longer_four`. Both of
  its assertions held while production ran at 4. Confirmed by reintroducing
  the defect: that file still reports 7 passed. A source-text assertion
  cannot see a call site in another module, which is the same lesson as the
  2026-09-23 source-grep finding and the 2026-11-23 "pin the WIRING" one.
  THE OVERRIDE IS REMOVED, NOT SET TO 20. Two places deciding one cap is what
  allowed the drift; now the provider default governs and the call site
  carries a comment saying not to re-add an override. Pinned by
  `tests/test_chain_truncation_caller_2026_12_01.py` (12 tests): defaults read
  as VALUES via `inspect.signature`; the live call site read via `ast` (so the
  new comment naming `max_pages=4` cannot be mistaken for a live override, as
  a grep-based guard would); and the REAL runtime call captured by driving
  `_brandon_get_gex_profile` with a spy. Mutation-verified - reintroducing
  `max_pages=4` fails 3 of the 12, the runtime test naming the consequence
  ("will truncate at 1000 contracts"). No behaviour changed other than the
  cap: strike selection, the 4.0d floor and the hydration cap are untouched.
- 2026-10-20 H's VIX HISTORY COLLAPSED 252 -> 7 DAYS WHEN `bl` WAS CREATED,
  blocking it until roughly January. `_vix_history_db` picked the FIRST
  candidate with >= 1 usable VIX close, live seat ahead of variant A. When the
  seat moved to `bl` on 10-09, bl's brand-new database won. A guard added that
  same day required "usable content" - but at `minimum=1`, while the CONSUMER
  requires `iv_percentile_min_history_days` (60). So it held for exactly ONE
  day: as soon as bl recorded its first VIX row it passed the guard and won on
  candidate order. Measured from H's own `ls_skipped.iv_percentile_n`: 252
  days through 10-08, 163 on 10-09, then 1, 2, 3, 5, 7 - bl's age counting up -
  while variant A sat on 170.
  THE FIX IS NOT A BIGGER THRESHOLD. This bit twice for the same reason:
  "first candidate past a bar" is defeated by any new variant, and the right
  bar is a judgement that can be wrong again. VIX is MARKET-WIDE and identical
  across variants, so there is no correctness reason to prefer one recorder,
  only a data-quantity one - pick the candidate with the MOST usable history.
  Immune to a new variant appearing, to the seat moving, and to the floor being
  retuned. An explicit `iv_percentile_source_db` pin still wins outright (a
  heuristic must not overrule a deliberate choice); an unusable pin degrades to
  the automatic pick rather than disabling the filter.
  H is dry-run-locked so nothing was at risk, but it would have generated ZERO
  observations for another three months, silently, while CLAUDE.md still named
  the range-expansion filter as its blocker. That doc line is corrected too.
  ⚠️ Found only because the live session was checked variant-by-variant rather
  than by unit health: every unit was `active` with zero errors throughout.
  11 tests driving the REAL resolver (an earlier draft reimplemented it in the
  test, which would have passed against the unfixed code), verified by a
  mutation test that reintroduces the defect and fails 4 of them.

- 2026-10-20 ALERT GATE: close the slow-loop hole centrally, so a future call
  site cannot reintroduce it by forgetting to latch. Layer 1 collapses
  byte-identical repeats inside `_DEDUP_WINDOWS_S`, keyed on PRIORITY
  (CRITICAL = 300s). Any caller on a SLOWER cadence is structurally invisible
  to it - POS-003 reconciles every 60 min, twelve times that window - which is
  how four identical orphan CRITICALs passed a gate whose comment promised the
  inbox "can never be flooded again". Added `_PERSISTING_CONDITION_TYPES` with
  a 4h layer-1 window: long enough to exceed any periodic re-evaluation, short
  enough that a condition surviving a whole session still resurfaces.
  NOT the 2026-10-06 token-bucket scar: that was layer 2, which drops by TYPE
  regardless of content and lost three real Stop Loss alerts. Layer 1 is
  content-keyed - first always sends, collapsed repeats are counted and rolled
  up. Discrete completed actions are excluded by the same principle
  `_NEVER_RATE_LIMIT` already documents, and NAKED_POSITION / DAILY_HALT /
  CIRCUIT_BREAKER / EMERGENCY_EXIT are excluded deliberately because repeated
  prompting on an active emergency is the POINT.
  🔴 THE SAFETY ARGUMENT WAS FALSE AS FIRST WRITTEN, and a test caught it. It
  rests on "a genuinely different event fingerprints differently", but
  `_alert_fingerprint` kept only entry_number/side from details - and the
  orphan alert's identity is details['orphans'] = {conid: qty}. EVERY orphan
  hashed identically regardless of WHICH conid, so a 4h window would have
  hidden a genuinely NEW untracked position for four hours: strictly worse
  than the duplicates being fixed. The fingerprint was extended, SCOPED to
  these types, to make that claim true; non-persisting types hash byte-for-byte
  as before (pinned by a test that recomputes the old formula). Volatile
  tokens are stripped from the blob as from titles, so a drifting P&L cannot
  defeat the collapse while a changed conid still breaks it. The dependency is
  marked load-bearing in both files.
  Source-level latches remain the PRECISE mechanism - they see a condition
  clear and return, which fingerprinting cannot. This is defence in depth.
  ⚠️ DEPLOY: `services/broker/main.py` imports AlertService, so calypso-broker
  must restart for this to take effect there - restart it FIRST, then the
  strategies.

- 2026-10-20 ALERT-PATH AUDIT after the orphan incident: one more instance of
  the same bug class, one structural limit, one doc correction.
  (1) POS-003's "Position Mismatch Detected" alert (HIGH) was unlatched in
  exactly the way the orphan alert was. `_handle_position_discrepancies`
  "STILL REFUSES TO GUESS" - ties and quantities no subset can explain fall
  through to manual review - so an unresolvable mismatch persists and would
  re-alert every hour forever. Now latched on the mismatch signature via the
  shared `_recon_latch_key`. THE LOAD-BEARING INVARIANT, pinned by test: the
  latch suppresses the NOTIFICATION, never the RECOVERY -
  `_handle_position_discrepancies` still runs on every suppressed cycle.
  (2) The shared anti-spam gate CANNOT catch this shape, and its comment
  claimed otherwise ("no matter what loop or retry storm fires upstream, the
  inbox can never be flooded again"). Its CRITICAL content-dedup window is
  300s against RECONCILIATION_INTERVAL_MINUTES = 60 - twelve times longer - so
  hourly repeats always land outside it. The gate is a BURST backstop; a
  persisting condition on a slow loop must de-dup at its own source. Comment
  corrected to state the scope rather than assert a guarantee it does not
  deliver (the same "log lines must DERIVE, not assert" failure, applied to a
  comment).
  (3) CLAUDE.md said `bl` "is the sole source of every alert today". Wrong in
  principle: the L-C2 severity bypass delivers CRITICAL/HIGH regardless of
  `alerts.enabled`, so ANY variant can alert. Corrected.
  EMPIRICAL RESULT: fleet-wide over the 10 days to 2026-10-20 the entire alert
  volume was FOUR sends, all the orphan. There is no other alert spam.
  ⚠️ Two claims made and RETRACTED during this audit: that a dry-run shadow had
  emailed 6 CRITICALs (all 6 were sent while `b` ITSELF held the live seat,
  07-24 to 10-09), and that variant A's alerts defaulted to enabled (its
  config read failed with a PermissionError my 2>/dev/null swallowed; A's
  runtime log says DISABLED). Verify against the runtime, not an inference.

- 2026-10-20 I-M4: ALERT ONCE PER ORPHAN SET, NOT ONCE PER SWEEP. An orphan
  broker position is DELIBERATELY not auto-closed ("could be a manual
  position - MANUAL REVIEW"), so the condition persists by design and
  `_reconcile_orphan_sweep` re-detected and re-alerted on every hourly
  reconciliation. On 2026-10-19 conid 929372783 (+1 LONG, created by the A2
  over-close fixed in 460ae3f3) sent four identical CRITICAL alerts at 12:32,
  13:32, 14:32 and 15:32 ET. It stopped only because the contract was a 0DTE
  SPXW call that expired that afternoon, realizing +$1.92; anything
  longer-dated would have emailed ~6x/day indefinitely. CRITICAL is the ONLY
  tier that sends email (`alert_service._should_send_email`), so repeating an
  unchanged "MANUAL REVIEW" is precisely how an operator is trained to ignore
  the one tier that matters. Now latched on the orphan SET, re-arming when the
  set changes (including a quantity change at the same conid), when it clears,
  or on a new trading day (also cleared explicitly in `_reset_for_new_day`, so
  a persistent orphan resurfaces daily rather than never). The latch is set
  only AFTER a successful send, so a swallowed delivery error re-alerts on the
  next sweep instead of consuming the only notification. The CRITICAL LOG line
  remains unconditional - it is the forensic trail that reconstructed this
  incident and must not get thinner.
  ⚠️ The cadence was NOT a runaway: RECONCILIATION_INTERVAL_MINUTES = 60 and
  the timestamps are exactly hourly. A first pass over this incident reported
  "18 alerts" from `grep -c orphan`, which also counts log lines and the
  BROKER-RECONCILE leg listing; the true alert count is 4, and it was the
  entire alert volume for the day across all tiers. The 60-minute gate works
  correctly - the de-dup was simply absent.

- 2026-10-20 THE PREMATURE-CALENDAR-SETTLEMENT P&L WAS ALMOST ENTIRELY
  UNAFFECTED — correcting my own overstatement. The 2026-10-19 fix
  (`374360c`) said the three at-expiry settlements "carried $1,271.15 of
  realized P&L", which read as though all of it were suspect. An iron condor's
  intrinsic at expiry is deterministic arithmetic, so the two
  `transformed_settled` cases were checkable exactly: 08-28 settled against
  7731.48 vs a true 7714.83 with shorts at 7770c/7645p, and 09-11 against
  7591.74 vs a true 7658.26 with shorts at 7700c/7580p. NEITHER wrong price
  crossed a short strike — both closes sit inside their condors — so intrinsic
  was 0 either way and realized P&L is UNCHANGED at +$511.50 and +$663.40.
  $1,174.90 of the $1,271.15 is therefore correct as recorded. Only 2026-10-16
  (`calendar_leftover`, +$96.25) is of unknown accuracy, and it is NOT
  recomputable: a calendar settles at mark - debit and a mark needs an option
  price at the true close, which this system does not retain. That is 1.5% of
  D's -$6,306.45 epoch total on a dry-run NO-GO variant whose verdict was
  already robust (t -2.28 as recorded vs -2.22 re-dated), so a recompute is NOT
  warranted — it would change nothing for two of three and is impossible for
  the third. Also corrected: a phantom "missing transform record" for 08-18.
  `dc_transformations.date` is the TRANSFORM date (2026-08-25), not the entry
  date, so joining on `date = entry_date` drops the row; the transform_credit
  matches to the cent and nothing was missing. LESSON: before recomputing a
  suspect number, check whether the error could have changed the OUTCOME — a
  66pt price error moved an at-expiry intrinsic by exactly zero.

- 2026-10-13 ORDER-DBL STOPPED THE LEG RETRY; THE ENTRY RETRY WALKED AROUND IT.
  Live seat `bl`, 2026-10-12, entry #7: the long-call placement hit a TRANSPORT
  FAILURE ("order may be LIVE but unconfirmed"), `ORDER-DBL` correctly refused
  to re-place that LEG under a new cOID (exactly one cOID was ever used), and
  then `Entry #7 retry 2/3` re-ran the whole entry under fresh cOIDs about a
  minute later. POS-003 reported "conid 926793533: expected 7, broker shows 14"
  and raised a HIGH alert, which nothing followed up.
  ROOT CAUSE: the guard's own message says "reconcile the possibly-open order",
  and no reconciler existed for it. ORDER-008 (`_orphaned_orders`) is the right
  machinery and even BLOCKS trading, but its only writer,
  `_add_orphaned_order`, is keyed on `order_id` and documented "cancel failed".
  A transport-failure orphan has NO order_id -- the response never arrived, only
  the cOID exists -- so the one case where an order is most likely to be
  silently live was the one case ORDER-008 could not represent. The pre-entry
  ORDER-008 gate ("Entry #N blocked by orphaned orders") would have stopped the
  retry, but it runs ONCE per slot, BEFORE the retry loop.
  That instance was benign -- the doubled leg was the protective LONG call on a
  0DTE that cash-settled, and POS-003 did detect it. Three of those four
  mitigations are luck about which leg transport-failed: the same path on a
  SHORT leg leaves an untracked naked short with no stop on it, the shape
  reached by a different route on 2026-10-08.
  FIX, reusing existing machinery: (1) `_note_ambiguous_placement()` sets
  `_ambiguous_placement` UNCONDITIONALLY -- it must not depend on the broker
  answering, since a broker that just failed is what creates the case -- then
  best-effort resolves the cOID against `get_open_orders` (all four IBKR
  spellings: cOID/coid/order_ref/orderRef) and CANCELS the order we abandoned;
  if that cancel fails it calls `_add_orphaned_order(order_id)`, the hand-off
  that was impossible before, because resolving the cOID is what finally
  supplies an order_id. (2) The entry retry loop refuses to retry while the flag
  is set, checked BEFORE the retry is announced. Losing the slot is the
  deliberate price: a missed entry costs its expected credit, a duplicate costs
  an unmonitored position. (3) The flag is cleared per-entry, NOT sticky -- a
  persistent flag would let one transport blip silently end the trading day,
  which is a new failure mode rather than a fix.
  `get_open_orders` was already allowlisted on the broker RPC and already
  wrapped as `strategy._get_open_orders()`, so NO shared/ change and NO broker
  restart. `IBClient._find_order_by_coid` could not be called directly (private,
  therefore not allowlisted), hence the key list is mirrored strategy-side.
  ALSO: POS-003 now dumps the RAW broker rows for any mismatched conid
  (`POS-003-RAW`). `_actual_position_quantities` SUMS rows per conid on the
  stated assumption that "IBKR already returns one row per conid"; if that is
  ever false, a duplicate row is indistinguishable from a doubled position in
  the aggregate alone. That ambiguity could not be resolved after the fact for
  10-12 -- IBKR's realized for the conid was +$6.51, EXACTLY seven contracts'
  round-trip (7 x $0.0093 x 100), against a position read of fourteen, and
  `/iserver/account/trades` returns zero rows on this paper account. One row of
  14 means the position was real; two rows of 7 mean we double-counted. The
  "+4 against an expected +8" readings fit neither story and remain unexplained
  -- do not build on a model that cannot reproduce them. TRANSPORT FAILURE has
  occurred once fleet-wide, so this is rare, not routine. Pinned by
  tests/test_order_dbl_entry_retry_2026_10_13.py (20 tests; both halves
  verified by negative control -- 8 behavioural failures with the cancel/orphan
  logic gutted, 3 with the retry guard removed).

- 2026-10-13 THE EPOCH ARCHIVE ZEROES SEVEN COUNTERS; THE SELF-HEAL RESTORED
  FIVE. Found while checking why the new live seat `bl` reported
  `total_entries: 0` against a DB holding a real entry worth $125.
  `_archive_pre_epoch_metrics` runs ONCE at the epoch cutover and zeroes
  cumulative_pnl, total_entries, total_credit_collected, total_stops,
  double_stops, winning_days and losing_days.
  `_reconcile_cumulative_metrics_from_db` runs EVERY settlement and re-derived
  five of them from the DB -- but not `total_entries` or
  `total_credit_collected`. For those two the zeroing was therefore PERMANENT,
  and the counters silently came to mean "since the archive ran" -- a date that
  appears nowhere in the file and is NOT the epoch. The docstring justified the
  exclusion with "no confirmed drift found there", which is why nobody looked
  again. Measured fleet-wide, epoch-honoured: B 9 entries / $3,522.50 against
  123 / $39,887.50 in its DB (13.7x), C 3 / $927.50 against 77 / $19,962.50
  (25.7x), bl 0 / $0.00 against 1 / $125.00, A 384 against 383, F 11 against
  10. THE CONTROL IS G: it is the only 0DTE variant with no
  `metrics_epoch_date`, was therefore never archived, and its counters are
  exact to the cent (60 = 60, $15,867.70 = $15,867.70) -- which is what makes
  this a mechanism rather than a coincidence. B's archive fired once, on
  2026-10-06, and its `pre_epoch.total_entries` holds 326, so the live 9 counts
  only the four settlements since. FIX: both counters are now re-derived from
  `trade_entries` on every settlement, epoch-honoured, so all seven zeroed
  counters are DB-derived and the class is closed rather than this instance.
  GUARD (load-bearing): D, E and H record entries in their OWN databases
  (dc_calendar.db / long_strangle.db) and hold ZERO `trade_entries` rows here
  while having 84/85/14 daily_summaries days -- so re-deriving blind would have
  DESTROYED D's and H's real counts to "fix" variants that were never broken.
  An empty table is not a zero (same trap as the alert DLQ, 2026-10-07): the
  heal only applies when the table has rows, or when both sides already agree
  at zero. Also fixed: `total_credit_collected` was in the archive's zero-list
  but NOT in its `pre_epoch` block, so the one counter never archived was
  silently DESTROYED at every cutover -- against that function's own promise
  that the earlier era is "preserved rather than deleted". This is the THIRD
  defect in the "increment once, idempotent-by-date, never revisited" family
  (cumulative_pnl 2026-07-20, the stop counters 2026-09-02). No metrics surgery
  is needed: every variant self-heals at its next settlement. Pinned by
  tests/test_metrics_entry_counters_selfheal_2026_10_13.py, whose key test runs
  a real archive followed by a real self-heal and requires EVERY zeroed counter
  to come back -- so a fourth counter added to the zero-list without a
  re-derivation fails it. Both halves verified by negative control (8 of 11
  tests fail with the defect reintroduced).

- 2026-10-13 VARIANT bl: THE 15:15 SLOT REMOVED (7 -> 6 slots, 12:15-14:45).
  Structural, not P&L. MKT-047 force-flattens every open entry at 15:50 ET, so
  a 15:15 slot has a 35-MINUTE maximum life: it collects the least theta of any
  slot while carrying peak 0DTE gamma, and it is GUARANTEED to pay the forced
  market-order exit, whose slippage measured +$195/stop (n=17, 2026-10-02).
  Every remaining slot gets >= 65 min. bl's only entry to date (E#7, 2026-10-12
  15:22:36) was flattened 27.5 min later and MKT-047-RECHECK force-closed the
  other side at 15:54 -- cited as the mechanism behaving exactly as predicted,
  NOT as evidence the slot loses money, which n=1 cannot show. Tested against
  DECISION_FRAMEWORK sec.2 ("would I make this change if the P&L had come out
  the other way?"): yes, the holding-window argument is a priori and
  outcome-independent. `max_entries` moved [7,7,3,1] -> [6,6,3,1] in the SAME
  edit per that config's own standing warning; the cap is non-binding at 6
  slots either way, so that part is documentary. COST, STATED PLAINLY: this
  removes a seventh of the out-of-sample coverage `bl` exists to produce, and
  the per-slot permutation is p = 0.597, so there is NO statistical basis to
  prefer any slot -- the case rests ENTIRELY on the holding-window mechanism,
  and if that is wrong this was a tune dressed as a fix. The old
  `test_no_slot_lands_after_the_EOD_flatten` was BINARY (15:15 < 15:50 passed
  it for four days); it is now joined by a minimum-holding-window invariant, so
  a future late slot must justify the window rather than the list.

- 2026-10-09 THE JOURNAL'S OWN NUMBERS WERE SILENTLY WRONG FOR TWO MONTHS.
  `JournalParser` located blocks by scanning `section_2_start + <constant>`
  lines; section 2 grows one line per trading day, so both constants were
  outgrown and failed SILENTLY in OPPOSITE ways. (a) Cumulative Metrics (window
  180): the heading drifted 31 lines past it, the lookup returned None, and the
  updater skipped the block from 2026-08-04 on -- the journal advertised
  `cumulative_pnl: 15628.27` against an actual, epoch-rebased -432.10, a ~$16k
  error on the number most likely to be quoted out of it. HOMER logged a
  WARNING nightly and reported success. (b) P&L Verification (inner window 30):
  did NOT return None, returned a WRONG end -- and `add_pnl_verification`
  inserts at end+1, so every new day was written at the same mid-list line. 61
  rows ended up in REVERSE chronological order spliced between Mar 19 and Mar
  20, with nothing logged at all. A wrong answer is worse than no answer. Both
  now bound their scan with `_section_scan_end` (next `## ` heading, else EOF);
  both "not found" messages are ERROR, not WARNING. The journal's 163 rows were
  re-sorted in the same commit, verified as a PURE PERMUTATION (identical
  multiset, 163 in and out, file length unchanged, no duplicate dates). NOT
  fixed, recorded instead: `get_appendix_f_current_config_range` is dead code
  (no caller) looking for a "(Current, ...)" heading the journal has never had.
  21 tests; negative control restores both windows and fails 10.
- 2026-10-09 `bl` AND `bm` WERE LOGGING INTO VARIANT B'S DIRECTORY. `bl` was
  copy-pasted from `b` and inherited `logging.log_dir: "logs/hydra_variant_b"`.
  The config key BEATS `HYDRA_VARIANT_ID` in `logger_service`, so `bl` wrote
  into B-A's bot.log while `logs/hydra_variant_bl/` stayed empty: the dashboard
  tails `variant_bl_log_file` for the LIVE seat (empty panel), two processes
  shared one TimedRotatingFileHandler target, and `trade_log_file` is
  `log_dir / "trades.json"` -- so `bl`'s REAL trades and `b`'s SIMULATED ones
  would have appended to ONE file. `bm`, the real-money variant, carried the
  same value (pre-existing), which would have put a real-money log and
  trades.json inside a PAPER variant's directory. Also un-copied `bl`'s
  inherited `metrics_epoch_date: "2026-07-24"` (b's swap date), which re-opened
  the file-vs-dashboard era divergence the 2026-10-06 audit closed. The
  existing exact-copy test flags DIVERGENCES and so structurally cannot catch
  keys that are wrong BECAUSE they are identical; the new test states the
  invariant against each variant's own id and sweeps all 9 configs.
- 2026-10-09 NEW LIVE PAPER SEAT: variant `bl` — the Brandon stack on a
  12:15-15:15 grid. Variant `b` demoted to dry-run shadow, displayed as "B-A".
  Operator decision. `bl` is byte-identical to `b` except the entry grid
  (09:45-12:45 -> 12:15/12:45/13:15/13:45/14:15/14:45/15:15, still 7 slots, 7
  contracts) — pinned by a test that diffs the two configs and allows ONLY
  dry_run/alerts/entry_times to differ.
  ⚠️ **NOT VALIDATED.** The later slots looked best over B's live era (#6
  +$2,438, #7 +$3,223) but a 20,000-shuffle permutation on the per-slot spread
  gives **p = 0.597** — the spread is what random labelling looks like — and
  13:15 onward has NO live record at all. `bl` exists to generate OUT-OF-SAMPLE
  data and must never be cited as confirmed by the data that motivated it.
  ⚠️ **ID vs DISPLAY NAME ARE DELIBERATELY DECOUPLED.** `bl` is displayed as
  "B" and `b` as "B-A", but the IDs are unchanged — renaming `b` would have
  orphaned its data dir, DB, metrics, 110 days of journal history and the
  agents' `read_db` pointer. In logs, journalctl and /opt/calypso/data this is
  `bl` / `hydra_variant_bl`.
  WIRING: taxonomy row (exactly one `status="live"`, asserted), dashboard
  `Settings` gained the full `variant_bl_*` block (pydantic bans extras, so an
  omission is a hard ValueError and the dashboard would not start), the
  canonical fallbacks now name the live seat, and `max_entries` was confirmed
  unchanged — the config's own warning is that a stale cap silently drops slots.
  Eight test files updated from "b is the live seat" to DERIVING the seat from
  the taxonomy, so the next swap does not break them.
- 2026-10-09 BUG FOUND WHILE SWAPPING: H's VIX source took the first candidate
  db that EXISTED. A fresh variant's backtesting.db exists minutes after first
  start and is EMPTY — so with `bl` live and first in the candidate order, H's
  IV-percentile gate would have gone blind and skipped every entry. Exactly the
  failure the resolver's own docstring already described.
  Now requires USABLE CONTENT, and `_db_has_vix_history` DELEGATES to
  `vix_history_from_db` — the same function the caller uses. My first version
  counted `daily_summaries.vix_close` while the history actually comes from
  `market_ticks.vix_level` UNIONed with `vix_daily`, which made the guard a
  silent no-op; the negative control passing 88/88 against a gutted fix is what
  exposed it. A content check that can disagree with its consumer is worse than
  no check.
- 2026-10-09 A4 — a REFUSED order must not be reported as one that "did not fill".
  On 2026-10-08 the close loop logged `did not fill — retrying...` FIVE times for
  orders that had been rejected at an unmappable IBKR prompt and **never reached
  the market**, and the CRITICAL alert that paged the operator said only "FAILED
  to fully close". Those are OPPOSITE problems — a liquidity problem says "walk
  the price"; a blocked submission says "stop retrying and find out why it is
  being refused" — and they read identically. The reason was being logged inside
  `_place_leg_order` and then **DISCARDED from the returned dict**, so no caller
  could tell them apart. It cost real diagnosis time on 10-09.
  FIX: `_place_leg_order`'s failure returns now carry `submitted=False` and
  `error=...` (additive keys; `_place_marketable_close`'s `_done` passes the
  result through untouched). The close loop logs "was NEVER SUBMITTED (not a
  non-fill) — <reason>", and the CRITICAL alert appends "ORDERS WERE REFUSED,
  NOT UNFILLED — never reached the market: <reason>".
  **Changes NO order behaviour** — only what the logs and the alert say.
  A genuine non-fill still reads exactly as before (pinned by its own test).
  6 tests, 2 negative controls (discard the reason again -> 1 fails; collapse the
  log back to one message -> 3 fail).
  ⚠️ The tests exhaust all five attempts on purpose and so paid the real 2s
  inter-attempt delay — 40s for the file. Neutralised with an autouse fixture
  that zeroes `EMERGENCY_CLOSE_RETRY_DELAY_SECONDS` rather than cutting the retry
  count, since the exhaustion path is what is under test: 40s -> 0.23s.
- 2026-10-09 A3 — never ask to close MORE than the broker holds. ROOT CAUSE of
  BOTH `EMERGENCY_CLOSE_FAILED` incidents of the IBKR era (2026-09-24 and
  2026-10-08, 5 attempts each — the only two occurrences, ever).
  IBKR answers an over-sized close with a confirmation prompt — *"The closing
  order quantity is greater than your current position. Are you sure you want to
  submit this order?"* — which has NO entry in `DEFAULT_ORDER_ANSWERS`, so ibind
  raises `ValueError: No answer found for question` and **the order is never
  submitted**. `close_leg_executions` (the telemetry added 10-05, which is what
  made this findable) shows all five attempts were **marketable** (limit above
  ask) and were abandoned in **1.7-5.3s**, against **30-37s** for a real fill on
  the SAME conid minutes earlier. The caller read that as "did not fill" — and on
  10-08 the stop then sold the protective long, leaving the live seat naked
  (see CRITICAL #7b, same day).
  **The prompt was CORRECT: we were closing more than we held.** Entries #2 and
  #6 took IDENTICAL 7735/7730 put spreads so IBKR merged them at one conid (A2
  logged `long_put sits at +14 against an expected +7`), and entry #6's open had
  failed at leg 4 (its short put) with a partly-failed unwind — so our books
  believed in more short than existed.
  FIX: clamp the close quantity to the broker's actual net at that conid. The
  strict read was ALREADY being taken two lines above (`_qty_before`, for
  `_correct_over_fill`) and simply never consulted before placing.
  **Answering the prompt "yes" would be WRONG** — it would over-close a flat
  position into a LONG; the prompt is a safety net doing its job.
  INVARIANTS, each with a negative control: the clamp is a **min, never a max**
  (on a MERGED conid the broker may hold more than this entry owns — clamping UP
  would eat a co-located entry's short; the control shows it "clamping close from
  7 to 100"); a FAILED position read (`None`, i.e. unknown ≠ zero) does NOT
  clamp; `available == 0` is left to the loop's own strict "already gone?" check
  rather than placing an invalid 0-quantity order. Logged at WARNING because a
  clamp means our books and the broker disagree.
  14 tests. ⚠️ They first ran in 112s because the stub sat on `_close_leg_order`
  while the loop actually calls `_place_marketable_close` and tests
  `res["filled"]` — so every case silently retried 5x with real 2s sleeps and
  the assertions passed for the wrong reason. Stubbing the true seam: 0.16s.
- 2026-10-09 CRITICAL #7b — NEVER sell the hedge whose short you could not buy back.
  2026-10-08, variant B (the LIVE paper seat), entry #6 put side: the stop fired,
  EMERGENCY-001 failed to buy back the short put (conid 926792465) after 5
  attempts and raised CRITICAL — **and the close loop then sold the protective
  long at $8.20 anyway**. That converted a defined-risk 7735/7730 vertical into
  a **NAKED short 7735 put** for the ~2.5h to expiry while SPX fell through
  7746. POS-003 then showed the broker at **-4 against an expected -7**, so B sat
  short ~3 contracts with no hedge at all, and raised Position Mismatch at
  13:32 / 14:33 / 15:33. It settled clean at 21:46 (+$52.30 on the day, account
  flat) — but only because expiry arrived, not because anything caught it.
  FIRST `CRITICAL #7` in the project's history (EMERGENCY_CLOSE_FAILED itself
  has fired on 2026-09-24 and 2026-10-08 in the IBKR era; the naked outcome had
  never happened before).
  FIX: in `_execute_stop_loss`'s close loop, a `long_*` leg is NOT closed when
  its side's SHORT close failed. The long is the only thing capping the loss
  while the short is live, so its premium is not ours to take.
  `positions_to_close` is always `[short, long]` for ONE side, so by the long's
  turn `short_close_succeeded` already reflects the real outcome; it starts
  False whenever a short leg exists, so a short that was never even attempted
  (no conid) also holds the hedge — fail closed. Dry-run and naked-by-design
  sides (no short leg, e.g. the strangle) are unaffected.
  ⚠️ The fix had to go in `base_strategy`, NOT `strategy.py`: HydraStrategy
  OVERRIDES `_execute_stop_loss`, but with `short_only_stop=False` (B's live
  setting) it **delegates to super()**, so the base loop is the one that runs.
  The `short_only_stop=True` branch has its own loop that closes only the short
  and therefore has no hedge to wrongly sell. 8 tests + a negative control that
  restores the 10-08 behaviour and fails 3 of them.
- 2026-10-09 QUOTE CACHE TTL 2.0 -> 5.0s. At 2s the live hit rate was 31.3%,
  against a corrected simulation of 30.0% — so the cache was behaving exactly as
  built and the original **65.7% projection was the thing that was wrong**: it
  counted HTTP GETs, but each `get_quote` fires an unconditional priming GET
  plus warmup polls, so one logical index read costs **3.13 GETs** and 72% of
  them happen BELOW `get_quote` where no cache above it can see them.
  Re-measured on logical calls, 5s lifts the hit rate to **50.2%** and index
  traffic from 1.68 to **1.11 GETs/s**; each hit now avoids ~3.1 IBKR calls, not
  1. Fastest consumer is the heartbeat at 10s x pacing (20-25s), so 5s stays
  several times fresher than its reader. Still a restart-only env knob; 0
  disables.
- 2026-10-08 BROKER-SIDE UNDERLYING-QUOTE CACHE — the rate gate was saturated by
  eight strategies re-reading two numbers.
  MEASURED, over 30 minutes of RTH: SPX (416904) and VIX (13455763) were
  **74.2% of ALL snapshot traffic** (2,426 + 2,644 of 7,132 requests across just
  24 distinct conids) — VIX alone at 1.47 req/s for a single quote. That held
  the shared IBKR rate gate at **~98% of its 5/s cap** with ~5 requests
  permanently queued, putting **~1s of added delay on EVERY broker call**,
  including the vigilant stop reads that are deliberately exempt from pacing
  BECAUSE they are safety-critical. Two independent 180s RTH samples agreed at
  1,023 ms to the millisecond — the signature of a queue at steady state, not a
  burst. It is the most likely source of the 71 broker timeouts on 2026-10-06.
  FIX: a short-TTL per-conid cache in `IBClient.get_quote`, TTL from
  `CALYPSO_BROKER_QUOTE_CACHE_S` (default 2.0s; **0 disables**, and the broker
  unit sets it explicitly so it can be turned off with a restart and no deploy).
  Simulated on the real traffic: 2s removes **65.7%** of snapshot calls
  (3.96/s -> 1.36/s), taking the gate to ~48% of cap and collapsing the queue.
  ONLY conids resolved as a NON-OPTION are eligible, recorded in
  `_underlying_conids` at both `qualify_contract` return sites. **Option legs are
  never cached** — `get_quote` also serves the traded legs (`_read_option_quote`,
  which gates on the 6509 realtime flag) and the credit gate, where staleness
  changes a decision. Underlying reads feed the ~10s x pacing heartbeat, so a
  2s-old price is far fresher than the consumer already tolerates.
  SAFETY PROPERTIES, each pinned by a test with a negative control: an option
  leg is never served from cache; a DATALESS row is never stored (one transient
  metadata-only snapshot must not be amplified across the fleet for the TTL —
  that is what the warmup poller exists to ride out); the cache is cleared on
  disconnect IN LOCKSTEP with `_conid_cache`/`_underlying_conids` so a dead
  session's prices cannot outlive it; both the store and the hit path hand out
  COPIES; `fresh=True` always bypasses; an unparseable TTL fails to OFF rather
  than guessing. Hit rate + TTL + eligible-conid count publish on broker
  `/health` as `quote_cache`, beside `rate_gate`.
  ⚠️ The copy-on-HIT control did NOT bite at first — mutating the MISS result
  proves nothing, because the STORE already copies. It took two consecutive
  HITS with a mutation between them to exercise the hit path. A control that
  passes is not evidence until you have seen it fail.
- 2026-10-07 TWO LOG/CONFIG DEFECTS FROM THE PRE-MARKET SWEEP (no behaviour change
  to any SPX variant).
  (1) THE BREACH ADVISORY NAMED THE WRONG STOP, ~2,200 TIMES. The Brandon
      advisory logged "NOT acting; credit+buffer stop is primary" — hardcoded.
      That is RIGHT on un-migrated C (narrow_spread_stop.enabled=false,
      shadow=true: a shadow never acts) and WRONG on the live seat B, which has
      had enabled=true/pct_of_width=0.4 since the 2026-07-24 swap, making the A2
      40%-of-width trigger the acting stop. It also fired on EVERY ~11s tick for
      as long as a breach persisted: 825 lines on 2026-10-05, 1,214 on 09-24,
      2,221 in all — which buried every other WARNING in the file (it is why a
      WARNING histogram was needed to find anything else at all).
      FIX: `HydraStrategy.acting_stop_label()` mirrors the A2 decision site and
      is what the message now prints, so B reads "A2 %-of-width (40% of width)"
      and C still reads "credit+buffer". The advisory logs ONCE per breach
      episode, rolls up every ADVISORY_REPEAT_SECONDS=300 with the suppressed
      tick count, emits one INFO summary when the episode ends, and re-arms for
      the next episode. Per-(entry, side), so both wings stay visible.
      The dedupe store is resolved LAZILY and DEFENSIVELY: these helpers run
      inside the stop-loss monitoring loop and an AttributeError from a logging
      helper is the "bot frozen, stop loss not firing" mode. Two PRE-EXISTING
      tests caught that by building the strategy via `__new__` — the fix went
      into the production code, not the tests.
  (2) THE SPY VARIANTS ASKED IBKR FOR A "SPY INDEX". `_read_index_price`
      hardcoded `sec_type="IND"` for BOTH the underlying and the volatility
      symbol. E and H trade SPY (an ETF), so the spot read resolved only by
      falling through to the first search candidate, logging
      `qualify_contract(SPY, IND): 3 underlying candidates ... picking first`
      (13 times since 10-01). E's own docstring says that read "never resolves a
      SPY spot" and E carries an OHLC-backfill workaround built around it.
      FIX: the sec_type is resolved PER SYMBOL — the underlying uses
      `underlying_sec_type`, everything else (VIX) stays IND. That distinction is
      the point: VIX is a real cash index on every variant, so one blanket config
      key would have fixed the spot read and broken the VIX read.
      `sec_type` is accepted as a LEGACY ALIAS because variant E has carried
      `"sec_type": "STK"` since it was written and NOTHING read it — a key that
      looked meaningful and was inert — so E is now correct with no config edit.
      H gets `underlying_sec_type: "STK"`. Default is IND, so A/B/C/D/F/G are
      byte-identical; a test asserts the resolution for all seven shipped configs
      and that no variant trades SPY as an index.
  Five negative controls, each verified present on disk before running: the
  hardcoded stop claim (3 tests fail), no-dedupe (4), hardcoded IND (2), H's
  config flipped back to IND (1), and the non-lazy store (2). 5,737 tests pass.
- 2026-10-06 METRICS-EPOCH `pre_epoch` ARCHIVED THE WRONG NUMBER (schema 1 -> 2).
  `_archive_pre_epoch_metrics` stored the PRE-REBASE LIFETIME under
  `pre_epoch.cumulative_pnl` while `pre_epoch.days` counted only the PRIOR days,
  so the archived block described the retired era with a total that also
  contained every post-epoch day. Measured on all four epoch variants the same
  evening B/C/D rebased, and it reconciles exactly (era + live = headline):
      variant  archived headline        TRUE retired era
      B        +$17,609.37 / 46 days    +$19,429.47 / 55 days
      C         -$6,879.03 / 19 days     +$2,899.30 / 23 days   <- SIGN ERROR
      D        -$10,221.30 /  1 day      -$3,827.00 / 18 days   <- "1 day"
      E           -$185.90 / 67 days       -$185.90 / 72 days   <- coincidence
  C's block says the retired era LOST $6,879 when it MADE $2,899; D's invites a
  -$10,221-per-day reading of an era that lost $3,827 over 18 days.
  WHY IT SHIPPED UNNOTICED: E was the only user until today and E's post-epoch
  total is exactly $0.00, so lifetime == era by accident. The unit test was blind
  for the same reason — its fixture set `cumulative_pnl` to the PRIOR sum (-109)
  instead of prior+post (-79), so both behaviours produced the same -109 and the
  assertion could not tell them apart. A fixture whose totals do not add up
  cannot catch an accounting bug.
  FIX: `cumulative_pnl` is now the retired era's OWN sum; the old value is kept
  as `lifetime_pnl_at_archive`; `schema: 2` distinguishes the two meanings; the
  METRICS-EPOCH log line prints both and says "recorded days". Fixture made
  internally consistent + a dedicated negative control (reintroducing the defect
  fails 3 tests on `-79.0 == -109.0`).
  SCOPE: this field has NO READER — not the dashboard, not the backend, not the
  agents — so nothing computed on it; the harm was to a human reading the block.
  The fix is INERT for every current variant because the archive is idempotent:
  B/C/D/E will never re-archive, so it only applies the next time an epoch is
  set. The four blocks already on disk remain schema 1 and are NOT repaired in
  place: each bot holds its block in memory and would overwrite any file edit at
  the next settlement, so the true era sums are recorded here and in CLAUDE.md
  instead, which is where they are actually read.
- 2026-10-06 VARIANT B's LIVE RECORD CHANGED SIGN (measurement, no code change).
  Re-measured against `daily_summaries` after the epoch rebase: live era (since
  the 2026-07-24 swap) is **-$1,820.10** over 53 days, mean -$34.34, SD
  $1,342.95, **t = -0.19**, win 47.2% all days / 65.8% traded. CLAUDE.md had
  **+$6,476.60 and t = +0.83**. t = -0.19 means the edge is indistinguishable
  from zero, NOT that B loses money; ~6,100 days (~24 yr) would be needed for
  |t| = 2. The entire positive record is ONE MONTH: August +$5,373.20 against
  -$7,193.30 for everything else; October -$6,494.35 in 4 days. Excluding
  October the era is +$4,674.25, t = +0.59 — the sign depends on which weeks are
  included. Do not tune on it.
- 2026-10-04 STALE SESSION-OPEN PRINT — a single tick corrupted a LIVE skip path.
  IBKR can serve the PRIOR DAY'S CLOSE as the first regular-session print, flagged
  6509='R' (real-time), so the existing Z/Y/N freshness gate does not catch it. Because
  that tick is both the FIRST and an extreme, it set spx_open AND an extreme in one go.
  Measured on 3 of 24 trading days: G 2026-10-02 took 7666.45 at 09:30:03 with the next
  tick 10s later at 7735.76 (+69pt); A 2026-09-10 took a +41.6pt one; D 2026-09-11
  recorded spx_open = 0.00. G's day became day_range 53 -> 88, day_type chop -> TREND,
  realized_volatility 8.5 -> 16.4.
  NOT just an analytics problem: `_check_whipsaw_filter` is a live entry-skip path on B
  and reads spx_high-spx_low, while `_expected_daily_move()` is built from spx_open. For
  a stale-LOW open both errors push the same way — toward falsely SKIPPING entries,
  roughly 1 day in 8 by lottery (whichever variant polls first at 09:30:0x).
  THE FIX. The value cannot be screened on arrival — it IS the prior close, so there is
  nothing to compare it against. A second independent read is the only discriminator, so
  the first regular-session tick is held as a CANDIDATE and promoted only once the next
  tick agrees within tolerance; otherwise the newer tick becomes the open and the
  candidate is discarded from OHLC ENTIRELY (it never reaches spx_open, high or low).
  TOLERANCE IS MEASURED, not guessed: n=138 variant-days, |2nd-1st|/1st is p50 0.020%,
  p90 0.056%, p99 0.131% on legitimate days against 0.528% and 0.904% for the two known
  stale prints — a 4x gap, so any tolerance in 0.20%-0.50% rejects exactly those 2 of 138.
  Default 0.30% (`session_open_corroboration_pct`). Cost of a false reject is one poll of
  open-capture latency; no variant enters before 09:45. 17 tests + a behaviourally-verified
  control that reproduces the exact 2026-10-02 corruption. Six existing tests pinned the
  old single-tick capture and were updated (one had fed a 0.43% jump between consecutive
  ticks, which the p99 of 0.131% shows is not a realistic sequence).
- 2026-10-04 MKT-047 LOST ITS OWN SLIPPAGE — `quoted_mid = X if X else None` conflated a
  spread value of 0.0 with a MISSING one, and 0.0 is the most common value at an EOD
  flatten because a deep-OTM side really is worthless there. So `quoted_mid_at_stop` and
  `slippage_on_close` were NULL on 8 of 27 live-era `early_close` rows (30%) while
  `stop_loss` was 0 of 17 complete — a stop never fires at a spread value of 0. MKT-047
  is the DOMINANT exit path (27 rows vs 17) and exit slippage is an open money question,
  so the hole was in the measurement itself. Same falsy-zero bug the `net_pnl` block two
  lines below records fixing on 2026-07-14; it was simply never applied to these lines.
  Both operands now test `is not None`: 0.0 close against 0.0 mid is zero slippage, which
  is a RESULT. 5 execution tests against a real DB + a verified control.
- 2026-10-04 RATE GATE RECORDED NOTHING — `_RateGate.acquire()` computed its wait and
  slept on it with no counter, log or metric, so gate-induced delay was invisible (a full
  day of the live seat's log yields only a startup "pacing multiplier" banner). That made
  B7 (gate 5 -> 7) undecidable: its justification is that queuing measurably delays work,
  especially between closing leg 1 and leg 2 of a stop where slippage averages +$195.
  Now accumulates acquisitions / waited / total_wait_s / max_wait_s under the EXISTING
  reservation lock (held microseconds; no new lock), exposed as
  `IBClient.rate_gate_stats` and published on the broker's /health — the gate lives in
  calypso-broker, so a strategy-side reading would always be empty. Purely additive
  (68 insertions, 0 deletions), so no P7 finding is reopened. 13 tests.
- 2026-09-27 EOD flatten cushion settled at 20pt (was briefly 25pt the same day; 10pt before).
  25pt was deployed and REVERTED within hours because the argument for it was wrong, and the
  error is worth recording: "insure a tail the sample does not contain" does not apply here,
  because B's spreads are DEFINED-RISK — the loss is bounded by width at 5 x 100 x 7 =
  $3,500/side whether SPX moves 21 points or 60. There is no fat tail for the cushion to
  insure, so the marginal 20->25 step is pure expected cost.
  THE NUMBERS (B's own ticks, 45 live days; plus an earlier 84-day study):
      final-10-min SPX move: median 3.89pt, 90th pct 11.02pt, max 16.80pt (84-day max 18.4pt)
      exceeds 10pt on 8 of 45 days = 17.8%  <- why 10pt was too narrow
      20-25pt band: ZERO observations across 129 combined days
      cost 10->20: +$735 / 32 traded days   ·   cost 20->25: a further +$210 (~$1,600/yr)
      expected protection bought by that last 5pt: ~$112/yr  -> about 14:1 against
  So 20pt: covers every final-10-min move ever recorded, and stops paying for a band with no
  observations behind it. Applied to a/b/c/bm.
  WHAT ACTUALLY JUSTIFIES 20 is narrower than a tail story — the protection is CORRELATED with
  bad days (a short near its strike at 15:50 on a trend day is the same session other entries
  already stopped), so it trims the worst sessions specifically. Worth a premium while sizing
  up on a t = 0.83 edge; it does not justify padding beyond the observed range.
  ACCEPTED WEAKNESS, stated not hidden: 20pt clears the 18.4pt observed max by only 1.6pt
  (8.7%) — a threshold near its sample max, the pattern criticised elsewhere in this project.
  Accepted because the loss is width-bounded, so being wrong is capped. The genuine gap is
  different in kind: the cushion is REGIME-BLIND. It is a fixed point value while the
  final-10-min move scales with VIX; B's sample averages VIX 16, and at VIX 30 neither 20 nor
  25 is adequate (~40pt would be). B has never traded above VIX 19. VIX-scaling is the proper
  fix and is PRE-REGISTERED with a decision rule in docs/NEXT_STEPS.md — deliberately NOT built
  during the config freeze. Reasoning + the cost table: docs/GO_LIVE_MASTER.md 2-quater.
- 2026-09-27 H1 BREACH INVESTIGATED — it is not a bug, and automating the fix would
  have LOST money. Documentation + a reproducible measurement; no behaviour change.
  The 2026-09-21 session breached both H1 (−$441.17/contract vs −$400) and H3 (3 stops
  vs >=3). Two things were checked: whether an automated halt exists, and whether it
  failed.
  FINDING 1 — there is no automated halt. `_is_daily_loss_limit_reached()` is wired
  (base_strategy MULTI-005, and it correctly stops NEW entries while continuing to
  monitor open ones) but HydraStrategy stubs it to `return False`. H1-H10 are entirely
  MANUAL criteria, enforced by an operator running `systemctl stop`.
  FINDING 2 — un-stubbing it would have cost money. Measured across B's whole 32-day
  live era (scripts/halt_criteria_counterfactual.py, added here):
      halt at −$400/contract OR >=3 stops -> 1 entry blocked, on 1 day
      halt at −$600/contract OR >=3 stops -> 0 entries blocked, EVER
  The single blocked entry was 2026-09-24 e#7, which collected $280 and never stopped.
  Net effect of automation: **−$280 over 32 days.**
  WHY, and it is the schedule not the thresholds: a daily-loss halt's only lever is
  refusing to open NEW entries, and B's grid runs 09:45-12:45, so entries finish before
  the afternoon in which losses accumulate. On 09-21 the threshold was crossed at 13:19
  — 32 minutes AFTER the last entry (12:47). Even a perfect H1/H3 would have blocked
  nothing on the day it was breached, and e#7 (the entry a harsher rule would have
  stopped) made +$70.
  CORRECTION: an earlier note in GO_LIVE_MASTER said "no review is recorded" for the
  breach. That was WRONG — a detailed review was recorded 2026-09-22 inside
  LIVE_HALT_CRITERIA.md, including why a "1.6x the worst observation" threshold is
  guaranteed to break whenever the sample grows a new tail, plus two replacement
  options. What is actually open is the operator's Gate-9 CHOICE between them.
  Recommended: Option A (structural) — H1 = max_sides_tolerated x $200 = −$600/contract,
  making H3 the binding trigger and H1 its dollar shadow; self-consistent and stable as
  the sample grows, unlike a "worst observed" rule.
  ALSO: `max_daily_loss_percent` is DEAD CONFIG — assigned in base_strategy and read
  nowhere (verified repo-wide). It reads as a live 2% daily limit; there is none. Both
  it and the stub now carry comments saying so, so a future reader does not mistake
  either for a guard. What actually bounds a single session is the A2 %-of-width stop
  ($200/contract/side, structural) — it saved $6,200 on 09-21.
  No code behaviour changed. Docs + comments + one analysis script.
- 2026-09-27 CONFIG FREEZE + three pre-freeze safety corrections (b, c, bm).
  B carries 154 free parameters against 32 live trading days, and its live edge is NOT
  statistically distinguishable from zero (mean $137.81/day, SE $166.36, t = 0.83). The
  headline Sharpe decayed 4.96 (n=9) -> 4.33 (n=25, where "3.99" was recorded) -> 2.37
  (n=32) — but the daily MEAN was flat across halves ($208.74 vs $196.05 at VIX 16.01 vs
  15.70) and removing 2026-09-21 alone restores 3.97. Nothing degraded; the VARIANCE
  estimate got honest when a tail day arrived. So August's 4.96 was a shorter sample, not
  a better config, and reverting to it would be the overfitting error itself.
  FREEZE RULE: "would I make this change if the P&L had come out the other way?" Yes ->
  fix (always permitted). No -> tune (needs a pre-registered decision rule). Note these
  come apart from the STATISTICS: any change to money behaviour resets the sample, bug
  fixes INCLUDED — rung pricing was a legitimate fix and it moved fill quality $59.91/entry.
  THE BINDING CONSTRAINT IS DEFECTS, NOT TUNING. Commits to B's live money path per week
  since go-live: 2,1,2,3,8,7,10,20,10,18 — accelerating. 30 change-days out of ~45 trading
  days, median gap 1 day, longest clean stretch 9 calendar days. The measurement clock
  therefore starts after 15 consecutive trading days with NO economics-changing commit —
  never yet achieved, and that is the real gate. t = 2 needs ~179 traded days (~9 months).
  THREE CORRECTIONS, all passing the fix-vs-tune test, all negative-controlled:
  (1) eod_flatten.skip_otm_pts 10 -> 25pt. The 2026-08-18 audit judged a TAIL guard by its
      win rate in a sample with no tail event (0/19 is fire insurance in a year the house
      did not burn). The number that settles it was already in the comment above the knob:
      the 84-day max final-10-min move is 18.4pt, so 10pt sat BELOW the largest move already
      observed. A needless flatten costs ~$42; one short settling ITM on B is $3,500/side,
      and 2026-09-21 put three call spreads at/through the long strike at once. 20pt was
      itself set AT the sample max (8.7% margin) — same error, milder. 25pt gives ~36%.
  (2) MKT-043 calm-entry keys REMOVED. Fired zero times in 101 days. Removed because a path
      that has never executed and only arms in a crisis is not protection, it is untested
      code — the same class of thing as the over-fill check found dead earlier the same day.
      No `enabled` flag exists (the gate is "all three keys present"), so removing them IS
      the off switch, and it is behaviourally a no-op.
  (3) vix_regime.max_entries [7,7,7,7] -> [7,7,3,1] on b and bm. B has never traded above
      VIX 19.0 — zones 2/3 have ZERO observed days. It compounds: above VIX 22 Brandon
      widens 5pt -> 10pt, doubling the A2 stop to $2,800/side while the count stays at 7
      = $39,200 theoretical daily max in a regime never observed. The cap holds DOLLAR
      exposure flat across the width doubling. Zones 0/1 deliberately unchanged at 7 —
      freezing means not re-tuning what has been running.
  bm (REAL MONEY) had inherited B's 10pt cushion and uncapped [7,7,7,7] by copy-and-forget;
  a test now pins bm to B on every frozen safety knob, and that bm stays dry_run=true.
  Protocol, unfreeze triggers, and the open H1-breach-with-no-review item:
  docs/GO_LIVE_MASTER.md section 2-quater.
- 2026-09-27 A2 RE-CHECKS AFTER THE BOOK SETTLES — the over-fill correction was
  almost certainly a no-op in production, and this is what makes it real.
  `_correct_over_fill` read positions the INSTANT a leg returned. IBKR's position
  endpoint lags a fill by up to ~20s — measured 2026-09-25, when it still reported
  qty 7 after a confirmed 7-lot sale and only cleared ~20s later. During that lag
  the book looks like it moved LESS than we asked, which is exactly the shape the
  lag-safe guard declines to act on. So the check reliably answered "incomplete
  fill, not my job" in the one scenario it was written for, and the over-fill
  survived to be found ~27 minutes later by POS-003 — which only ALERTS, it does
  not flatten. That is the 2026-09-25 incident verbatim: the orphan sat from 12:06
  until a human flattened it at 13:36, by which time the call had decayed
  $4.00 -> $2.55.
  THE FIX. A lag-shaped decline (or a failed strict read) now PARKS the expectation
  instead of dropping it, and `_sweep_deferred_fill_checks()` re-runs the identical
  arithmetic on a later monitoring tick, once the book has settled
  (`fill_verify_settle_s`, default 45s against the ~20s measured lag — 2.25x, so the
  threshold is not sitting on its own sample maximum). Hooked into
  `_run_strategy_check_internal` AHEAD of `_update_market_data`, so a stale-SPX or
  data-freshness bail cannot skip it; no variant overrides that method, so all eight
  inherit it (the B4 coverage hole, deliberately avoided — and pinned by a test that
  scans every strategy module for an override).
  DISCIPLINE. At most one parked check per conid, newest wins: a conid is shared
  (IBKR merges at (conid, side)) so a later leg supersedes an earlier expectation.
  The deferred re-check may not re-park — it reads a settled book, so its answer is
  final and a self-renewing entry would re-fire every tick forever. Anything older
  than 600s is DROPPED with a warning rather than traded on, because by then the
  baseline is no longer trustworthy. The sweep cannot raise, and it touches the
  broker only when something is actually due. The reduce-only invariant is unchanged
  and carries onto the deferred path: a correction may only ever REDUCE net exposure.
  17 tests, five of them negative controls — removing the park, the settle delay,
  the no-re-park rule, the reduce-only half, or the tick hook each fails a specific
  test. The reduce-only control needed THREE attempts to become sighted: the obvious
  cases all exit earlier at `abs(excess) < 1` or on the lag condition and never reach
  the guard at all.
  NOT CHANGED: POS-003 stays alert-only. It fires on UNTRACKED conids, where we have
  no expectation to compare against and auto-flattening could close something
  legitimate. It remains the last net, and it works — it is what caught 09-25.
- 2026-09-27 FLATTEN PRICE P&L — the last "NOT separately tracked" gap closed.
  `_flatten_accumulated_partial` booked COMMISSION ONLY and admitted it in its own log
  line: *"market-order slippage on this round trip is NOT separately tracked"*. That
  slippage is real money — the partial was a genuine broker fill on the way in and a
  MARKET order on the way out, so the round trip almost always loses the spread — and
  none of it reached the books.
  * Booked AGGREGATE-ONLY and recorded as unattributed, identically to
    `_unwind_partial_entry`. Keeping the two consistent is what lets the settlement
    RECONCILE identity hold on a failed-entry day; booking it per-entry, or forgetting
    the accumulator, would re-open the drift A1 closed. Both are controls.
  * All THREE rung-loop call sites now pass the blended open price
    (`weighted_fill_sum / filled_so_far`), with a test that fails if a future site
    forgets — the booking is worthless if the caller supplies no price.
  * Degrades to commission-only when either price is missing, rather than inventing one.
  Tests: `tests/test_flatten_partial_price_pnl_2026_09_27.py`. Full suite 5,136.
- 2026-09-27 A2 EXTENDED TO THE ENTRY PATH — the same race, the third time.
  The cancel/fill race bites when OPENING a leg too. On 2026-09-24 the rung loop
  cancelled a partial at 5/7, two more filled in the gap, the escalation bought the 2 it
  believed missing, and the account ended up LONG 9 where 7 were intended — proven by
  the residual's avgPrice ($0.3008, the cancelled rung's $0.30 lot, not the escalation's
  $0.25). I sized it at "~$60" and deferred it; the identical race on the EXIT path then
  cost ~$4,200. Same bug, same arithmetic, so both paths now share `_correct_over_fill`
  (renamed from `_correct_over_close`) and the entry path checks at all THREE exits:
  leg-whole, flatten-partial, and failed-all-rungs.
  * 🔴 **The guard's invariant was WRONG and two tests found it.**
    - The original sign test (`excess * delta <= 0`) skipped whenever `delta == 0` —
      i.e. precisely the nastiest case, a leg that reports NOTHING filled but actually
      did, which is the 09-24 shape. An entry-path test caught it.
    - Replacing it with "never increase exposure" alone then re-broke a close test:
      **IBKR's position endpoint LAGS a fill** (09-25: still reported qty 7 after a
      confirmed 7-lot sale, clearing ~20s later). Lag makes the book look like it moved
      LESS than it did; it can NEVER invent contracts we did not trade. So "moved more"
      is trustworthy evidence and "moved less" is not — acting on the latter would close
      a position a SECOND time on a stale read.
    - Final rule needs BOTH, and neither subsumes the other:
        `abs(actual_delta) > abs(delta)`   (lag-safe: only act on "moved MORE")
        `abs(expected) < abs(qty_after)`   (a correction may only REDUCE exposure)
      Each has its own control; the exposure guard's case (short 10, buy 7, broker -1)
      passes the lag check yet would enlarge the position.
  Tests: `tests/test_entry_over_fill_2026_09_27.py`. Full suite 5,128 passed.
- 2026-09-25 DASHBOARD — the day's headline no longer hides failed-entry P&L.
  On 09-24 the live card read **+$3,565** while the strategy had **LOST $2,430**: a
  broken entry (legs filled, entry aborted, legs unwound) happened to unwind into a
  headline-driven melt-up for **+$5,995**. Answering "why is this positive?" took a full
  day of forensics — and the next day the identical broken entry lost $468. One opaque
  number cannot tell those apart, and only one of them is the strategy's own result.
  * `/api/strategies/{id}/snapshot` summary now carries `unattributed_pnl` (the
    failed-entry component, from `daily_state.failed_entry_unattributed_pnl`) and
    `trading_pnl` (net minus it). History already carried it — the daily-summaries
    reader is `SELECT *` and the column was back-filled for the 5 affected days.
  * `DailyPnLCard` renders a two-line breakdown under the hero figure, **only when the
    component is non-zero**, so an ordinary day looks exactly as it did.
  * `net_pnl` KEEPS its existing meaning — this adds a breakdown, it does not redefine
    the number people already read. Pinned by a control.
  Tests: `tests/test_failed_entry_split_in_summary_2026_09_25.py`. Frontend typecheck +
  production build clean. Full suite 5,117 passed.
- 2026-09-25 OVERFITTING PASS — thresholds set with MARGIN, not at the boundary.
  Operator asked what was overfit. Answer: my own constants. Each was placed AT the
  highest number its sample happened to contain, which is fitting to one observation.
  * **Exit budget 25s -> 30s.** The walk was 45 -> 10 -> 15 -> 25 -> 30. 15s was set
    from 15 fills with a measured max of 12s, and the very first stop under it raced an
    order still live past 20s. The only hard facts are that 45s never raced and 20s did,
    so the value belongs INSIDE that range with room — not just above the last thing
    that broke.
  * **Leg budget 150s -> 185s.** 150 sat **2 seconds** (1.4%) above the slowest leg that
    ever filled (148s) — fitted to a single observation; any good leg at 160s would have
    been killed. The two populations leave a **74-second gap** (148 -> 222) that nothing
    lands in, so the honest choice is its midpoint: ~37s of headroom on BOTH sides.
    Verified to keep both properties — zero good legs aborted, both doomed legs caught.
  * `floor > ask` (n=6) is left as-is: the sample is thin, but the criterion is
    arithmetic (a sell above the best offer cannot trade) rather than statistical, and
    its failure mode is declining an entry that failed 2-for-2 anyway.
  Full suite 5,110 passed.
- 2026-09-25 A2 — OVER-CLOSE DETECTION, after the race cost the live seat a position.
  A CRITICAL orphan alert fired at 12:33: **LONG 7 x SPX 7750C that HYDRA did not
  track**. It was E#3's SHORT call. Its stop had to buy 7 back:
      12:05:54  BUY 7 @ $9.60  attempt 1
      12:06:14  "did not fill" -> cancelled after 20s
      12:06:22  BUY 7 @ $8.80  attempt 2 -> filled
  Short 7 -> LONG 7 means **14 were bought**: the cancelled order filled in the gap
  between the cancel being sent and the exchange acting on it. The strategy had cleared
  its conids and believed the leg closed, so nothing managed the result; by the time it
  was flattened manually the call had decayed $4.00 -> $2.55.
  ⚠️ **I shipped B3 (45s -> 15s) that morning having explicitly flagged this exact race
  as something the change would make more frequent. It bit on the first stop.**
  * `_correct_over_close` compares the broker's ACTUAL change at the conid against the
    INTENDED one and undoes only the difference. A DELTA, not "did we end up flat",
    because a conid is not one entry — IBKR merges at (conid, side) and **74% of B's
    days have two entries sharing a strike**, so ending long after closing a short is
    often correct. Sound because the bot is single-threaded.
  * **ONE-DIRECTIONAL: it can only ever undo trading TOO MUCH, never "finish" an
    under-close.** An EXISTING close test found this — its rig yields an empty position
    read, giving qty_before 0 / expected +7 / actual 0, and the first version would have
    BOUGHT 7 more contracts on a read that told it nothing. A safety net must not be
    able to OPEN a position. (Fourth time the full-suite gate has caught something the
    new code's own tests could not.)
  * Hardened against non-numeric broker data throughout: anything unparseable means
    "unknown" and it declines rather than trading.
  * **Exit budget widened 15s -> 25s.** The 15s came from 15 close fills (median 2s,
    p90 5s, max 12s). Today's cancelled order was still live past 20s — so that sample
    was too small to see the tail. 25s still beats the old 45s by 20s; the correction,
    not the timeout, is the real defence.
  Tests: `tests/test_over_close_correction_2026_09_25.py`. Full suite 5,110 passed.
- 2026-09-25 GUARD-FLOOR-UNFILLABLE + the failed-entry backfill. Operator noticed B had
  "ANOTHER failed entry". Measured: **5 failed entries in 8 retained days, EVERY ONE on
  a SHORT leg** (3x short call, 2x short put), never a long. Cost excluding one lucky
  windfall: **-$739.70 / 8 days ≈ -$92/day**, against a mean day of ~$229.
  * **Mechanism** (09-25 11:15-11:23): the credit gate passes ONCE at 11:15:46, then the
    legs take minutes — the short put was first attempted at **11:20:46, five minutes
    later**. The paired long is already bought, so the floor (long + min credit) is FIXED
    while the market moves. It fell, and the floor ended up $0.15 ABOVE the offer. A sell
    limit above the best offer can only fill if the market comes back; that is arithmetic.
  * **Threshold MEASURED, not chosen**: on legs where a floor applied,
    `floor > ask` n=2 filled 0 (both failed entries) · `floor == ask` n=3 filled 2 (67%)
    · `floor < ask` n=1 filled 1. Hence strictly `>` — at the ask we are merely passive
    and usually still fill.
  * **Fires from rung 2**, not rung 1. The first attempt still rests at the floor: the
    market may come back, and `test_sell_limit_is_floored_not_the_low_mid` (2026-06-10)
    deliberately pins that a floored SELL is PLACED rather than skipped. ⚠️ **That
    EXISTING test caught my first version**, which aborted before placing anything —
    the third time the full-suite gate has caught something unit tests of new code could
    not see.
  * This does NOT rescue the entry (it is uneconomic, and the floor refusing to cross is
    CORRECT — crossing legs into a net debit). It saves the DRIFT: on 09-25 the long put
    fell ~$0.20 (~$140 on 7c) during the rungs after the floor went unreachable.
  * **DATA: back-filled `daily_summaries.unattributed_overlay_pnl` for 5 days**
    (09-15 -310, 09-18 -105, 09-22 -125, 09-23 +115, 09-24 +5995). Every drift matches a
    failed-entry unwind to the cent (drift + commission == the logged net), confirming
    A1 had been mis-attributing EVERY failed-entry day, not just 09-24. Residual now
    $-0.00. **Verified NO P&L number moved**: sum(gross) $44,722.07 and sum(net)
    $25,073.47 identical before/after, cumulative unchanged. Two WAL-safe backups taken.
  Tests: `tests/test_guard_floor_unfillable_2026_09_25.py`. Full suite 5,099 passed.
- 2026-09-25 RTH MEASUREMENT — B1 WAS ONLY A THIRD OF A FIX. The first market-open
  measurement after the 09-24 work, and it contradicted what I had reported:
      exchangerate  265 calls/10min (9% of budget)  — I had called this eliminated
      portfolio/    469 (was 904)                   — B2 worked, halved
      saturation    95% of seconds at the cap (was 85%)
  * **Root cause**: `currency_enabled` gates FX fetches at FOUR sites in
    `logger_service`, and B1 guarded ONE call site in the strategy. The live source was
    `log_performance_metrics` — no sheets-guard AND called every status tick from
    `main.py` on all eight variants. (`log_account_summary` DOES return early on
    sheets-off, so despite also running per-tick it was never a source; `log_trade` and
    `log_recovered_positions_full` lack the guard but are event-driven.)
  * **Fix at the capability, not the call site**: `currency_enabled` now requires a
    sink (`currency.enabled AND google_sheets.enabled`). Every consumer of the converted
    value builds a Sheets COLUMN (`pnl_eur`, `cumulative_pnl_eur`, `pos_pnl_eur`), and
    the conversion is a no-op on a USD account anyway. Guarding sites one at a time
    missed three of four; gating the capability cannot drift per-variant. Re-enabling
    Sheets restores it exactly — pinned by a control.
  * **Saturation ROSE to 95% and that is not a regression.** Freed capacity was
    immediately spent on market data (52% -> 71% of traffic), because the loop now runs
    more iterations. The outcome that matters moved the right way: **B's loop cadence
    went 33s -> 27s median**, i.e. ~18% faster stop checking. The gate remains the
    binding constraint, which makes B7 (raising it from 5 rps) worth more than I thought.
  * ⚠️ A test written for this fix was BLIND on first pass — it targeted
    `log_account_summary` and stayed green with the bug restored, because of that
    method's early return. Retargeted at `log_performance_metrics` and verified to fail
    under the restored bug.
  Full suite 5,093.
- 2026-09-25 CONVERGENCE PASS (audit-after, second round). NO new defects in the code
  shipped that day — but two of my own CLAIMS were wrong, and the correction matters
  more than the code.
  * 🔴 **B4's benefit is much smaller than stated.** Measured over 16 placements with
    per-leg detail: it touches **2 of them** and removes **145 seconds of blindness in
    total**. Median blind window UNCHANGED; worst case 558s -> 486s. It is cheap
    insurance against a pathological leg, NOT "a bound on the blind window" as the
    09-24 entry claimed. Kept (it is free), re-described.
  * ✅ **Hypothesis tested and REFUTED: the MKT-043 calm wait is not a blind spot.**
    It calls `_check_stop_losses()` every 10s inside the wait (an earlier "Bug #3 fix"),
    so it is monitored BETTER than the normal ~33s cadence — and in any case it has
    fired **0 times** in all retained logs. The heartbeat-gap measurement therefore
    stands as genuine blindness.
  * 📊 **Where the blind window actually goes**, which nobody had measured:
        pre-placement (init -> first order): median 40s, p90 69s, max 74s
        whole window                       : median 78s, p90 307s, max 558s
    ~HALF the median is pre-placement — GEX refresh, chain/quote fetches, credit
    estimation — all broker round-trips queued behind the saturated 5 rps gate. So
    **B1/B2 should shrink the blind window too**, not just stop-detection latency.
    Testable at RTH, not yet tested. The TAIL is legitimate slow fills (the 558s case
    legged in over three rungs per leg and SUCCEEDED) — only a between-legs stop check
    would help, and the merged-conid hazard makes that not free either.
  Mechanical checks all clean: no orphaned refs to the removed `_begin_placement_window`
  / `_placement_deadline_passed` / `_entry_placement_budget_s`; both exit-budget paths
  consistently 15.0 with the entry budget intact at 45.0; the reconcile dict is
  fire-and-forget so its new per-leg key breaks no consumer; `verify_broker_contract`
  PASSES against the live broker. Full suite 5,087.
- 2026-09-25 RESEARCH PASS on the five things I had left as caveats. Two were WRONG
  DEFAULTS, one open question CLOSED, one made answerable, one honestly unresolved.
  * **B3 default 10s -> 15s.** Measured over 15 close fills + 6 that never filled:
    latency median 2s, p90 5s, **MAX 12s**. A 10s budget cut 1 in 15 short for no gain;
    15s cuts ZERO and still detects a dead order 30s sooner than the old 45s. Cutting a
    live fill is not free — it re-places at a wider cross and adds a cancel that can
    race a late fill (the A2 class) — so the right default is the largest that costs
    nothing. (B4 was rescoped the same day for the same reason; see its entry.)
  * **BROKER-RECONCILE: the accumulation question is CLOSED.** The ledger figure does
    NOT accumulate across sessions — it read 0.0 at 03:26 ET the morning after a session
    that realized $4,108.43, which a cumulative counter could not. (An earlier 0.0 on a
    flat pre-market account had been recorded as "consistent but not proof" — correctly.
    Following a KNOWN non-zero session is what makes it decisive.) So the drift on all
    five recorded sessions is a REAL same-day disagreement.
  * **The drift itself is NOT explained, and the data to explain it was being destroyed
    nightly.** "Net of commission" fits exactly once (09-18, $1.13) and the drift then
    FLIPS SIGN (09-23 $+622 vs 09-24 $-543). Decomposing it needs per-position
    `realizedPnl`, which vanishes with the daily reset. Now captured at settlement
    (`BROKER-RECONCILE ... per-leg`), read RAW because `_read_open_positions` drops the
    qty-0 rows that are exactly the ones carrying it.
    ⚠️ One contradiction already visible and worth chasing: the single leg pair
    reconstructible from an intraday sample (E#4 7715/7720) came to IBKR -$1,504.58 vs
    ours -$1,470.00 gross / -$1,502.20 with commissions — so the PER-POSITION figure
    looks net-of-commission, which would make IBKR LOWER than our gross, while that
    day's AGGREGATE was HIGHER. Those do not reconcile.
  Tests: `tests/test_broker_reconcile_perleg_2026_09_25.py`. Full suite 5,082 passed.
- 2026-09-25 B4 RESCOPED — PER LEG, NOT PER ENTRY. Researching "is 150s safe?" showed
  the first version would have done real damage. Across all retained logs (60 placements
  with a known outcome, 59 leg placements):
      per-ENTRY 150s -> aborts 7 placements that SUCCEEDED (64% of the 11 that ran
                        long) — ~12% of entries turned into needless unwinds
      per-LEG   150s -> aborts ZERO legs that would have filled, catches BOTH doomed
  because the populations separate cleanly, with a gap nothing lands in:
      legs that eventually FILLED : median 16s, p99 148s, MAX 148s
      legs that FAILED all rungs  : median 222s, MAX 223s
  A slow ENTRY is usually several legs each filling normally; the pathology is a SINGLE
  leg grinding rungs that fill nothing — exactly E#6's Put 7630 (five rungs, 223s, zero
  filled). The 150s number was right; the SCOPE was wrong.
  * `entry_leg_budget_s` (default 150; `entry_placement_budget_s` still honoured as the
    alias). Clock starts at the leg's first attempt inside `_place_option_order_ib`.
  * Deliberately does NOT cap the whole entry. Four legs at budget is a worse
    theoretical bound, but a per-entry cap has a CERTAIN cost (aborting good entries)
    against a benefit never once observed to pay — no stop has ever been found late
    because of a blind window. Free win taken, speculative one declined.
  * The rescope also DELETES the 09-24 follow-up: `_begin_placement_window` in five
    variant overrides is gone, because a per-leg clock needs no per-variant wiring and
    cannot go stale. Five chances to forget a sixth variant, removed.
  * The `attempt > 0` guard is now structurally unreachable (the clock starts
    microseconds before the first check) — kept as defence in depth, and the test says
    so rather than pretending to control for it.
  Full suite 5,076 passed.
- 2026-09-24 B4-FOLLOWUP — THE PLACEMENT BUDGET NOW REACHES D/E/F/G/H. Found by
  auditing the shipped change rather than by a failure: D, E, F, G and H each fully
  OVERRIDE `_initiate_entry` and never call `super()`, so none of them started the
  placement window — B4 protected only A/B/C. **G matters most**: it is the
  undefined-risk naked strangle and it reaches the SAME rung loop via
  `_place_option_order`.
  * NOT a live bug: `_placement_deadline` is simply never set on those variants and the
    guard returns False when it is None (the `is None` check added while writing B4's
    controls is what makes that safe rather than accidental). But the protection did not
    reach them, which is not what B4 claimed.
  * Also recorded from the same audit, as NON-issues after checking: the exit path
    already cancels a timed-out close before retrying (so B3's shorter budget does not
    open a double-close), every position read that makes an irreversible decision is
    already `strict=True` (so B2's cache cannot serve one), `_process_expired_credits`
    can only ever be stale in the SAFE direction (positions do not reappear), and
    `log_position_snapshot` mutates nothing (so B1's early return drops no side effect).
  * One semantic widening worth knowing: A1's failed-entry P&L now also flows into
    `daily_summaries.unattributed_overlay_pnl`, a v13 column created for Brandon's
    overlay residual. Same meaning — "in the day total, on no entry" — but the column
    name now under-describes it.
  Tests: `TestEveryVariantStartsTheWindow`. Full suite 5,079 passed.
- 2026-09-24 A4 — A DRY-RUN EARLY CLOSE NO LONGER RECORDS THE FULL CREDIT AS THE RESULT.
  Found auditing every variant for the accounting class that bit B. F took a take-profit
  at 12:24:17; its state was right and its DB row was not:
      state realized_pnl            =  $92.50   (credit 167.50 - close 75.00)
      trade_stops.net_pnl           = $167.50   <- the CREDIT, not the P&L
      trade_stops.quoted_mid_at_stop =  $75.00  <- the cost, on the SAME row
  In dry-run there is no fill, so `side_close_cost` reaches `_record_stop_to_db` as 0 and
  it books `net_pnl = -(0 - credit)` — the full credit, as though the position closed for
  free. The callers (Ghauri's TP, Brandon's TP/breach) already correct the in-memory
  total by subtracting the pre-close MARK, but they run AFTER the write: the KNOWN GAP
  the `_eod_flatten_dry_run_correct` docstring records.
  * Substitute the same mark at the RECORD site only. `_book_early_close_side_pnl` keeps
    the raw cost, so each caller's own correction still applies exactly once (tested as
    a control — correcting both would double-subtract).
  * No-op on the live seat: a real fill makes `side_close_cost > 0` (also a control).
  * Dry-run-only by construction, but HOMER/HERMES/CLIO and the dashboard's
    Analytics→Stops tab all read `trade_stops`, so every dry-run variant's recorded
    history was overstating its take-profits.
  * `dry_run` is read via getattr — it is the first line in this method to touch it and
    callers exist that never set it. THREE EXISTING TESTS caught that, which is why the
    full-suite gate runs on every change.
  Tests: `tests/test_dryrun_early_close_db_row_2026_09_24.py` — drives the REAL
  `_close_entry_early` (an earlier draft replayed the logic and asserted on the copy,
  which would have stayed green against a gutted method). Full suite 5,074 passed.
- 2026-09-24 B4 — PLACEMENT BUDGET: BOUND THE WINDOW WHERE THE LOOP IS BLIND.
  `_handle_monitoring` runs ONE stop check and then calls `_initiate_entry`, which
  blocks the single-threaded loop until every leg places or is abandoned;
  `_check_stop_losses` is never called from inside the placement path. Measured on B
  over 42 placements: **median 65s, p90 405s (6.8 min), max 558s (9.3 min)** — roughly
  one entry in four blinds the bot for 5+ minutes.
  * On 09-24 Entry #6 spent 3.7 minutes on a SINGLE leg (Put 7630) over five rungs that
    filled nothing, because GUARD-FLOOR correctly refused to cross a price that would
    have inverted the vertical. The entry failed anyway and was unwound — so the whole
    8.2-minute blind window bought nothing, and it is what produced that day's stranded
    contracts and the +$5,995 unattributed booking (see A1).
  * `strategy.entry_placement_budget_s` (default 150s ≈ 2.3× the median, 0 disables).
    Exceeding it stops ESCALATING to further rungs, which lands in the existing
    "all rungs exhausted" path — that already flattens any accumulated partial and
    fails the leg. A well-trodden route, not a new one.
  * The FIRST rung of every leg always runs: refusing it would leave a leg unattempted
    while its siblings are filled — manufacturing the naked-leg state the unwind exists
    to prevent. Tested as a control.
  * Gated on `_entry_in_progress` as well as the timestamp, so a deadline left over
    from a finished entry can never abort the next one. Also tested as a control.
  * WHY NOT INTERLEAVE STOP CHECKS INTO PLACEMENT (the obvious alternative): a stop
    close fired mid-placement could land on a conid another leg is actively working,
    and **74% of B's trading days have two entries sharing a strike** (84 occurrences
    over 31 days; on 09-24 E#5 and E#6 both used conid 920688820). Those net at the
    broker. The deadline bounds the same exposure with zero re-entrancy.
  Tests: `tests/test_placement_budget_2026_09_24.py`. Full suite 5,068 passed.
- 2026-09-24 B3 — AN EXIT NO LONGER INHERITS THE ENTRY FILL BUDGET. On 09-24 E#5's call
  side stopped; the short call was covered in 4s, then the long call — riskless by then,
  the short already bought back — was offered at a correctly-marketable price, sat the
  FULL 45s budget unfilled, and attempt 2 filled $1.20 lower. ~$560: the largest exit
  slippage in B's history (25 stops since 2026-07-24 — mean $43.10, total $1,077.50).
  * The 45s came from `min(30 + 3*(qty-1), 45)`, which the 2026-06-08 partial-fill
    forensic calibrated FOR ENTRIES (a 7-lot legging in needs poll time; ORDER-010 fills
    any remainder). An exit has the opposite economics — the position is moving against
    us, or is a decaying riskless long — so waiting costs money at the rate of the tape.
  * `_place_leg_order(is_exit=True)` selects `strategy.exit_fill_timeout_s` (default
    10.0, floored at 1.0) instead. Typical closes fill in 2-5s, so this returns ~35s of
    dead wait per missed attempt. The ENTRY budget is untouched and tested as a control.
  * Tagged at all three exit sites: `_close_leg_order`, `_place_marketable_close` (the
    one that cost the $560) and `_flatten_accumulated_partial`. Each has its own
    propagation test, so a future exit path that forgets the flag fails loudly.
  * Safe to re-place sooner because `_close_position_with_retry_ib` re-checks the broker
    position with `strict=True` before every attempt after the first — a cancel that
    raced a fill ENDS the close instead of double-closing. (That strict read also
    bypasses the B2 cache by construction.)
  * The BrokerClient HTTP read timeout derives from `timeout_seconds`
    (`max(default, budget + 10)`), so the transport stays consistent automatically.
  Tests: `tests/test_exit_fill_timeout_2026_09_24.py`. Full suite 5,057 passed.
- 2026-09-24 B2 — POSITION-READ MICRO-CACHE (~3s TTL). `portfolio/<acct>/positions/0`
  was **32% of the broker's shared IBKR request budget** — 904 calls in a 600s window —
  on a gate measured **85% saturated**, which is what stop DETECTION queues behind. All
  three callers are display: `get_detailed_position_status()` (status log),
  `_get_total_saxo_pnl()` (P&L banner), `get_dashboard_metrics()`. There was no cache at
  all; each tick re-fetched identical rows.
  * The TTL is bounded by IBKR, not by us: `ib_client.get_balance` records that the risk
    engine updates ~every 3s, "so polling faster than that is pointless".
  * TWO SAFETY PROPERTIES, both tested as controls:
      1. `strict=True` NEVER reads the cache — settlement, overnight checks and the
         EMERGENCY-001 "already closed?" probe act irreversibly, and a stale "flat"
         would ABANDON an open position. They still REFRESH it.
      2. Any order action invalidates (`_place_leg_order` — which `_close_leg_order`
         delegates to — and `_cancel_order`). Invalidation happens BEFORE the order, so
         an exception mid-flight cannot leave a pre-order snapshot readable.
  * Rows are copied IN and OUT, so neither a miss-path nor a hit-path caller can poison
    the cache by mutating what it got. Each copy is covered by its own test — verified
    by separate controls, after stale `__pycache__` initially made one control look like
    it was passing (the gotcha CLAUDE.md warns about, hit here in the test loop itself).
  * `strategy.positions_cache_ttl_s = 0` disables it entirely.
  Tests: `tests/test_positions_cache_2026_09_24.py`. Full suite 5,048 passed.
- 2026-09-24 A1 — FAILED-ENTRY UNWIND P&L NOW RECONCILES (live seat). On 09-24 B's
  Entry #6 legged into the Iran-headline melt-up, filled 3 of 4 legs, was refused the
  short put by GUARD-FLOOR, and ORDER-010 unwound the 3 filled legs for **+$5,995 of
  real money** (verified leg-by-leg against IBKR fill prices). The day total took it;
  no entry did:
      total_realized_pnl      = +2,600.00
      sum(entry.realized_pnl) = -3,395.00
      DRIFT                   = +5,995.00
  The booking site LOOKED right — it called `_book_realized_pnl(leg_pnl, entry)`. But
  all five `_unwind_partial_entry` call sites `return False` immediately after, so that
  entry object is discarded and the retry builds a fresh one. The per-entry write went
  to an object nobody kept; only the aggregate survived.
  * WHY AGGREGATE-ONLY IS RIGHT, not "attach it to the retry": a failed attempt never
    becomes a position. Forcing its P&L onto whichever entry later occupies the slot
    would hand slot_edge a +$5,995 entry that never happened — corrupting the very
    per-entry attribution the machinery exists to provide.
  * `MEICDailyState.failed_entry_unattributed_pnl` (lives on daily_state so it resets
    with the day, beside the total it reconciles against), surfaced through the existing
    `_unattributed_overlay_pnl()` channel, and PERSISTED in the state file — a restart
    between the booking and the daily summary is exactly the case that needs it (the
    same lesson Brandon learned 2026-09-10).
  * Brandon's override now EXTENDS `super()` instead of replacing it. Variant B IS
    Brandon, so a replacing override would have re-opened this on the one seat with
    money on it while every base test stayed green.
  * `_unattributed_overlay_pnl` and the accumulator increment are both getattr-defensive
    on `daily_state` — the accessor can be reached before base `__init__` builds it, and
    the increment sits inside a swallowing try/except where a missing field would have
    silently reinstated the drift. The first of those was caught by an EXISTING test.
  NOTE: this does NOT retroactively fix 2026-09-24. That day's state carries no
  accumulator, so its settlement RECONCILE will report the drift once more — correctly,
  since the under-attribution really happened.
  Tests: `tests/test_failed_entry_unwind_attribution_2026_09_24.py` replays the real
  incident through the real booking site (+$3,640 / +$2,380 / -$25 = +$5,995, identity
  lands on +$2,600) with five negative controls; `test_unwind_roundtrip_pnl_2026_09_10`
  updated — its old `e.realized_pnl == -560` assertion described the discarded write.
  Full suite 5,037 passed.
- 2026-09-24 RATE BUDGET — STOP SPENDING BROKER REQUESTS ON A DISCARDED SNAPSHOT.
  Traced from "why did B's stop take 28s to detect and 100s to fill?". The broker's
  shared IBKR gate (CALYPSO_IBKR_MAX_RPS=5) was measured at **85% saturation** —
  2,858 requests in 600s — and only 52% of that traffic was market data. 13% was
  `iserver/exchangerate USD->EUR` (376 calls / 10 min), issued by
  `HydraStrategy.log_position_snapshot` for the Google Sheets Positions tab.
  * Sheets has been OFF on every variant since the 2026-07-17 DB migration, and
    `TradeLoggerService.log_position_snapshot` returns on its FIRST line when it is —
    so the FX rate, and the entire snapshot built around it, were thrown away.
  * The conversion was a no-op even in principle: this account's base currency is
    USD (`ib_client.get_balance` docstring, verified against the live ledger
    2026-09-10). `currency.enabled` is a SEPARATE config block from
    `google_sheets.enabled`, which is why it survived the migration.
  * Fix: `TradeLoggerService.position_snapshot_enabled` (fails OPEN — an unreadable
    flag keeps today's behaviour rather than silently killing a live sink) and an
    early return in the HYDRA builder before any broker call.
  Zero behaviour change while Sheets is off; re-enabling Sheets restores it exactly.
  Strategies-only restart — the broker does not import `logger_service`.
  Tests: `tests/test_position_snapshot_skips_dead_fx_2026_09_24.py`, incl. a control
  that goes red if the guard is written too broadly. Full suite 5,024 passed.
  Measurements + the full backlog (and TWO REFUTED items — a pre-entry stress gate
  and a per-side vigilant fetch — recorded so nobody rebuilds them):
  `docs/EXECUTION_LATENCY_AUDIT_2026_09_24.md`.
- 2026-09-24 D — BURNICH'S END-OF-DAY HALF-CLOSE, plus the closing fidelity sweep. Operator:
  "I want to do it exactly like he does it... Don't leave anything open and check any other
  strategies for open items too."

  His words: "if I did 20 contracts and I come to the end of the day and I have not been able to
  transform that into a risk-free spread, I might close 10 of those and book a small profit on
  the double calendar and hold the other 10 till the next day and see if then I can transform it
  the next day." D had the two ENDS — close everything or hold everything — and not the middle
  one he actually reaches for, which banks something real while keeping the chance of the
  risk-free transform the strategy exists to produce.

  * `_dc_eod_partial_scale_out`: past the cutoff, still a CALENDAR, and in PROFIT -> close half,
    carry the rest. Gated on profit because he describes it only in that case and treats a loss
    as a whole-position decision; the 20% uncle point already covers the bad tail.
  * BOTH `contracts` AND `net_debit` are reduced. `calendar_value` recomputes from `contracts`
    while `net_debit` is a stored dollar figure already multiplied by the original count, so
    halving one without the other would leave the surviving half marking against the FULL debit
    — a permanently wrong P&L that reads as a losing strategy rather than as a bug.
  * Once per entry per day, and the marker is PERSISTED through the sidecar: a restart inside
    the post-cutoff window would otherwise re-arm the rule and halve an already-halved position.
  * D sized 1c -> 2c. Half of one contract is zero, so at 1c the rule is unreachable and would
    have produced an empty dataset for the one behaviour it was added to measure — the same trap
    `sizing_for_zero_max_loss: 500` set for H.

  SWEEP FINDING — MKT-043 WAS A LIVE-LOOKING DEAD KEY ON BOTH CALENDARS. D and E carried
  `calm_entry_threshold_pts: 15.0`, but the calm-entry delay is applied inside
  `HydraStrategy._initiate_entry` and both variants override that method in full, so it never
  ran. Same shape as the whipsaw/FOMC keys of 2026-09-23, and neither source mentions it.
  Nulled with `_comment_calm_entry_INERT`. A stale comment still calling E's retired absolute-VIX
  gate "a go-live refinement" was corrected.

  ⚠️ MY OWN TEST FILE POLLUTED THE SUITE. `_entry()` did `type(e).calendar_value = property(...)`,
  mutating the REAL CalendarEntry class for the rest of the session: the new tests passed in
  isolation and broke four unrelated calendar tests in the full run, purely by import order. Now
  a local subclass. A fixture that mutates a shared class damages its neighbours, and the failure
  surfaces far from the cause.

  Tests: `tests/test_d_eod_scale_out_2026_09_24.py` (17) + 5 added to the inherited-gate audit.
  Three negative controls verified: unscaled debit, missing once-per-day guard, halving losers.


- 2026-09-24 VARIANT E — THE LIFETIME RECORD RESTARTS AT THE FIDELITY CUTOVER. Operator:
  "restart the P&L count from when it becomes true to the video, and the online dashboard
  needs to be updated too."

  E's low-IV gate moved the same day from an absolute `VIX <= 22` to the VIX percentile its
  source actually describes. That gate decides WHICH DAYS THE STRATEGY TRADES AT ALL, so days
  either side of it were produced by different strategies and a blended lifetime average
  answers neither question.

  ⚠️ IT COULD NOT BE DONE BY EDITING THE METRICS FILE. `_reconcile_cumulative_metrics_from_db`
  re-derives cumulative_pnl from the FULL daily_summaries table every settlement — that is its
  job, and it is the 2026-07-20 drift fix. A hand-zeroed hydra_metrics.json is silently undone
  on the next close. Filtering the SOURCE is the only reset that survives its own self-heal.

  * `strategy.metrics_epoch_date` (E: 2026-09-24). The reconcile filters daily_summaries AND
    trade_stops by it, and trims daily_returns so win/loss covers the same era as the P&L.
  * `_archive_pre_epoch_metrics()` runs once, before the reconcile: the prior totals move to a
    `pre_epoch` block stamped with the epoch, and the live counters zero. NOTHING IS DELETED —
    the rows stay in the DB and the archive stays in the file. Idempotent, so a restart cannot
    archive already-zeroed counters over the real ones.
  * Dashboard: `variant_e_baseline_date` moved to the same date (it rebases its own cumulative
    figures, and the two disagreeing would report different lifetime P&L for one variant), the
    epoch is published in the strategy snapshot, and the Header renders "Record restarted
    <date> — rules changed". A restarted record that is not SHOWN reads as data loss.

  ⚠️ FRAGILITY FOUND AND FIXED IN THE SAME CHANGE: `_metrics_epoch_date` first read
  `self.strategy_config` by attribute. The reconcile wraps everything in a broad
  `except Exception` logged at DEBUG, so on any instance lacking that attribute the error
  turned the ENTIRE self-heal into a silent no-op — the drift guard would stop running with
  nothing in the logs. Now `getattr(..., None) or {}`; six existing tests caught it, and a
  test now pins that the self-heal still runs without a strategy_config.

  Tests: `tests/test_metrics_epoch_2026_09_24.py` (23). Negative controls verified for the
  epoch filter, for the archive discarding instead of preserving, and for the attribute-access
  regression.


- 2026-09-24 STRATEGY H — RUNS ON SPY, BECAUSE THAT IS WHAT THE SOURCE TRADES. Operator, twice:
  "I wanna run it JUST like the video says NOTHING different", then "why can't H be exactly like
  in the video". Re-examined, the honest answer was that the underlying was never a constraint —
  it was OUR preference ("to match the rest of the fleet"), and the spec's own §1 already recorded
  that the source does not restrict it.

  It was not a free preference. The identical strangle costs ~$115 on SPY and ~$775 on SPX, which
  is exactly how `sizing_for_zero_max_loss: 500` came to permit ZERO contracts — an empty dataset
  from the one variant that exists to produce one. On SPY his rule stops returning zero.

  ⚠️ CORRECTED SAME DAY: an earlier draft of this entry said the $1,200 limit "buys ~10
  contracts". That is the SIZING RULE's raw output and not the position. `_size_for_zero` takes
  `min(rule, contracts_per_entry, max_contracts_per_order)`, and `contracts_per_entry: 1` is what
  actually sets it — **H places ONE contract**. The loss limit is now $200 so the rule and the cap
  agree at 1, rather than the cap silently rescuing a limit ten times looser; left as it was, any
  later increase of `contracts_per_entry` would have jumped the position 10x with nobody deciding
  to. The SOURCE NAMES NO CONTRACT COUNT — it names a rule whose only input is an acceptable loss.
  One is right while measuring because H is judged in percent-of-debit and a percentage is
  invariant to the count; more contracts teach nothing extra and inflate phantom dry-run dollars.

  His COST CAP needed no edit at all —
  `max_debit_pct_of_spot` is spot-relative, so his ~$1.15/share SPY cap and the ~$1,145/contract
  SPX figure are the same number. Spot-relative was the right shape and it ported for free.

  Verified on the live broker BEFORE switching, not assumed: SPY quotes real-time (6509='Rp',
  764.81/764.91) where SPX was frozen; the 0DTE chain for 2026-09-24 resolves with 329 strikes at
  $1 spacing near the money; variant E already trades SPY, so the plumbing is proven.

  ⚠️ THE LANDMINE THE SWITCH EXPOSED. `MAX_SNAP_DISTANCE = 25.0` is half the widest far-OTM SPXW
  gap — correct on SPX, whose near-the-money strikes are 5pt apart. On SPY's $1 chain the same
  constant authorises snapping TWENTY-FIVE STRIKES. The entry would still be placed, still be
  logged, and still look ordinary; it would simply be a different position from the one the
  strategy chose. **A hardcoded tolerance is an instrument assumption in disguise**, so it is now
  MEASURED: `chain_snap_cap` takes the median near-the-money gap and allows 2.5x — 12.5 on SPX,
  2.5 on SPY, and whatever its own chain says for an instrument nobody has tried. Config can pin a
  value; H deliberately leaves it derived.

  ⚠️ NEW RISK, RECORDED AS GATE HG-11: SPY options are AMERICAN and PHYSICALLY settled, so an ITM
  leg held to expiry becomes 100 shares/contract. Dry-run P&L is UNAFFECTED (intrinsic − debit is
  still the correct economic value), but a real-money H would end the session holding stock — at
  ~10 contracts, roughly $765k of it. H is dry-run-LOCKED and NO-GO, so it costs nothing today and
  must be closed before it ever could.

  Also corrected in the spec: the IV-percentile filter was described as "a proxy for a different
  quantity", which was too harsh. The source's "IV percentile" is almost certainly the standard
  platform metric — the UNDERLYING's ~30-day IV ranked over a year — and for SPY that is
  essentially VIX. The remaining honest gap is the WINDOW (94 days vs 252 requested), which every
  reading now states.

  Tests: `tests/test_h_runs_on_spy_2026_09_24.py` (15), including the arithmetic of the 25.0
  snap defect and a no-op control proving the tighter cap still resolves a normal SPY selection.
  Full suite 4791 passed.

- 2026-09-23 STRATEGY H — A PERCENTILE MUST NOT OUT-RANK ITS SAMPLE. Found while answering
  the operator's question "are we free of bugs?", which is its own answer to that question.

  `iv_percentile()` had NO minimum-sample guard. One prior day of history returns 0.0 or
  100.0 — a value with the exact shape of a percentile, the full authority of one, and no
  information in it at all. The entry gate compares that against the source's "< ~35%"
  threshold to decide whether H trades. It does not look broken from the outside, which is
  the property that makes it dangerous rather than merely wrong.

  The second half: H's config asks for `iv_percentile_lookback_days: 252` while the live-seat
  DB holds ~94 days, so the gate was applying a four-month percentile wearing a one-year
  label — and nothing recorded the sample size, so a stored `iv_percentile` could never be
  interpreted afterwards.

  * `iv_percentile(..., min_history=N)` returns None ("unknown") below the floor, and the
    gate treats unknown as a SKIP — never a pass. New `iv_percentile_with_n` returns the
    value AND the sample it came from.
  * `iv_percentile_min_history_days: 60` on H. Not 252: demanding the full year would block
    H for months and reproduce the empty dataset the sizing fix already had to rescue it
    from. A risk dial, reversible, with its reasoning in the config.
  * The skip reason and the log line both state the window ACTUALLY used whenever it is
    short of the lookback ("94d of 252d requested").
  * **The +100% target honours the same floor.** It reads the same series, and there it
    decides when to take money off the table rather than merely whether to enter.
  * `ls_recorder` v2: `iv_percentile_n` on `ls_skipped`, and `iv_percentile` +
    `iv_percentile_n` on `ls_entries` — **which carried no IV column at all**, so the source's
    35% line could only ever be judged from the entries it REJECTED. First additive migration
    (`_add_missing_columns`): `CREATE TABLE IF NOT EXISTS` is a no-op on an existing database,
    so a new column reaches a fresh DB and never the live one. Existing rows read NULL, which
    keeps "not measured then" distinct from "measured as zero".

  Tests: `tests/test_iv_percentile_sample_floor_2026_09_23.py` (28), including the migration
  against a synthetic v1 database and a DERIVED check that every schema column is declared for
  migration. Three negative controls verified by reintroducing each defect. Six pre-existing
  tests used 5–20-day synthetic histories and correctly hit the new floor; their FIXTURES were
  widened rather than their assertions relaxed, so they still test what they are named for, and
  the recorder's version test now derives from `SCHEMA_VERSION` instead of a literal.

  ⚠️ NOT FIXED, and stated plainly: the filter remains a **VIX proxy, not an option-IV
  percentile** — the RTH probe confirmed IBKR returns no per-option IV fields at all, so the
  source's actual rule is not computable here. Every skip reason says so. See
  `LONG_STRANGLE_STRATEGY_SPECIFICATION.md` §"source fidelity".

- 2026-09-23 STRATEGY F — THE EXPECTED MOVE IS THE ATM STRADDLE, AND THE FUDGE FACTOR IS
  RETIRED. Fallout from the inherited-gate audit ("did you do this same mistake with any
  other strategies?"). F did not inherit a GATE it shouldn't run — its problem was one
  level deeper: it ran the right rule on the WRONG QUANTITY.

  Ghauri marks the boundary from the options market's own expected move. On a 0DTE chain
  that is the ATM straddle. F computed `spx_open x (vix/100)/sqrt(252)` — a de-annualised
  THIRTY-DAY implied vol. F's own config already recorded a 139-session replay measuring
  that proxy as overstating the real daily move by ~48%, which is why the trigger rate was
  4.3% against ~70% for an independent backtest of the same published rules. The 2026-09-06
  response was `em_multiplier: 0.50` — a correction factor fitted to the measurement.
  Building H made that unnecessary: `expected_move_from_straddle` reads the real number off
  the live chain, so F now calls the same helper.

  * `_ghauri_expected_move(spx_open) -> (em, source)`, config-selected via
    `ghauri.expected_move_source` ("straddle" shipped, "vix" restores the old behaviour
    exactly — multiplier included — for an A/B). `em_multiplier` is INERT under "straddle";
    applying it there would correct the overstatement twice and halve the real boundary.
  * NO FALLBACK between the two, same rule as H: they are different distances, and silently
    substituting one produces a record that cannot be split back into two strategies. An
    unquotable chain returns 0.0 and the boundary stays unset for that TICK — F re-checks
    every heartbeat, so the cost is seconds, not the session.
  * `_ghauri_em_source_today` records which definition drew today's boundary.
  * The shared helper is imported, not reimplemented. Two strategies reading "the expected
    move" must only ever differ by config.

  ⚠️ FOUND WHILE TESTING, AND THE MORE SERIOUS HALF: the new method had been spliced INSIDE
  `_reset_for_new_day`, leaving that method as a bare docstring and its body as dead code
  after a `return`. F would have carried yesterday's boundaries and `fired_today` flags
  forward forever — one entry on day one, silence after. **Twenty-one source-grep tests
  passed against that build.** The lesson is the one from the CI break earlier the same day,
  one level down: a test that reads source proves a token is present, never that code runs.
  `TestDailyResetActuallyResets` calls the method and inspects the state; all four of its
  tests fail against the broken build (verified by reintroducing it).

  Tests: `tests/test_ghauri_strategy.py` (62, was 47) — the touch-trigger day-scenarios were
  rewired onto the straddle path so they prove the code that actually runs, and
  `TestExpectedMoveMultiplier` now names `ghauri_em_source="vix"` explicitly, so the two
  definitions are pinned separately with a negative control proving they differ.

- 2026-09-23 DASHBOARD — THE LONG-STRANGLE PAGE STATED ITS RESULT WRONG, TWICE. Operator
  asked for a line-by-line read of H's page "as of now and during the day". Both sentences
  the page exists to print were defective:

  * **The wrong side reported.** 2026-09-23 ran 7695.13-7760.02 against a 7760 call / 7720
    put. BOTH broke — the call by 0.02pt, the put by 24.87pt — and the code checked
    `brokeCall` first, so the page read "Broke the call side by 0.0pt": a near-miss, on a
    day the put finished twenty-five points in the money. The verdict now leads with the
    WIDEST breach and names the other in a parenthetical.
  * **A mid-session mark called a settlement.** "It would have settled at ..." was printed
    off whatever the last tick happened to be. SPXW is cash-settled at the close, so that
    sentence is true after 16:00 ET and false before it — intraday the legs hold intrinsic
    value PLUS the time value still in them, making the figure a floor, not a result. The
    page now renders a different sentence per case, and the open-session one says
    "intrinsic only". Past sessions settle regardless of their last tick; early closes take
    their own close label.
  * Also fixed: a dangling sentence fragment ("— declining cost that"), and the
    stayed-inside-the-band case now reports the closest approach in points rather than
    nothing measurable.

  The arithmetic moved to `dashboard/frontend/src/lib/strangleVerdict.ts` — pure, importing
  nothing — specifically so a test can EXECUTE it (node type-stripping) rather than grep it.
  Both defects lived in code containing every correct-looking token.
  Tests: `tests/test_strangle_verdict_2026_09_23.py` (27), including the invariant that the
  headline number and the headline side must describe the SAME side, which is what checking
  them separately can never catch.

- 2026-09-23 STRATEGY H — MADE FAITHFUL TO ITS SOURCE. Operator question: "why can't we
  build it properly and run it JUST like the man in the video said?" Checking, the honest
  answer was that we had NOT. H inherited HYDRA's gating stack, and TWO of those gates
  contradict a long-gamma strategy outright:
  * WHIPSAW (`whipsaw_range_skip_mult`) skips an entry when the intraday range exceeds
    1.75x the expected move. For a premium SELLER that is protective — a wild day is when
    a short position gets hurt. H IS THE OPPOSITE: a wide range is the day it EXISTS FOR.
    Left on, the gate would have systematically skipped H's best sessions and we would
    have measured "the source's strategy minus its winners". Now null.
  * FOMC T+1 BLACKOUT skips the day after an announcement — frequently a large-move day.
    A/B/C black it out because unresolved post-Fed drift hurts a short position; that
    reasoning does not transfer to a long one. The source specifies no FOMC handling at
    all. Now false. (fomc_announcement_skip was already false, deliberately.)
  The prior justification — "kept for the first observation window so H's gating matches
  the rest of the fleet and the dry-run data is comparable" — WAS WRONG, and is recorded
  as wrong rather than quietly replaced: comparability is worth nothing if the thing being
  compared has had its thesis filtered out.
  The gate CALLS stay in place so the logic remains single-sourced with the fleet; both
  are one config value away from returning. 8 tests pin the faithfulness, including that
  the reasoning lives in the CONFIG (where a future reader will actually be editing) and
  not only in a test file.
  Still NOT faithful, and blocked on data rather than choice: the source's IV-percentile
  <35% filter (nothing here stores option-IV history), its +100% target in expanding IV
  (same missing series), and the 35% skew tolerance (the source says only "reasonably
  similar" — the number is ours). All three are recorded in the spec as open.
- 2026-09-23 STRATEGY H (long strangle), PLAYBOOK STEP 10 — go-live audit. VERDICT:
  **NO-GO**, and the gap is larger than "it needs a live path".
  THE DOMINANT FACT, VERIFIED NOT ASSUMED: H has never executed a single tick. Checked
  on the VM 2026-09-23 08:29 ET — `hydra_variant_h` is not in /etc/systemd/system/,
  /opt/calypso/data/variant_h does not exist, `systemctl is-active` returns inactive.
  ZERO observations. That makes H's NO-GO different in kind from D's: D's audit found a
  strategy whose selling point was a mid-pricing artifact; H's finding is that there is
  nothing yet to evaluate.
  Four independently sufficient reasons: (1) no real-order path, DELIBERATELY — three
  locks, all tested; (2) the edge is unvalidated and the source's claims imply ~+40%
  expected per trade, which would be the best documented edge in retail options; (3)
  three Step-3 assumptions still unverified against live data; (4) the expected-move
  source is a CONFIG VALUE that selects which strategy runs (22pt vs 71pt, ~3x apart).
  THE NEXT STEP IS NOT A FLIP — IT IS TO RUN THE DRY RUN AT ALL. This is where H's plan
  legitimately departs from the playbook's Step 10 template, and the departure is
  stated rather than papered over: the MVL plan and the go-live runbook are DEFERRED
  with explicit preconditions, because with zero observations an MVL plan would be
  fiction (no measured behaviour to strip a mechanic from, no fill data to phase, no
  basis for a first live size) and a runbook would document a flip nobody can
  responsibly plan while implying a readiness that does not exist.
  Deliverables: docs/migration/H_GOLIVE_SCOPE_AND_AUDIT.md — the verdict, a 15-item
  risk register (4 blocking / 5 material / 6 closed-by-construction), an H-SPECIFIC
  gate HG-1..HG-10 replacing the credit-shaped checklist (which asks questions H cannot
  answer: credit received, spread width, stop level), and 5 halt criteria. HG-4 names
  the actual deliverable: H's daily P&L correlated against B's. A NEGATIVE correlation
  is the result that would justify H existing; a POSITIVE one is a valid and useful NO.
  HG-7 flags the likeliest way a mid-priced edge evaporates: a long strangle pays the
  ask on both legs in and takes the bid on both out — FOUR spread crossings against a
  debit of a few hundred dollars, with B's own ~38%-of-net entry-fill leak as precedent.
  Per Step 10's "wire the code to it": both ConfigError lock messages, the module and
  class docstrings, `_execute_entry`, `_close_long_strangle` and the systemd unit's
  Description= all name the audit document rather than a runbook that does not exist.
  A NO-GO here is a SUCCESSFUL, HONEST OUTCOME — the playbook says so and D's audit
  returned the same verdict correctly. H is finished as a MEASUREMENT INSTRUMENT and
  unproven as a STRATEGY; conflating those is what the document exists to prevent.
- 2026-09-23 STRATEGY H (long strangle), PLAYBOOK STEP 9 (partial) — hardening.
  Three findings from an adversarial pass over the whole build. The first is the one
  Step 9 exists for; the other two are silent-failure bugs.
  1. THE ENTRY PATH COST 13 BROKER ROUND-TRIPS, against the ONE calypso-broker session
     that LIVE B trades through. On this fleet that is a CORRECTNESS concern, not a
     tidy-up: a read-heavy entry burst on a DRY-RUN variant adds latency to the live
     seat, and the playbook records that D's first entry took ~4 minutes and had to be
     bounded before it could safely run beside a live variant ("bound it BEFORE soak").
     The count was 1 strike-grid fetch + 4x `_get_option_uic` (each internally a chain
     fetch PLUS a qualify) + 4 single-leg quotes. `_read_option_chain` already returns
     BOTH rights' maps from one read, and quotes batch — so resolving PAIRS instead of
     legs gives 7, and the VIX expected-move source 4 (it needs no chain at all).
  2. A SMALL EXPECTED MOVE COULD SILENTLY BUILD A STRADDLE. `select_strangle_strikes`
     refuses a non-positive expected move precisely because "spot +/- 0" is an ATM
     straddle — materially different and far more expensive. It did NOT catch the same
     thing happening through the SNAP: with 5pt strikes near the money, any expected
     move under ~2.5pt rounds BOTH legs onto the same strike. Reachable — the ATM
     straddle collapses late in a quiet session, exactly when this is least watched.
     Now refused, with the collapsed strike and the move named in the skip reason.
     REFUSED RATHER THAN WIDENED: widening to the next strike out would invent a
     position the expected move did not ask for.
  3. THE EOD FLATTEN (MKT-047) WAS BEING SKIPPED BY ACCIDENT. It force-closes open 0DTE
     SHORTS near the cutoff so a late breach cannot ride to max loss in the un-closable
     final minutes; H has no shorts and no such tail. But it was skipped only because
     the base gates on `requires_protective_wings` — which H sets for one reason, the
     CALENDARS set for another, and the naked-short guard reads for a third. Three
     unrelated rationales resolving to one flag is what breaks silently when somebody
     changes one of them. Now an explicit override, with the trade-off STATED: closing
     at 15:50 would capture remaining extrinsic and holding forfeits it, but at 0DTE
     that is small, SPXW is cash-settled (no assignment risk), and hold-to-expiry is
     what the source describes. The cost of holding is VARIANCE, not a systematic loss.
  Step 9's remaining items are the market-hours VM probe (the one that cannot be done
  offline — it is where shape bugs hide) and a measured latency figure. 18 new tests.
- 2026-09-23 STRATEGY H (long strangle), PLAYBOOK STEP 8 — observability. H is now
  visible from Telegram and the dashboard, on surfaces of its OWN rather than as a row
  in existing ones, and the reason is not cosmetic: EVERY other renderer here assumes
  premium was COLLECTED. "Expired worthless" is the best outcome there and the WORST
  one here; P&L is a percentage of a credit there and of a DEBIT here; capital is a
  spread width there and there is no spread at all here. A row in the IC comparison
  would state H's numbers backwards.
  * TELEGRAM `/longstrangle` (18 commands now). Deliberately NOT a /compare selector:
    `long_gamma_0dte` has one member and nothing in the fleet shares its P&L shape, so
    there is no head-to-head to render. `bots/hydra/ls_status.py` is pure stdlib and
    read-only; variant A's poller reads H's DB cross-variant the way /calendars reads
    D's and E's.
  * DASHBOARD `GET /api/long-strangle/{status,recent}` +
    `dashboard/backend/services/ls_reader.py` + a `/long-strangle` page. The tab renders
    only when the group is registered (taxonomy-driven, no hardcoded letter).
  THREE THINGS THIS VIEW SHOWS THAT NO OTHER ONE DOES:
  1. MAX LOSS AS A FACT, not an estimate — the debit paid, known before the position
     opens. No other strategy on this dashboard can say that about its own day.
  2. THE PEAK NEXT TO THE EXIT. A long strangle can touch +50% on a gamma spike and give
     it all back inside a minute, so what a position REACHED and what it CAPTURED are
     different numbers. `peak_minus_exit_pct` is a first-class field, not left for
     someone to derive — it is invisible in realized P&L alone and it is what the
     source's 80%-win-rate claim actually turns on.
  3. DECLINED ENTRIES WITH THEIR COUNTERFACTUAL — proposed strikes, debit and expected
     move per skip, so a veto can be scored later. The GEX work on B had to be
     retro-fitted for exactly this and could never recover its first 95 vetoes.
  Read-only is ASSERTED, not assumed: both readers open mode=ro and contain no write
  verb in any EXECUTABLE string, checked via the AST rather than a grep — the module
  docstrings name those verbs on purpose, to explain that they are absent (the same trap
  test_ls_recorder hit). The dashboard reader imports no bot code, duplicating its SQL
  the way dc_reader.py does. `available:false` is today's EXPECTED production response
  (H is not installed), so the page renders "no data yet" rather than a 500.
  50 tests; `tsc -b` and `vite build` clean. Zero effect on A-G.
- 2026-09-23 STRATEGY H (long strangle), PLAYBOOK STEP 5 — the exits. H is now
  functionally complete in dry-run (strikes, sizing, entry, profit target, settlement)
  and STILL dry-run-LOCKED. The lock's reason moved again: it is no longer "the exits
  don't exist", it is THIS CODE HAS NEVER RUN — not one tick against a live chain —
  with Steps 8-10 (observability, hardening, go-live audit) outstanding.
  TWO INHERITED EXITS WOULD HAVE FAILED SILENTLY. Neither would have raised, logged an
  error, or looked wrong on a dashboard; they would just have produced a wrong number:
  * SETTLEMENT. The base books "the full credit kept" for a side finishing OTM. H's
    `call_spread_credit` is an inherited field nothing ever sets, so the base books
    $0.00 — recording a strangle that expired WORTHLESS as BREAK-EVEN instead of a
    total loss of the premium paid. Same class as G's S-HIGH-2 (an ITM naked short
    booked as full-credit profit), sign reversed. `_settlement_booked_pnl` is
    overridden to `intrinsic - debit` per leg, uncapped (a long option's payoff has no
    width to clamp to), and an unreadable settlement level books the WORST case rather
    than 0.0 — booking zero there would silently lose the entire debit.
  * THE DATA-004 SANITY GUARD. It rejects a side whose two legs are "partially zero";
    H's shorts are permanently 0.0 against a priced long, so it rejected EVERY tick and
    the per-tick manager skipped the entry entirely. That is G's S-CRIT-1 mirrored —
    there the guard was the bug that kept G's stop from ever firing; here it was
    discarding the tick the profit target needs. `_validate_pnl_sanity` now validates
    the LONG legs only. Both were predicted by Step 2's "Step 5 hazard" note.
  NO BREACH-PERSISTENCE WINDOW, ON PURPOSE — the one place the playbook's own Step-5
  instruction is deliberately inverted. A STOP fires on an adverse spike, so waiting to
  confirm protects you. A long strangle's PROFIT TARGET fires on a favourable spike,
  and reverting is what those spikes do — waiting 10s to confirm +50% systematically
  gives back the move the strategy exists to capture. The sign of the position inverts
  the sign of the guard. The target fires on the first VALID tick and the protection
  against a phantom target is QUOTE QUALITY, not elapsed time (`_quote_mid`'s L-M7
  crossed-book guard + the long-legs sanity check). `profit_target_confirm_seconds`
  ships at 0 so the dry run can falsify that reasoning rather than let it stand.
  Also: realized P&L is booked GROSS of commission with the commission added to the
  day's separate total — the convention every other close path here uses; a
  net-of-commission figure would have made H's numbers quietly incomparable with A-G's.
  The +100%-of-debit target needs the IV series the repo lacks, so `_profit_target_pct`
  returns 50% and SAYS SO rather than silently defaulting. `_close_long_strangle` is a
  third lock refusing a live close. Every valid tick is snapshotted BEFORE the target is
  evaluated, so the peak-versus-exit gap stays measurable — the question the source's
  80%-win-rate claim actually turns on.
  One more accident made deliberate: the base's dry-run quote-outage fallback derives
  every leg from `total_credit / (140 x contracts)`, which for H's truthful 0.0 credit
  marks both longs at ZERO. That happens to be the RIGHT failure — a zeroed long is
  rejected by the sanity guard, so the tick is skipped and no target fires on a
  fabricated mark (holding the last good mark would be worse: a stale +50% would exit
  at a price that no longer exists). `_simulate_hydra_entry_prices` is overridden to do
  it on purpose and to WARN, because arriving at a safe failure by accident is not the
  same as choosing it, and an operator should see that quotes are down.
  AND A REAL RESTART BUG, found by audit rather than by a failing test. The shared
  state file serialises only credit-shaped fields and its restore path HARDCODES
  HydraIronCondorEntry, so a mid-day restart — ordinary for a 0DTE strategy — hands H
  back entries of the wrong class with NO DEBIT AT ALL. Two consequences: the per-tick
  manager skips them (not LongStrangleEntry) so the profit target can never fire again,
  and `_settlement_booked_pnl` reads `entry.call_debit` → AttributeError INSIDE THE
  SETTLEMENT SWEEP, which would take down settlement for EVERY entry that day. Fixed
  WITHOUT touching the shared save/load B trades on live: H reads its cost basis back
  out of its own `ls_entries` (written before the position is ever monitored), so no
  sidecar and no shared-schema change — Step 6 stays correctly skipped. A missing row
  is reported CRITICAL and left unconverted rather than guessed at, and the settlement
  override now books $0.00 with "the P&L is genuinely unknown, NOT zero" instead of
  raising. An entry with an unknown cost basis has no computable P&L; inventing one
  would be worse than saying so.
  49 new tests. H is not installed on the VM.
- 2026-09-23 STRATEGY H (long strangle), PLAYBOOK STEP 4 — entry + dry-run simulation.
  Variant H can now select strikes and book a SIMULATED entry. It remains dry-run-LOCKED,
  and the lock's message changed: it used to say "no entry logic", it now says THE EXITS
  DO NOT EXIST (Step 5). An H entry today is opened and then held to expiry.
  Four decisions worth recording, each of which would otherwise have produced a
  believable number rather than a visible failure:
  * NO FALLBACK between the two expected-move definitions. If the configured source
    (`long_strangle.expected_move_source`) can't be computed, the entry is SKIPPED. The
    two disagree ~3x (straddle ~22pt vs VIX-implied ~71pt on 2026-09-22) and the expected
    move IS the strike choice — a fallback would place a 71pt strangle while the config,
    the logs and the recorded `em_source` all said "straddle", blending two strategies
    into one series that could never be separated afterwards.
  * THE IV-PERCENTILE FILTER FAILS CLOSED and ships disabled. Nothing in this repo stores
    option-IV history (`market_ticks` keeps VIX, a 30-day INDEX vol, not the IV of the
    0DTE options being bought). Enabling it without naming a series skips EVERY entry
    loudly rather than passing everything silently. If the Step 3 probe answers "only VIX
    exists", the `vix` source is accepted but every skip reason it writes carries
    "NOT an option-IV percentile".
  * BUYING-POWER FLOOR OVERRIDDEN DOWNWARD (the opposite of G's S2). Long options are
    fully paid, so capital = the debit. The base derives `max(call_width,put_width)x$100`
    = $6,000-7,500/contract of IC width for a position costing a few hundred dollars —
    which would not have failed loudly, it would have skipped every entry and looked like
    "no signal". Floor is now the sizing-for-zero loss limit.
  * STOPS DISARMED EXPLICITLY, not left inherited. With `total_credit` truthfully 0.0
    (Step 2), the base's credit+buffer collapses to the MIN_STOP_LEVEL floor plus a
    buffer — a small arbitrary figure the monitoring loop would treat as a real trigger.
    `_calculate_stop_levels_hydra` now sets both sides unreachable. "No stop" and "a stop
    nobody chose" are different things.
  Also: `_execute_entry` RAISES rather than inheriting the base's 4-leg IC placement,
  which would SELL two short legs H does not have and has never sized for (second lock —
  the __init__ gate should make it unreachable). `_record_entry_to_db` is overridden to
  route to the isolated `long_strangle.db`, so no inherited call site can leak a
  debit-shaped entry into credit-shaped `trade_entries`. The whipsaw gate is KEPT even
  though it arguably runs backwards for a long-gamma strategy (it skips the wide-range
  days H wants) — kept for the first observation window so H's gating matches the fleet
  and the dry-run data is comparable; flagged in the spec rather than silently inverted.
  53 new tests. Zero effect on A/B/C/D/E/F/G — H is not installed on the VM.
- 2026-09-18 MKT-011B: A CREDIT OF EXACTLY $0.00 WAS READ AS "I COULD NOT MEASURE THE
  CREDIT". Cost the live seat -$137.20 the day it was found. NOT a regression — the
  branch traces to 0e73b42, the original MEIC->HYDRA rename (v1.5.0).

  `_check_credit_gate` opened with `if estimated_call == 0.0 and estimated_put == 0.0:
  return ("proceed", ...)`, routing to the MKT-010 fallback. But
  `_estimate_entry_credit_ib` produces (0.0, 0.0) for FOUR different situations: no
  expiry (failure), unresolvable conids (failure), an unquoted leg (a DECISION — its own
  comment says "treating this side as NON-VIABLE"), and `round((short_mid - long_mid) *
  100, 2) == 0` (a MEASUREMENT: the spread is worth nothing). Only the first two are
  failures. Reading the fourth as "could not estimate" turned a CORRECT measurement into
  a green light — and the fallback route skips the thresholds, the MKT-029 ladder AND the
  MKT-048 fillability veto that sit below it.

  The codebase contradicted itself about what 0.0 means: the estimator writes it to mean
  "do not trade this side"; the gate read it as "couldn't tell, proceed". Two functions,
  opposite meanings for one number, and the disagreement resolved in favour of trading.

  WHY "RARE EDGE CASE" UNDERSTATES IT. Options quote in $0.05 ticks. At VIX 15.4 the
  8-delta strikes sat ~65pt OTM, far enough that ADJACENT strikes carried identical
  quotes — short call 7685 at $0.10/$0.15 and long call 7690 at $0.10/$0.15, both mid
  $0.125, difference exactly 0.0; same on the puts. So the trapdoor opens precisely when
  the spread is worthless, i.e. exactly when declining matters most. B's entries #1-#6
  that day priced non-zero and were correctly vetoed by MKT-048 at zero cost; #7 hit this
  path, bought both protective longs, could not sell either short in 5 attempts, and
  GUARD-FLOOR unwound it (-$35.00 call, -$70.00 put, $32.20 commission).

  FIX: `_estimate_entry_credit_ib` stashes `_credit_estimate_ok`, mirroring the
  `_fillable_*_ps` stash it already performs for MKT-048 a few lines below — same
  function, same consumer, same reason — and the gate branches on that instead of on the
  value. Set True ONLY on the computing return; every structural bail-out (no expiry,
  conids, exception) leaves it False. Deliberately set even when the computed credit is
  zero: that is the entire point. A genuine zero now falls through to the normal path,
  lands below every threshold and every MKT-029 floor, and is skipped exactly as #1-#6
  were. Blast radius is narrow by construction — only the both-sides-exactly-zero case
  changes; anything with a number on either side is untouched.

  Second-order effect checked rather than assumed: `_mkt011_est_call/_put` now store 0.0
  where they stored None, so the realized-credit guard's Rule 2 receives a zero. It is
  guarded by `est_dollars_pc > 0` and goes inert — no division by zero, no fabricated
  violation.

  14 new tests + 6 mutations, all killed — including the bug REWORN (flagging success
  only for a non-zero credit), which is the most likely way to reintroduce it. Nine
  existing MKT-048 tests failed the moment the flag landed, because their harness claimed
  to mirror the estimator and had stopped doing so; fixed there rather than worked around.

- 2026-09-18 NOTHING STOPPED A STRATEGY TRADING THE WRONG ACCOUNT. Foundation for
  running real money alongside paper (docs/migration/LIVE_MONEY_ARCHITECTURE.md
  §3.1/§3.2). NO TRADING BEHAVIOUR CHANGES — every variant still declares paper and
  the live seat still resolves to B; the no-op controls in
  tests/test_live_money_account_guard_2026_09_18.py exist to PROVE that, because this
  lands while B is mid-Gate-4.

  THE HOLE. A strategy is bound to an account by exactly one line — CALYPSO_BROKER_URL
  in its unit file — and nothing verified the far end. `/health` reported
  {status, connected, authenticated, competing}: whether the broker was WELL, never WHO
  it was. Harmless with one broker. Once a paper broker (:8788) and a real-money broker
  (:8789) both run, one mistyped port routes a paper-intended variant onto the funded
  account and it places REAL orders — no error, no alert, nothing unusual in any log.
  IBClient._assert_account_matches_env was already the right pattern but sits one layer
  too low: it validates the broker's session against the broker's own declaration, and
  cannot see that a STRATEGY dialled the wrong port.

  FIX, in three parts. (1) BrokerDispatcher._identity() publishes `environment` and
  `account` on EVERY /health return path, degraded ones included — "which broker is
  sick" is what an operator needs when two are running — degrading to None rather than
  raising, since account_id raises by contract before connect() resolves it. (2) A new
  taxonomy axis `account_kind: paper|live_money`, deliberately NOT configurable per-VM:
  it lives in committed source keyed on the variant letter, so moving a strategy onto
  real money is a reviewed code change, never a config flip on a file a `git pull` has
  silently reverted before. (3) main.py fail-stops at startup when the broker it reached
  disagrees with what the variant declares, ASYMMETRICALLY on unknown: fatal for a
  live_money variant (never trade real money against an unverifiable broker), tolerated
  for paper (failing closed there would take all seven strategies down on a deploy-order
  mistake to protect against nothing). Deliberately placed OUTSIDE the connect-retry
  loop — that loop waits 15s x 48 for a transient BrokerError, and a mismatch is
  permanent, so retrying would only bury the reason.

  SECOND DEFECT, and a correction worth keeping: the first draft claimed adding a
  real-money variant breaks live_seat_id() outright. WRONG — a new id is not in the
  hardcoded LIVE_SEAT_IDS = ("b","c"), so it would not be seen at all. The real defect
  is a fork where BOTH branches fail: leave it out and the real-money bot is invisible
  to "which is the bot"; add it and two dry_run=false seats fail the len==1 test and
  fall back to "c" — a DRY-RUN variant — declared "the bot" exactly when real money is
  at stake. Root cause is one field carrying two facts (dry_run says whether orders are
  PLACED, nothing said what they were placed AGAINST), the same shape as the pnl_shape
  bug that forced the dashboard rebuild. live_seat_id() now derives candidates from the
  taxonomy and falls back to the DECLARED live seat; live_money_seat_id() is its
  separate, currently-None counterpart.

  THREE TESTS WERE PINNING A STALE WORLD. primary_id == "c" and c.is_primary == True
  have been asserting the pre-2026-07-24 world for two months — they passed only because
  the frozen fallback happened to match it. Updated, with the reasoning recorded in
  place rather than the expected values quietly flipped.

  MUTATION-TESTED, 13 mutations, all killed — and it earned its keep twice. Deleting the
  startup guard entirely left all 44 tests GREEN, because the source check matched
  `_broker_account_kind`'s own docstring rather than the call (the comment-substring trap,
  13th occurrence in one day); the wiring tests are AST-based now, which removes the whole
  class. Dropping identity from one of the two identical degraded returns also survived,
  exposing an uncovered branch. Also fixed: the broker's startup banner hardcoded "paper
  account" three lines above resolving the environment dynamically, and the 2026-09-11
  call-site guard checked one SPELLING rather than the property — it is now AST-based and
  bans ANY string literal, where before `load_credentials("live")` would have passed.

- 2026-09-18 Variant F's day accounting was wrong in three ways, and a sweep of
  every hand-rolled entry/exit path found one more.

  F BOOKED EVERY TAKE-PROFIT TWICE. `_close_entry_early` books the side itself
  via `_book_early_close_side_pnl`, UNCONDITIONALLY. In dry-run there is no
  simulated fill, so `side_close_cost` arrives as 0 and it books the FULL credit
  as though the position closed for free. Brandon has always corrected for this
  by booking the NEGATIVE close cost afterwards; Ghauri was written against
  Brandon's shape but booked `credit - close_cost` — a second full booking.
  2 x 127.50 - 60.00 = 195.00, which is exactly what 2026-09-15 stored for a
  trade that made $67.50. Its docstring asserted the live booking path "doesn't
  fire in dry-run"; both halves of that were false.

  F COUNTED NO ENTRIES AT ALL. `entries_completed` was never incremented, so
  `daily_summaries.entries_placed` was 0 on every F trading day and cumulative
  `total_entries` stayed 0. Every traded-day analysis filters on
  `entries_placed > 0` (complementarity.py, variant_performance.py), so F was
  silently EXCLUDED from all of them while still accumulating P&L. The opening
  commission was never charged either — only the close side landed, so a $4.60
  round trip was billed at $2.30. Both come from the same root as the 09-15
  recording bug, in the same method: F's `_initiate_entry` bypasses the shared
  one and re-implements only the parts someone remembered.

  Historical rows corrected: F's lifetime P&L 177.90 -> 45.80. The repair
  recovered the close cost algebraically (cost = 2*credit - stored_gross) and
  landed on exactly $60.00 — the value in the log — which is independent
  confirmation the model of the bug was right.

  AN EXISTING TEST WAS ASSERTING THE BUG. `test_take_profit_fires_and_closes`
  stubbed `_close_entry_early` so it booked NOTHING, then asserted the handler
  books credit-minus-cost. The stub did not behave like the collaborator it
  replaced, so it encoded the same misunderstanding as the docstring and the two
  held the double-count in place for the life of the strategy, with CI green.

  THE SWEEP. Diffing every bespoke `_initiate_entry` and every caller of
  `_close_entry_early` against the shared path found: F never set
  `entry.is_complete` (monitoring worked only via `active_entries`' partial-entry
  fallback); F recorded broker PLACEMENT FAILURES as strategic SKIPS, leaving
  `entries_failed` at zero and polluting the `skipped_entries` counterfactual
  table; and `_execute_early_close` (MKT-018) omitted the dry-run cost correction
  its two sibling callers perform — dormant, since `early_close_enabled` is False
  on all seven variants, but a trap armed for whoever re-enables it. All fixed.
  The clean negative matters too: every OTHER site books `-close_cost`, so F's
  double-count was the only one in the fleet and Brandon's four sites (live on B
  and C) are correct.

  A SKIPPED ENTRY DEPLOYS NO CAPITAL. `_calculate_capital_deployed` counted an
  entry that never opened a position toward capital-at-risk. The `defined_risk`
  basis filtered them by accident (a skipped entry's width is 0), but the
  `broker_margin` basis returns a flat per-contract floor and had no such
  accident — so G booked $60,000 of "deployed capital" on 2026-09-17, a day both
  its entries were skipped for the FOMC T+1 blackout and it traded nothing.
  Inflates the ROI denominator on every no-trade day.

  ALERT TOKEN BUCKET. Admission was `tokens >= 1.0`, and `(now + 600.0) - now`
  is not always exactly 600.0 — at monotonic()=654.496627912 (a real CI value) it
  is 599.9999999999999, crediting 0.9999999999999998 tokens and refusing an alert
  that had waited its full cooldown. Whether that happens depends on the host's
  UPTIME, which nothing should depend on. Now tolerates 1e-9 of a token (~0.6
  microseconds of refill) and clamps the subtraction at zero.

- 2026-09-17 monotonic()'s zero point is BOOT, not "never".

  Several places initialised a "last time this happened" timestamp to 0.0 meaning
  "never". `time.monotonic()` counts from the machine's boot, so on a
  freshly-restarted host 0.0 means "a few seconds ago" and the code concludes the
  event just happened — suppressing the FIRST occurrence after every reboot. On a
  long-uptime machine it works by accident, which is why the VM (191 days) never
  showed it and a fresh CI runner did. Fixed in `alert_service._last_init_attempt`,
  `claude_client._last_call_at`, `logger_service`'s three write timers, and
  `brandon/strategy.py`'s overlay-watch log throttle — all to float("-inf").

  TAXONOMY PHASE 2/3: `capital_basis` and `sides` added as first-class axes, so a
  wingless strategy (G's naked strangle) can have a capital figure at all —
  previously the defined-risk width formula returned 0 for it. `total_trades`,
  a dashboard field that read 0 forever, deleted rather than left to mislead.

- 2026-09-15 Variant F had never recorded a single entry — only its losses.

  F's `_initiate_entry` bypasses `HydraStrategy._initiate_entry` and silently
  dropped both the immediate state save and the SQLite entry record. Stops ARE
  recorded, because they run through the INHERITED `_execute_stop_loss` — so
  `trade_entries` stayed empty while `trade_stops` filled up, and F's entire
  recorded history read as pure loss in every report and analyzer.

  POS-003 now works out WHICH merged leg vanished instead of giving up. When
  several legs share a strike and one closes, the resolver attributes it rather
  than sending the whole entry to manual review. NOT fully general: a 4-leg
  strike (2 shorts + 2 longs) still has two subsets that explain a single close
  equally, and the resolver correctly REFUSES those — the entries' credits
  differ, so guessing would mis-attribute P&L.

- 2026-09-12 The counterfactual writer finally has a caller, and the backup that
  guards it was wrong in three ways. `DataRecorder.update_skipped_entry_backtest`
  writes `would_have_stopped` / `theoretical_pnl` onto a skipped entry and had
  ZERO callers repo-wide since it was added — 198 rows, 0 populated — so the GEX
  veto question ("were the entries the adjuster vetoed worth skipping?") had no
  data behind it no matter how much analysis was thrown at it.
  `scripts/analyze_skipped_entry_outcomes.py --apply` is now that caller.

  THE CALLER IS THE SCRIPT, NOT SETTLEMENT — a deliberate reversal of what
  docs/NEXT_STEPS.md had planned. Both inputs (the proposed strikes, the day's
  market_ticks) are persisted, so the computation is not time-sensitive; putting
  it in the settlement path would add a failure mode to the LIVE trading process
  to compute a number nobody needs before the next morning. No bot code changed
  here, and no strategy or broker restart is required.

  WHAT IT WRITES IS MODELLED AND MUST BE READ THAT WAY. The breach is measured
  (did SPX cross the proposed short AFTER the skip time — bounded below by the
  skip, since a pre-skip move cannot breach a position opened later). The dollars
  assume B's acting A2 %-of-width stop, so every run prints the model it used. A
  row with no modellable outcome is left NULL, never 0 — a 0 reads as a breakeven
  breach, which is strictly better than reality and would flatter the veto.

  THE BACKUP HAD THREE DEFECTS, each found by testing rather than by reading:
    1. `shutil.copy2` is NOT safe on a WAL database. `DataRecorder` and
       `dc_recorder` both set `PRAGMA journal_mode=WAL` (persistent on the file),
       so committed rows can sit in the `-wal` sidecar. Copying the `.db` alone
       silently drops them — in test, the copy was not merely short, it was
       unreadable. sqlite3's online backup API checkpoints into one consistent
       file and works while another connection holds the DB open, which
       backfill_overlay_residual.py does.
    2. An UN-timestamped name meant a second `--apply` overwrote the good backup
       with a copy of the already-modified database — destroying the original at
       exactly the moment it is wanted.
    3. A SECOND-granularity timestamp still collides: two runs in the same second
       share a filename and clobber each other anyway. Milliseconds plus a
       never-overwrite guard closes it.
  All three lived in two OTHER scripts too (backfill_overlay_residual.py,
  backfill_lost_calendars.py), which had been backing up WAL databases with
  copy2. One correct implementation now serves all three: `shared/db_backup.py`
  (operator tooling — NOT imported by HYDRA or calypso-broker).

  TEST NOTE, worth remembering: the first version of these tests was source-text
  assertions, and two mutants survived it — swapping the writer's arguments (which
  would put the breach flag in the P&L column) and deleting the "unmodellable"
  filter (whose substring happened to appear elsewhere in the file, so the
  assertion passed for the wrong reason). Both were killed only by rewriting the
  tests to run the script against a real database and read the rows back.

- 2026-09-10 (thirteenth same-day change) Historical analyzers pooled
  incomparable eras. `slot_edge.analyze_slots` and `stop_shadow.analyze` both
  read EVERY row with no date floor, so on variant B they mixed two different
  experiments:
      before 2026-07-24 : dry-run shadow, 10 contracts, 4-slot, SIMULATED fills
      after  2026-07-24 : LIVE paper seat, 7 contracts, 7-slot, REAL fills
  Ranking slots across that boundary produces a confident-looking answer to a
  question nobody asked. NOT hypothetical — the 2026-09-02 decision to cut B's
  11:15 slot was taken on pooled data and had to be reversed.
  New `bots/hydra/analysis_eras.py` holds both boundaries so they cannot drift:
  a constant copied into two analyzers diverges silently, and the failure mode
  is a plausible number over incomparable data, not a crash. Both default to
  the live-era floor; `since=""` (CLI `--since all`) disables it deliberately,
  because studying the pre-swap era on purpose is legitimate — doing it BY
  ACCIDENT is not. Every report prints its window: a number without its window
  is not interpretable.
  THE SUBTLE PART, and the reason this was not a five-minute change: the two
  floors must COMPOSE. `since` is a REGIME floor (which experiment);
  PER_ENTRY_RELIABLE_SINCE (2026-07-02) is a DATA floor (when per-entry
  realized_pnl became trustworthy). slot_edge's cross-check compares summed
  per-entry P&L against summed day totals. Flooring the ENTRY set at 07-24
  while still summing DAY totals from 07-02 reports a "drift" exactly equal to
  the P&L in the gap — a fabricated reconciliation failure caused purely by
  mismatched windows. The cross-check now uses max(since, DATA floor), and both
  the headline totals and the stops query honour the regime floor so every
  number in a report describes ONE window.
  Also floors stop_shadow's spread_snapshots and trade_stops, not just entries:
  a floored entry set with unfloored stops would attribute pre-swap stops to
  live-era entries.
  Tests: 19 new, 7 existing updated. The existing ones now pass `since=""`
  EXPLICITLY with a note, rather than having their fixture dates quietly shifted
  — the point is that the default changed, and hiding that in a fixture would
  defeat the purpose.
  THREE OF MY OWN NEW TESTS WERE VACUOUS on the first pass: they read
  `res.get("xcheck_drift", res.get("drift"))`, and NEITHER key exists — so they
  got None, skipped the assertion under `if drift is not None`, and passed while
  testing nothing. The real keys are `scored_total_xcheck` /
  `daily_gross_xcheck`. This is the third instance today of a test that passes
  while exercising nothing; recorded because the pattern keeps recurring.
  FIVE mutations verified to fail the tests — ignoring the floor (2), reverting
  the cross-check to the data floor alone (2), dropping the data floor from the
  composition (1), stop_shadow defaulting to no floor (2), and flooring
  stop_shadow's entries but not its stops (1).
  Full suite 3351 passed.
- 2026-09-10 (twelfth same-day change) Two fixes that both became MORE urgent
  because of changes made earlier today.
  1. ORDER-011 — MKT-033 booked NOTHING when it could not read a closing price.
  `_try_sell_long_leg` detects a long leg sold externally. When the closing
  execution was unreadable it marked the leg sold, set
  `*_long_sold_revenue = 0.0`, and — the actual defect — never called
  `_book_realized_pnl` AT ALL. The long's value was deleted from realized P&L
  outright. A long option someone paid for is essentially never worth exactly
  zero, so this understated P&L by the whole remaining value of the leg.
  WHY TODAY: the opening-vs-closing filter added to `get_closed_position_price`
  (ninth change) deliberately returns None whenever it cannot distinguish a
  closing execution from an opening one. Correct — but it means this branch is
  now reached MORE often. Fixing the lookup without fixing its fallback would
  have traded a wrong number for a missing one.
  Now estimates from the live bid (the price the long could actually have been
  sold at), books it with commission, and labels it an ESTIMATE in both the log
  and a distinct LONG_SOLD_EXTERNAL_ESTIMATED safety event so it can never be
  mistaken for a fill. FAILS CLOSED on a stale/non-real-time quote or a
  non-positive bid — an estimate off a delayed quote is not better than no
  estimate — and in that case logs CRITICAL that P&L is understated rather than
  going quiet. A readable execution still wins; the estimate is only a fallback.
  2. Every IbkrClient was retained for the life of the process. ibind's
  `auto_register_shutdown` defaults TRUE, and `register_shutdown_handler()`
  runs on EVERY construction. It does two harmful things for a long-lived
  reconnecting process:
    (a) `atexit.register(_close_handler)` where the handler closes over `self`
        — atexit pins the client, its requests Session and its connection pool
        forever. calypso-broker re-auths daily and on every session fault, so a
        broker up for weeks holds weeks' worth of dead clients.
    (b) it captures the CURRENT SIGINT/SIGTERM handlers and installs its own
        chaining to them, so each new client captures the PREVIOUS client's
        handler. One SIGTERM then walks a chain N deep after N reconnects — and
        it overwrites CALYPSO's own signal handlers, in the process that owns
        the IBKR session.
  We need none of it: `disconnect()` already calls `close()` explicitly and
  main.py installs its own signal handlers. The atexit half cannot even fire in
  the strategy processes, which exit through `os._exit()` in `_hard_exit()`
  (2026-09-05) — os._exit bypasses atexit entirely. The accumulation bought
  nothing. Now `auto_register_shutdown=False`.
  `disconnect()` also sets `self._client = None`. close() shut the session down
  but left the object reachable, so a FAILED reconnect left a closed client in
  place with `_connected` already False. `_require_connected` already treats
  `client is None` as not-connected and raises cleanly, so nothing downstream
  sees an AttributeError.
  Tests: 18 new. FOUR mutations verified to fail them — reverting MKT-033 to
  booking nothing (5 fail), accepting a non-real-time quote i.e. failing open
  (1), re-enabling auto_register_shutdown (1), and keeping the stale client
  reference on disconnect (1). One test pins ibind's upstream behaviour so the
  workaround gets re-examined rather than carried forever if ibind changes.
  Full suite 3313 passed.
  DEPLOY: shared/ib_client.py — broker restarts FIRST.
- 2026-09-10 (eleventh same-day change) Three verified audit items, shipped
  together. None changes trading logic.
  1. UNWIND ORDER — close SHORT legs FIRST. The unwind runs because an entry
  failed part-way, so what is held is an arbitrary subset of the four legs, and
  the dangerous subset is always one containing a short without its protective
  long. Every close here is a market order that can fail or be delayed, so the
  ORDER decides how long undefended short exposure survives. Closing longs
  first strips protection off shorts still open; if a later short close then
  fails, the account holds a NAKED short — exactly the state
  `_handle_naked_short` exists to clean up after. Ordering only: every leg is
  still closed, failures handled as before, and sorted() is stable so legs
  within each group keep their relative order.
  2. SLOT ANALYZER — `CANONICAL_SLOTS` was MISSING "12:45". B has run a 7-slot
  grid ending at 12:45 since the 2026-07-24 swap, so every 12:45 entry was
  silently bucketed as "other" and dropped from per-slot scoring. Not cosmetic:
  12:45 is B's BEST live-era slot (+$293/trade, the closest strikes of any slot
  at 26.5pt, and the only slot the hedge's 12:30 cutoff made unhedgeable) — the
  slot most worth measuring was the one being discarded. Any slot_edge output
  produced before today is missing it entirely.
  3. AGENT TIMERS — HERMES (19:00 ET) and HOMER (19:30 ET) both fired roughly
  THREE HOURS BEFORE settlement completed, every trading day. Measured
  SETTLEMENT_COMPLETE times from the bots' own logs (variants B and C):
  09-03 21:45, 09-04 22:32/22:37, 09-08 22:30, 09-09 22:15 — worst 22:37 ET.
  0DTE SPX is PM-settled and IBKR's position feed clears hours after the 16:00
  close, so "after the close" was nowhere near sufficient. Consequence: the
  daily execution analysis AND the trading journal HOMER commits to git were
  both built on unsettled numbers, indefinitely. Moved to 23:00 / 23:30 ET,
  preserving the 30-minute ordering and staying before midnight (HOMER detects
  missing trading days by calendar date, so a next-date run would look like a
  skipped day). Both files' Description ALREADY said "post-settlement" — the
  intent was right and the schedule simply never matched it, which is why this
  went unnoticed: the file documented the behaviour it did not have.
  FOLLOW-UP worth considering separately: a fixed clock time is still a guess
  against a variable event. HERMES/HOMER could refuse to run when the state
  file shows settlement incomplete. That is a code change, deliberately not
  bundled here.
  Tests: 28 new. FIVE mutations verified to fail them — removing the sort (2
  fail), INVERTING it to longs-first (3), removing 12:45 (3), reverting hermes
  to 19:00 (4), and putting homer before hermes (4). Full suite 3295 passed.
- 2026-09-10 (tenth same-day change) Entry rung 1 never had a pricing POLICY —
  it had an arithmetic accident. Capability landed, DEFAULT OFF everywhere; no
  variant's behaviour changes until one opts in.
  MEASURED ON B (2026-07-24..09-09, 65 live entries, 7 contracts): total fill
  gap $1,817.62, of which the LONG legs are $1,575.07 (86.7%) — long_call
  $815.01, long_put $760.06. That is ~38% of B's $4,687.65 net, about $79 per
  trading day.
  TWO SEPARATE DEFECTS, both in round_to_spx_tick:
  (1) BUY uses math.ceil. On a $0.05 book the mid is ALWAYS a half-tick, so the
  limit lands exactly on the ask — every long leg is a taker, deterministically.
  31 of 34 rung-1 long limits parsed from raw logs were exactly the ask; the 3
  exceptions were $0.10 books where ceil(mid)==mid.
  (2) SELL uses round(), and on a half-tick the result is decided by FLOAT NOISE
  plus banker's rounding: 0.575/0.05 is 11.499999999999998 (rounds down, lands
  on the bid, CROSSES) while 0.675/0.05 is 13.5 (banker's rounds to 14, lands on
  the ask, RESTS). Across the 58 one-tick books below $3 the sell limit crosses
  67% and rests 33%, with no trading intent behind the split at all. This second
  defect was flagged "unclaimed" by the audit and is confirmed here.
  So the fix is NOT "flip a rounding mode" — it is replacing an accident with a
  decision. `rung_limit_no_cross`: BUY -> highest tick at or below mid; SELL ->
  lowest tick at or above mid. On a one-tick book that is exactly "join the
  touch"; on a WIDER book it lands INSIDE the spread, a price improvement over
  resting at the touch rather than a concession. Applied ONLY to the two
  0%-slippage rungs. The escalation rungs (5%, 10%, MARKET) are MEANT to cross
  and are untouched.
  WHY THE DOWNSIDE IS BOUNDED: if a passive rung does not fill, the existing
  ladder escalates to 5% -> 10% -> MARKET, i.e. to exactly today's behaviour.
  The cost of being wrong is TIME (up to ~60s more per leg) plus the quote decay
  and partial-fill exposure that come with it — not a worse price floor. That
  partial-fill path pays the spread TWICE on the unwind and fired twice on
  2026-09-09, so the time cost is real, not theoretical.
  WHY IT IS NOT SHADOWED ON C, contrary to the original plan: a dry-run variant
  NEVER REACHES the pricing ladder. `_initiate_entry` routes to
  `_simulate_entry`, and `_place_option_order` has a hard dry-run gate that logs
  SAFETY-DRY-01 and returns None. Enabling this on C would produce exactly zero
  data. Only a variant that actually places orders can answer the fill-rate
  question, so the shadow plan was abandoned rather than run for show.
  Tests: 404. FIVE mutations verified to fail them — swapping floor/ceil so both
  sides cross (237 fail), dropping the epsilon (51), ignoring the $3 tick
  threshold (1), defaulting the gate ON (1), and bypassing the tested config
  reader with an inline copy (1).
  TWO OF THOSE MUTATIONS SURVIVED THE FIRST ATTEMPT, and both were real test
  defects rather than equivalent mutants:
  * the epsilon test hand-picked 0.05/0.50/1.00/2.95/3.00/4.20/10.00 — every one
    EXACTLY representable in binary, so it could not detect the epsilon being
    removed. The prices that actually carry float error are 0.15/0.30/0.60/0.70/
    1.15/4.30... Now parametrised over EVERY tick from $0.05 to $12.00.
  * the config test re-implemented the .get() chain in its own fixture, so it
    passed while the production default was mutated to True — it was testing its
    own copy, not the shipped code. The read is now a module-level
    `deliberate_rung_pricing_enabled()` that the test calls directly, plus a
    wiring guard asserting __init__ uses it rather than a second inline copy.
  Full suite 3267 passed.
- 2026-09-10 (ninth same-day change) `get_closed_position_price` must not
  mistake an OPENING execution for a CLOSING one. Ships in the SAME batch as
  the accountId fix, and that pairing is the point.
  WHY NOW. The function matched on (conid, side) and then took the MOST RECENT
  match. That was harmless only because /iserver/account/trades returned
  nothing on this account — which the previous entry fixes. The moment the
  endpoint answers, this function goes live-fire. Deploying the accountId fix
  alone would have converted a dormant defect into an active one.
  WHY (conid, side) IS SYSTEMATICALLY WRONG HERE, not occasionally wrong: on a
  Brandon variant the butterfly hedge's long leg is pinned at the threatened
  short's OWN strike BY CONSTRUCTION. Its OPENING buy therefore shares conid
  AND side with the short's CLOSING buy. 2026-09-04 had exactly that: Call
  7740, 7/7 @ $2.00.
  AND "MOST RECENT WINS" IS NOT A TIE-BREAK, IT IS THE TRAP. The hedge is
  placed LATER than the leg it defends, so recency selects precisely the wrong
  execution every time. An existing test — `test_most_recent_execution_wins` —
  asserted that behaviour; it is now skipped with the reasoning recorded, and
  replaced by one asserting refusal on the same fixture data.
  WHAT DOES NOT FIX IT, recorded because it is the obvious idea: filtering to
  "executions after the leg opened". The hedge post-dates the leg it defends,
  so it passes cleanly. `not_before` is implemented and wired because it is
  strictly additive (an execution predating the open certainly is not its
  close), but it is NOT the mechanism.
  THE MECHANISM IS REFUSING TO GUESS. Prefer an explicit open/close marker
  when IBKR supplies one (several documented spellings probed; absence treated
  as UNKNOWN, never as a default — the field is doc-sourced, unverifiable
  until the endpoint answers). Then a quantity hint, but only when it isolates
  exactly ONE candidate. Still ambiguous -> return None and log CRITICAL.
  A wrong close price is far worse than none: no price leaves the P&L unbooked
  and loud, while a wrong price books a plausible number that NOTHING
  downstream can catch, because the in-process reconcile is circular by
  construction.
  Both call sites now pass the hints — MKT-033 long salvage and the L-M3
  external close. `contracts` was hoisted above the L-M3 lookup since it is
  now an input to it, not just an output consumer.
  Note `_to_epoch_ms` returns None on an unparseable timestamp, and callers
  must read that as "no cutoff" rather than "cutoff of zero" — otherwise a bad
  timestamp would silently disable the filter it was meant to apply.
  Tests: 31 new + 2 rewritten. Mutations verified to fail them: removing the
  ambiguity refusal (4 fail), ignoring the open/close marker (10), dropping
  not_before (6), disabling the quantity hint (2). A fifth mutation
  (`len(exact) == 1` -> `>= 1`) survived and was confirmed EQUIVALENT rather
  than a test gap — with >= 1 a multi-match still leaves len(matches) > 1 and
  refuses on the next line, so no path differs. Full suite 2863 passed.
- 2026-09-10 (eighth same-day change) /iserver/account/trades was never dead —
  we just never told IBKR WHICH ACCOUNT. One missing kwarg, months of wrong
  conclusions.
  THE SYMPTOM that misled everyone: probing the endpoint over a 7-day window
  containing dozens of real paper fills returned ZERO rows. No error, no
  exception, a clean empty list. That silence is why it was written up as a
  paper-account limitation — including in CLAUDE.md and in this file's own
  entry from earlier today, which said so in as many words.
  THE ACTUAL CAUSE, traced end to end: (1) we construct
  `IbkrClient(use_oauth=True, oauth_config=...)` with NO account_id; (2)
  `$IBIND_ACCOUNT_ID`, ibind's env fallback, is set nowhere in the deploy; (3)
  so ibind's own `self.account_id` is None; (4) ibind's `trades()` does
  `if account_id is None: account_id = self.account_id` — still None; (5) its
  `params_dict(optional=...)` DROPS empty optionals, so the request goes out
  with `days` and no `accountId`; (6) IBKR answers with an empty list.
  THE TELL, which is what actually found it: every OTHER IBClient method
  already passes `account_id=self.account_id` — ELEVEN call sites. The two
  `trades()` calls were the only ones that did not. An asymmetry that stark is
  worth more than any amount of reasoning about what IBKR "probably" does on
  paper accounts.
  WHAT THIS RE-OPENS. `get_closed_position_price` — the documented F5
  closed-position fill-price authority — reads this same endpoint, so it has
  been returning None on EVERY lookup. Its emptiness was also the only thing
  that stopped the L-M3 double-book from firing on 2026-09-04. That is exactly
  why the L-M3 guard had to land FIRST (previous entry, deployed 09:19 ET
  today) and this second: repairing the endpoint without the guard in place
  would have turned a real -$1,225 day into -$2,485.
  STILL UNVERIFIED, DELIBERATELY: that the fix makes records actually appear.
  The mechanism is proven by code-read, not by observation — the endpoint
  cannot be re-probed until the broker restarts, and the broker must not
  restart during RTH. Confirm after tonight's restart by calling
  `get_day_executions(days=7)` and checking for a non-empty list; only then
  update the "dead endpoint" language in CLAUDE.md and the F5 docs. If it is
  STILL empty, the paper-limitation theory returns with one more variable
  eliminated.
  Also note ibind's own docstring advice on this endpoint: "It is advised to
  call this endpoint once per session." We call it per lookup. Not changed
  here; worth revisiting if it proves rate-sensitive.
  Tests: 9 new, including a guard that any FUTURE `self._client.trades` call
  site must also pass account_id — the omission being fixed is precisely the
  kind that gets reintroduced. Mutation (removing the kwarg from both sites =
  the pre-fix state) fails 4 of them.
  DEPLOY: touches shared/ib_client.py, which calypso-broker IMPORTS and whose
  bytecode it holds until restarted. Broker restarts FIRST, then the
  strategies. NOT during market hours.
- 2026-09-10 (seventh same-day change) L-M3: the external-close path could
  book a side's P&L that another path had ALREADY booked. Three vectors, all
  closed. Ships with two stale-doc corrections in the same batch.
  THE INCIDENT. 2026-09-04 on B (the live seat): entry #4's call side expired
  worthless and settlement booked +$140.00 at 16:00:24 ET. After a later
  restart, `_reconcile_recovered_entries_with_broker` reached
  `_handle_position_discrepancies`, saw the conid gone, and tried to book the
  SAME side again — logging "L-M3: E#4 call short vanished but its close price
  is unreadable" at 22:37:24.
  IT WAS SAVED BY AN UNRELATED BUG. The only reason it did not double-book is
  that IBKR's /iserver/account/trades returns ZERO rows on this paper account,
  so the close price came back None. Do NOT treat that as a safety net: it is
  the accident that hid the defect, and a live account plausibly removes it.
  IT WOULD NOT HAVE BEEN A MERE DUPLICATE. `get_closed_position_price` applies
  NO opening-vs-closing filter — it takes any same-side execution at the conid
  in a days=1 window. Conid 907878374 had a real BUY that day: the Brandon
  butterfly's own long leg, 7/7 @ $2.00. On a Brandon variant that is
  SYSTEMATIC, not incidental — the butterfly is pinned at the threatened short
  strike by construction. The second booking would have been
  $140 - ($2.00 x 100 x 7) = -$1,260, turning a real -$1,225 day into -$2,485.
  ROOT CAUSE: two booking paths with DISJOINT idempotency flags. The external
  path gated on ONE flag, `{side}_side_pnl_booked_external`, which no other
  close path sets. Settlement gated on `*_side_expired` / `*_side_skipped` /
  `*_side_pivot_closed` / `*_genuine_stop` and never looked at the external
  flag. Neither could see the other, and the day still "reconciled" because
  that check compares two numbers both descended from `_book_realized_pnl`.
  VECTOR 2, PREVIOUSLY UNNOTICED: `{side}_side_pnl_booked_external` was set by
  setattr and written NOWHERE. Every other disposition flag is persisted to
  hydra_state.json; this one was not, so a restart resurrected it as False and
  the external path could re-book its OWN prior booking. Now persisted in the
  same atomic os.replace save as total_realized_pnl — same reasoning as
  brandon_overlay_booked: a guard restored without the total it protects is
  worse than no guard. Absent key defaults False = pre-fix behaviour = safe.
  VECTOR 3, PREVIOUSLY UNNOTICED (the mirror image): settlement re-booked the
  FULL CREDIT on top of an external booking whenever close_reason was already
  TP/BREACH, because that makes `*_genuine_stop` False. Settlement's guard now
  excludes `*_side_pnl_booked_external` on both sides.
  ORDER OF OPERATIONS IS LOAD-BEARING. The guard reads the side's PRIOR
  disposition BEFORE `setattr(entry, f"{side}_side_stopped", True)` — that
  write would otherwise destroy the evidence the guard needs and make
  prior_stopped always True, silently blocking every legitimate external
  booking. A mutation hoisting the setattr fails 4 tests.
  THE CARVE-OUT THAT MUST NOT BE SIMPLIFIED: the stopped clause is
  `prior_stopped and close_reason not in ("TP","BREACH")`, not a bare
  `prior_stopped`. A Brandon TP/BREACH that closed 0 legs (the 06-04 orphan)
  sets *_side_stopped but books NOTHING, so it must stay bookable. This mirrors
  settlement's own `*_genuine_stop` predicate exactly so the two paths agree on
  what "already booked" means instead of each guessing.
  The skip is LOGGED, naming which flag fired. A silent skip is how this hid.
  Tests: 20 new. FIVE mutations verified to fail them — reverting to the
  single-flag guard (8 fail), bare prior_stopped (1), hoisting the setattr (4),
  dropping settlement's clause (1), dropping the persistence (1). Includes a
  NEGATIVE CONTROL that a genuinely-vanished unbooked side is still booked: a
  guard that blocks legitimate bookings loses real money and would be worse
  than the bug. Full suite 2821 passed.
  ALSO IN THIS BATCH (no behaviour change):
  * strategy_taxonomy display_name "Brandon Narrow (6-slot)" -> "(7-slot)". B
    restored 11:15 on 2026-09-09; the label is the alert identity on the only
    variant that places real orders. Verified against the live VM config, which
    also corrected the config's own stale "11:15 REMOVED" prose. Recorded the
    standing rule from the 2026-09-10 permutation test (whole per-slot effect
    p=0.569; 11:15's entire -$875 was ONE stop on 08-28): no slot moves again
    until it has >=70 live-era hedge-free entries.
  * CLAUDE.md's Fill-prices section named two functions that DO NOT EXIST and
    never did on this branch — `_get_close_fill_price` and
    `_deferred_stop_fill_lookup` (zero defs, zero refs repo-wide). The real
    `_spawn_async_fill_correction` is a DELIBERATE no-op (FIX #75) because
    place_and_wait_for_fill already polls to a terminal state. Corrected, with
    a note not to "restore" a deferred path on the strength of the old text,
    and the dead-endpoint caveat recorded next to source 3.
- 2026-09-10 (sixth same-day change) An INDEPENDENT P&L check — the first one
  in this codebase that is not circular.
  THE PROBLEM. Every existing reconciliation compares two numbers descended
  from the SAME accumulator: `_book_realized_pnl` increments
  `daily_state.total_realized_pnl` and `entry.realized_pnl` in one statement
  pair, and `daily_summaries.gross_pnl` derives from that same total. They
  cannot disagree by construction, so they can only catch a booking site that
  forgot `entry=`. A WRONG booked amount, a MISSING booking and a DOUBLE
  booking are ALL invisible to them — and all three have bitten this codebase.
  EXECUTIONS WERE THE FIRST CHOICE AND DO NOT WORK ON THIS ACCOUNT. Added
  `IBClient.get_day_executions` (allowlisted) and probed live: IBKR's
  `/iserver/account/trades` returns ZERO records over a 7-day window that
  contained dozens of real paper fills — no error, empty list, endpoint called
  correctly. Recorded here because it also means `get_closed_position_price`,
  which reads the same endpoint and is documented as the F5 fill-price
  authority, is very likely returning nothing on paper too. Worth its own
  investigation. The method is kept: it is read-only, it is the right anchor on
  a live account, and it returns the raw record so the shape can be discovered
  when it does start reporting.
  WHAT WORKS INSTEAD: IBKR publishes its own realized P&L in the account ledger
  (`get_balance()` -> `raw_ledger.USD.realizedpnl`), and `get_balance` was
  already allowlisted. That figure shares no code path with ours.
  `_reconcile_pnl_against_broker` runs at settlement, right after the
  in-process reconcile, and logs the drift.
  LIVE SEAT ONLY. A dry-run variant places no orders, so the broker's realized
  P&L reflects OTHER variants' activity — comparing a simulated P&L against it
  would alarm on every close. Returns `{"skipped": "dry_run"}`.
  SEMANTICS DELIBERATELY UNVERIFIED, AND SAID SO. It is not established whether
  IBKR's `realizedpnl` is net of commission, nor exactly when it resets — it
  read 0.0 on a flat pre-market account, consistent with a daily reset but not
  proof of one. So the drift is computed against BOTH our gross and our net and
  the log says which is closest; the first real trading day will show which
  tracks. It LOGS and does NOT alert until then, so an unverified comparison
  cannot cry wolf on the live seat.
  Skip reasons are returned distinctly (`dry_run` / `no_realizedpnl_field` /
  `error`) rather than a bare None. That is not cosmetic: a bare None made
  "IBKR gave us no field" indistinguishable from "the call raised", and a test
  written against it PASSED while the guard was mutated away — because
  float(None) raised into the error handler and produced the same None. The
  distinct reasons are what make the guard testable at all.
  Tests: 10 new + a broker contract case (the suite enforces one per allowlisted
  method — a good guard that caught the omission). Three mutations verified to
  fail them.
- 2026-09-10 (fifth same-day change) ROOT-CAUSE the overlay attribution gap:
  persist the aggregate-only total instead of re-deriving it.
  The earlier entry called this "attribute by entry_number rather than object
  identity". THAT DIAGNOSIS WAS WRONG — `_brandon_settle_hedges` already looks
  the entry up by entry_number (brandon/strategy.py:2594). The real failure is
  that the entry is ABSENT from `daily_state.entries` entirely at settle
  (post-close / cross-day restart), which is a legitimate state, and the
  aggregate-only booking that follows is correct.
  THE ACTUAL BUG is one level down: `_unattributed_overlay_pnl()` DERIVED the
  gap from `_brandon_hedge_settlements`, which is NOT persisted — so the very
  restart that CAUSES an aggregate-only booking is the one that loses the record
  of it. The scalar failed in exactly the situation it was built for. That is
  why 2026-07-07's column read 0.0 against a real -$2,532.58, and why the column
  had never held a non-zero value in B's entire history.
  FIX: accumulate `_brandon_unattributed_overlay` at the booking site, where the
  fact is known, and persist it in hydra_state.json alongside
  `_brandon_overlay_booked` — the guard it belongs with, written in the SAME
  save (a guard restored without its amount is the 2026-07-18 failure mode in
  reverse). Reset it on the new-day reset, immediately after the guard: it is a
  PER-DAY total, and left running it would carry yesterday's overlay into today
  and manufacture drift on a clean day. The old derivation is retained as a
  fallback for objects built before the field existed.
  Read with `is not None`, NOT truthiness: 0.0 is falsy, and falling through to
  the derivation on a legitimate zero could resurrect a stale in-process
  settlement the daily reset had correctly cleared.
  DEFECT I INTRODUCED AND THE SUITE CAUGHT — recorded because the lesson is
  more valuable than the fix: the first version accumulated with a bare
  `self._brandon_unattributed_overlay += s.total_pnl`. That sits INSIDE the
  ATOMIC BOOK + GUARD block, whose entire documented contract is "pure
  arithmetic only, no logging/Telegram/I/O of any kind, so nothing here can
  raise partway through and leave a booked amount without its guard". A bare
  `+=` raises AttributeError on any object lacking the field — which is exactly
  a raise between a booking and the guard flip, i.e. the reproduced double-count
  of 2026-08-20 that this block was restructured to prevent. Two existing tests
  in test_realized_pnl_recording.py failed on it. Now uses getattr with a
  default so it cannot raise. When a comment says a block must not raise, adding
  an attribute access to it is not a small change.
  Tests: 9 new. Three mutations verified to fail them. Also worth recording: the
  truthiness mutation initially PASSED, because the test used an empty
  settlement list so both branches returned 0.0. Rebuilt so the branches
  disagree — stored 0.0 against a stale -$1,960 settlement — which is the real
  hazard. A test that passes against the bug is worse than no test.
- 2026-09-10 (fourth same-day change) ORDER-010 round-trip PRICE P&L on failed
  entries, and the 2026-07-07 overlay residual back-filled.
  UNWIND PRICE P&L. When an entry fails part-way, `_unwind_partial_entry`
  closes the legs that did fill. Since 2026-08-20 it booked the round-trip
  COMMISSION — but the code's own note conceded that "market-order slippage on
  this round trip is NOT separately tracked". That slippage is real money: each
  leg was a genuine broker fill on the way IN and again on the way OUT, at a
  market order, so the round trip almost always loses the spread. Leaving it
  unbooked understated the true cost of a failed entry in BOTH the day
  aggregate and the per-entry number. NOT hypothetical — this path fired TWICE
  on 2026-09-09 on the live seat (failures at leg 3 and leg 4, unwinding 2 and
  3 legs). Now books `(open - close)` for shorts and `(close - open)` for longs,
  x100 x contracts, from `entry.legs[name].fill_price` and the close's own
  `fill_price`. Wrapped so a booking failure can never cost us the close —
  closing the leg matters more than measuring it — and a missing price logs a
  WARNING and still books the commission.
  OVERLAY RESIDUAL. slot_edge had reported an unexplained "$2,533 attribution
  miss" over its reliable window. Measured per-day: the WHOLE residual is ONE
  DAY — 2026-07-07, gross 392.42 vs entries 2,925.00, drift -2,532.58. Every
  other day reconciles to exactly $0.00. Cause: overlay P&L is normally
  attributed to the entry it defended (correct by design), but the settler
  looks that entry up by OBJECT IDENTITY, so a restart between placing the
  hedge and settling it drops the link and books aggregate-only. The v13 column
  `unattributed_overlay_pnl` exists to record exactly this — and had NEVER
  carried a non-zero value in B's history, so slot_edge's overlay adjustment
  was a permanent no-op. Back-filled via scripts/backfill_overlay_residual.py
  (dry-run by default, backs up first); residual after adjustment is $0.00 and
  slot_edge's drift warning is now correctly silent.
  DAY-LEVEL ONLY, deliberately: which entry the hedge belonged to is
  permanently lost, and guessing would be worse than leaving it unattributed.
  The root cause — attribute by entry_number rather than object identity — is a
  separate strategy-side change and is NOT done here.
  NAKED-SHORT CLOSE — now booked too (same-day follow-up). The earlier note
  here said this needed a uic->entry lookup; it did not. All three call sites
  already have `entry` in scope, so `_handle_naked_short` simply takes it as an
  optional argument. Optional, not required, so a missing entry can never block
  an emergency close — it logs a WARNING and closes anyway.
  It also now RETURNS whether the position was confirmed closed, and the callers
  drop that leg from `filled_legs` on success. That matters: the naked leg is in
  `filled_legs` too, so without it `_unwind_partial_entry` fires a SECOND close
  at an already-flat position.
  The gap was specifically on SUCCESS. On failure the leg stays in filled_legs
  and the unwind closes and books it; on success the position was already flat,
  the unwind's close could not fill, and the P&L was simply lost. A test pins
  that a FAILED close returns False, so the two paths can never both skip it.
  Variant G is untouched — `requires_protective_wings=False` still returns
  early, since it holds naked shorts by design.
  Tests: 10 new (tests/test_unwind_roundtrip_pnl_2026_09_10.py). Two mutations
  verified to fail them, including the short/long sign flip — the error most
  likely to be made here and the one that would silently invert every unwound
  long's P&L.
- 2026-09-10 (third same-day change) slot_edge refuses to score the era whose
  stop records are SIGN-FLIPPED — the analyzer had been publishing -$21,045
  against an actual +$40,277.
  ROOT CAUSE, found by tracing rather than guessing: before commit 4ce94e5
  (2026-07-14), `_record_stop_to_db` guarded on
  `if actual_close_cost and credit:` — a FALSY test. In dry-run
  `_close_position_with_retry` returns no fill (SAFETY-DRY-04), so
  `side_close_cost` is 0.0, which is falsy, so a profitable Brandon
  take-profit fell through to the placeholder `-(stop_level - credit)` and was
  persisted as a large PHANTOM LOSS. Variant B was dry-run for its entire
  pre-swap life and its dominant exit is TP at 80% credit — a PROFIT — so most
  pre-v12 B rows sit in trade_stops as roughly minus-the-stop-level.
  strategy.py:6208's own comment names the case: B's 07-13 E3 booked
  -(2000-500) = -1500 instead of +500.
  slot_edge's `reconstruct_entry_pnl` trusted `trade_stops.net_pnl` verbatim,
  so it inherited the phantom losses wholesale. It already had a
  `_PER_ENTRY_RELIABLE_SINCE = 2026-07-02` constant but used it ONLY for the
  cross-check, never to gate what it SCORED. Now scoring requires BOTH a
  non-NULL v12 `realized_pnl` AND a date in the reliable era; everything else
  counts as `unscored` and is excluded from every mean, CI and verdict.
  Verified on B's live DB: the headline moves -$21,045 -> +$17,062, exactly the
  sum of the trustworthy rows, and the reconstruction fallback count drops to 0.
  NOT REPAIRABLE, deliberately not attempted: the true close cost was never
  captured in dry-run, so the correct value does not exist in the DB. Marking
  the era unscored is the honest treatment. `reconstruct_entry_pnl` is retained
  for its unit tests and for any future non-dry-run backfill.
  THIS COST A REAL DECISION. A per-slot analysis run on the contaminated
  full-history output this week produced a conclusion that had to be discarded.
  With scoring gated, 11:45 reads +$191 rather than negative.
  ALSO ESTABLISHED, and it corrects something stated earlier: the post-swap
  "exact 0.00 reconciliation" between sum(trade_entries.realized_pnl) and
  daily_summaries.gross_pnl is NOT independent validation. `_book_realized_pnl`
  (base_strategy.py:3960-3962) increments `daily_state.total_realized_pnl` and
  `entry.realized_pnl` in the SAME statement pair, and gross_pnl derives from
  that same accumulator — so the two cannot disagree by construction. It can
  only catch a booking site that forgot to pass `entry=`. Treat it as an
  internal consistency check, never as proof of correctness. A genuinely
  independent check would reconcile against broker-side truth (IBKR
  /iserver/account/trades executions, or the account cash delta), which shares
  no code path.
  STILL OPEN (not fixed here — an emergency path on the live seat deserves its
  own pass): `_handle_naked_short` (base_strategy.py:3646-3742) closes a real
  position via `_close_leg_order` and books NO realized P&L at all — neither
  per-entry nor to the day aggregate. It affects both equally, so it produces
  no drift between them and the consistency check above cannot see it.
- 2026-09-10 (second same-day change) Phase-0 remainder: concurrency source,
  entry guards, edge era filter, and the metrics sync the back-fill needed.
  CONCURRENCY SOURCE. Losing a calendar from the sidecar silently FREED the
  concurrency slot — D opened a fresh calendar the next session, all three
  times. `_dc_open_calendar_count()` now takes max(in-memory, DB-unfinished).
  IMPORTANT: the obvious fix — "count real broker positions instead", which is
  what the original scope item said — would have been a SERIOUS REGRESSION. D
  and E are dry-run-locked, so `get_positions()` returns nothing for them; the
  count would read 0 forever and the cap would STOP BINDING ENTIRELY. The DB is
  the only source that knows about a dry-run calendar. When a real-order path
  exists, add the broker count as a THIRD term of the max(), never a
  substitute. A test pins that the broker is not consulted.
  A lost position now keeps occupying its slot until resolved, which with
  `_dc_detect_lost_positions`' HIGH alert closes the loop: lost -> alerted ->
  slot blocked -> operator back-fills -> slot frees.
  ENTRY GUARDS. `grep -n assert double_calendar_strategy.py` returned NOTHING
  before today. Added: inverted strikes abort the entry (call at or below put
  is not a double calendar — reachable when the delta picker degrades on a thin
  chain, the same failure class as B/C picking ~0.5-delta strikes on
  2026-07-17); and `_validate_dc_dte_window` rejects short_dte_min < 1 at
  construction. That second one is a coexistence guard, not hygiene: a 0DTE
  near leg would put D on the SAME EXPIRY as the 0DTE variants sharing this
  account, and identical strike + expiry = identical conid, which IBKR MERGES.
  ERA FILTER. `analyze_calendar_edge(since=...)` / `--since`, defaulting to
  DEFAULT_MULTIDAY_ERA_START = 2026-07-20, the first multi-day-hold entry.
  Everything earlier ran under `eod_close_if_no_transform: true` at full-touch
  fills — 19 trades, 0 wins, -$4,877.40 — and measures a config, not a
  strategy. The boundary date is INCLUSIVE; a test pins that.
  METRICS SYNC — closing a loose end the 2026-09-09 back-fill created. Writing
  dc_outcomes alone was NOT enough: hydra_metrics.json derives from
  daily_summaries in a DIFFERENT database (backtesting.db), which the back-fill
  never touched. D read -$6,129.05 in metrics against -$6,458.40 in
  dc_outcomes — two lifetime figures for one strategy. The back-fill script now
  also adds each lost position's P&L to the daily_summaries row for the day it
  was last seen, so _reconcile_cumulative_metrics_from_db self-heals
  cumulative_pnl at the next settlement with no new machinery. Idempotency is
  explicit via a `dc_metrics_adjustments` ledger keyed on strategy_id, because
  the two halves can be (and were) applied in separate runs.
  Tests: 17 new (tests/test_calendar_phase0_remainder_2026_09_10.py); three
  mutations verified to fail them.
- 2026-09-10 IBKR percent-suffixed field parsing — the one-line bug that cost a
  year of a wrong premise.
  `IBClient._parse_quote_row`'s inner `f()` did a bare `float(v)` inside a
  try/except that swallowed ValueError. IBKR returns implied volatility
  (field 7633) as a PERCENT-SUFFIXED STRING — '11.8%' — so `float('11.8%')`
  raised and `iv` silently became None on every read. No percent-stripping
  existed anywhere in the repo.
  WHAT IT COST: we concluded IBKR does not return IV for SPXW at all. That
  conclusion is recorded in the 2026-06-15 VM-probe note in this very file, and
  it became NO-GO REASON 2 in docs/migration/D_GOLIVE_SCOPE_AND_AUDIT.md —
  "the edge signal is unobservable; D trades its own edge blind" — used to argue
  against building strategy D. It is FALSE. A 2026-09-09 probe of D's own open
  position returned all four legs with live IV and a complete term structure
  (call front-back +1.6 vol pts, put +2.1, both front > back, the favourable
  calendar condition). Correct that VM-probe note and that NO-GO reason.
  A percent string now converts to a FRACTION (11.8% -> 0.118). Choosing the
  unit was free: no consumer has ever received a non-None value.
  VERIFIED BEFORE SHIPPING that this activates NO dormant decision path —
  gex_provider takes its IV from POLYGON not IBKR (so B's live GEX subsystem is
  untouched); the `iv` surfaced by strategy.py's _read_option_greeks has no
  consumers at all; and calendar _dc_read_iv feeds only
  _dc_probe_two_expiry_data, which has zero runtime call sites. The fix stops
  discarding data; it changes no decision.
  DELIBERATELY NOT FIXED: IBKR also decorates PRICE fields with a leading 'C'
  (close) or 'H' (halted) — 'C7638.04' — which this parser likewise turns into
  None. Real second bug, but changing price parsing would alter
  after-hours/settlement behaviour on the LIVE seat, the same class of change
  behind the 2026-07-06 stale-SPX phantom. A test pins that prefixes still
  return None so the omission is a recorded decision, not mistaken coverage.
  DEPLOY: shared/ib_client.py is imported by calypso-broker, which holds loaded
  bytecode until restarted — broker FIRST, verify /health, then the strategies.
  Tests: 13 new (tests/test_ib_iv_percent_parse_2026_09_10.py); the mutation
  that reverts the percent handling fails 5 of them.
- 2026-09-09 (third same-day change) Vanished-position watchdog + the
  LOST_FROM_TRACKING back-fill (Phase 0.6).
  THE INCIDENT: a calendar lives in two places — dc_open_trades.json
  (authoritative for monitoring) and dc_calendar_entries (the record) — and is
  only FINISHED when it also gets a dc_outcomes row. Five positions fell out of
  the sidecar without one, so they stopped being monitored and were never
  booked as a win or a loss: D's dctm_20260618_001 ($2,290 debit),
  dctm_20260803_001 ($950), dctm_20260813_001 ($1,590); E's spydc_20260722_001
  and spydc_20260805_001. D's lifetime excluded three whole positions; E was
  missing two of its five entries — 40% of its record. Every one was found by
  manual audit, never by an alarm. Losing a position also FREED THE CONCURRENCY
  SLOT, so a fresh calendar opened the next session — in a real-order world
  that silently doubles exposure.
  The write-ordering race behind them was fixed 2026-08-18
  (_reset_for_new_day's re_save_needed) and ALL FIVE predate that fix, so this
  is a DETECTOR, not the fix: _dc_detect_lost_positions() runs after the
  sidecar load and alerts HIGH on any entry the DB has open that the sidecar
  does not hold. The open position is correctly NOT flagged (negative control).
  BACK-FILL: scripts/backfill_lost_calendars.py, dry-run by default, books each
  lost entry as terminal_state='LOST_FROM_TRACKING' with its LAST OBSERVED
  MARK. Read that literally — the position was never closed and nobody knows
  what it would have settled at. Attribution of historical marks is by TIME
  WINDOW (pre-v3 snapshots carry no strategy_id), sound only because
  dc_max_concurrent=1; the script refuses to run if it sees overlapping entries.
  Measured: D -$398.75 across 3, E -$76.00 across 2 — FAR smaller than the
  "worst case -$10,959" a 2026-09-06 analysis projected by assuming the whole
  debit was lost. Corrected: D -6,059.65 -> -6,458.40, E -109.00 -> -185.00
  (dc_outcomes sums; D's -6,129.05 headline also carries commission).
  CRITICAL PREREQUISITE, caught before writing any row: dc_edge segmented ONLY
  on "did it transform", so a LOST_FROM_TRACKING row would have landed in
  calendar_mvl — the TRUSTWORTHY segment — and contaminated the single number
  that answers "does D's calendar leg have an edge". Booking them without that
  filter would have been worse than leaving them out. dc_edge now has a third
  segment, lost_untracked, excluded from the verdict and carrying an explicit
  "NEVER CLOSED" caveat. A test proves a fabricated +$5,000 lost row cannot
  move the verdict.
  Tests: 9 new (tests/test_lost_calendar_watchdog_2026_09_09.py). Three
  mutations verified to fail them.
- 2026-09-09 (second same-day change) Calendar schema v3 — record EVERY
  transform-gate evaluation, and give snapshots a trade identity.
  THE GAP: D's transform gate is the strategy's whole thesis (the calendar leg
  is 0-for-23). Only the evaluations that FIRED were ever persisted: 2 rows, in
  the entire history of the strategy. Everything else went to a rotating log.
  So the central question was being answered from a 2-of-8 binary while the
  distance-to-gate was computed and thrown away.
  CORRECTION, verified after this shipped — the commit message for c645b8e and
  an earlier version of this entry both said the gate is "evaluated on every
  monitoring tick, order 600 times per trade". THAT IS WRONG.
  double_calendar_strategy.py:606 gates the call on
  `pnl_move_pct >= dc_profit_trigger_pct` (7.5%), so _dc_attempt_transform only
  runs once a position is ALREADY up 7.5% from its opening mark. The "~4,700
  evaluations" figure quoted from the 2026-09-06 forensic does not describe
  this call site.
  This does NOT reduce the table's value — the evaluations worth recording are
  exactly the ones near the gate, and the P&L trajectory below the trigger is
  already in dc_calendar_snapshots. But it does change WHEN data appears, and
  how much: expect tens of rows around a transform decision, not hundreds per
  trade. For scale, only 23 of 50,292 calendar-phase snapshots (0.05%) ever
  showed raw pnl/debit >= +7.5% — though that understates the gate's own
  measure, which is move-from-entry and therefore ~15 points higher because
  opening_pnl carries the birth toll.
  ALSO: dc_max_concurrent defaults to 1 and D currently holds an open
  TRANSFORMED position (dctm_20260901_001, short expiry 2026-09-11), so D will
  not open a new calendar — and this table will not receive its first row —
  until that position settles.
  NEW TABLE dc_transform_attempts — one row per evaluation, outcome in
  {fired, below_threshold, arb_rejected, incomplete_quotes}, carrying the
  credit, the threshold, the margin, all six modelled leg prices, and the
  credit at agg=0 AND agg=1. That last part matters: it makes the gate
  recomputable offline at ANY fill aggressiveness, which is the input that
  decides this strategy and has never been validated against a real order.
  A test pins the interpolation identity against the acting credit.
  ATTRIBUTION: dc_calendar_snapshots gains strategy_id + entry_date. It only
  carried entry_number, which is ALWAYS 1 on D and E (verified against the
  live DBs — the distinct set is literally [1]), so 59,305 D rows and 69,660 E
  rows could not be tied to a specific trade except by guessing from
  timestamps.
  OVERWRITE GUARD: a UNIQUE index on dc_outcomes.strategy_id. The PK is
  (entry_date, entry_number) and INSERT OR REPLACE keys on it; with
  entry_number pinned at 1 that silently overwrites if two entries ever share
  an entry_date. Additive (an index, not a table rebuild). No collision has
  occurred, but the concurrency slot HAS been freed early three times by the
  vanished-position bug, which is exactly the path that would cause one.
  ALSO FOUND: E has lost 2 of its 5 entries from tracking (spydc_20260722_001,
  spydc_20260805_001 have no dc_outcomes row) on top of D's 3. Proportionally
  worse than D. The watchdog for this is still TODO (Phase 0.6).
  Telemetry is fire-and-forget throughout — a recording failure must never
  cost a trade (precedent: 2026-09-03, when a recording-path guard froze a
  live position's P&L for a whole session).
  Tests: 13 new (tests/test_dc_transform_attempts_2026_09_09.py). Four
  mutations verified to fail them. NOTE: the mutation run initially produced a
  spurious result because rapid file-swapping left a stale __pycache__ entry
  whose mtime matched — the same class of gotcha as the deploy rule about
  clearing bytecode. Re-run with cache clearing between mutations.
- 2026-09-09 Strategy D Phase 0.1/0.3 — charge commissions in the risk-free
  gate, and stop the transformer firing on arbitrage-impossible quotes.
  WHY THIS IS THE WHOLE BALLGAME FOR D: D's calendar leg is 0-for-23
  (scripts/analyze_calendar_edge.py --variant d: mean net return-on-debit
  -24.95%, CI95 [-29.75%, -20.15%], 0W/23L). Every dollar D has ever made came
  from the "risk-free transform", so that gate IS the strategy's thesis.
  DEFECT 1 — the gate charged NO commission. Worst-case IC value at expiry is
  exactly wing*100*n and the threshold was exactly net_debit + wing*100*n, so
  worst-case realized P&L was exactly $0 BEFORE fees: zero margin by
  construction, and any omitted cost makes the real outcome negative. On top of
  that the transformer's own 4 legs (sell 2 longs, buy 2 wings) booked zero
  commission ANYWHERE, and dc_edge derives commission from close_commission —
  which is $0 for a transform that settles at expiry — so D's only winner was
  scored entirely fee-free. risk_free_threshold() now adds open_commission +
  4 * commission_per_leg * contracts (8 legs; SPXW is European cash-settled so
  a held-to-expiry IC pays no closing commission). The rate is stamped on the
  entry at open so the threshold cannot be computed without it. Entries that
  never stamped it reproduce the old threshold exactly, so historical rows are
  unchanged.
  MEASURED (scripts/rescore_d_transforms.py, new): both transforms still clear,
  but they are not comparable. dctm_20260818_001 — D's ONLY settled winner —
  goes from "risk-free by $11.50" to $2.30, which is 0.16% of its own credit,
  i.e. indistinguishable from zero under a fill model that has never met a real
  order. dctm_20260901_001 keeps $154.20 (9.89%). So D's record is one genuine
  transform and one that is noise, not two wins.
  DEFECT 2 — no arb sanity on the transform's inputs, AND IT HAD ALREADY FIRED.
  _CAL_ARB_EPS guards only the CALENDAR phase inside _dc_refresh_marks; the
  transform gate checked nothing and read its legs in THREE separate quote
  batches. The wing enters transform_credit with a MINUS sign, so a stale or
  too-cheap wing inflates the credit in exactly the direction that fires a bad
  transform. Real case: dctm_20260901_001 transformed into a 7580/7575 put
  vertical — 5pt wide, a $500 ceiling — recording put_spread_credit $538.40
  (the next snapshot confirms short_put 49.15 vs long_put 43.766 = 5.384).
  At least $38.40 of that trade's $154.20 margin is not obtainable.
  Now: all six legs are read in ONE atomic batch, each side is checked against
  the wing width before the gate, and the booked side credits are clamped to
  the vertical's ceiling.
  ALSO: the [DCTM-RISKFREE] log no longer claims "max loss $0" — it prints the
  actual margin over a fee-inclusive threshold and names the unvalidated fill
  aggressiveness. evaluate_risk_free()'s docstring now states plainly that it
  is NOT an independent check (the gate tests the same inequality on the same
  numbers); it is the hook for a real post-fill verification later, and the
  transform now fails CLOSED if the two ever disagree.
  Tests: 12 new (tests/test_d_riskfree_commissions_and_arb_2026_09_09.py).
  Four mutations verified to fail them. NOTE FOR FUTURE READERS: the first
  version of the 09-01 regression test passed even with the arb guard deleted —
  it used cheap longs, so the CREDIT gate rejected it and the test proved
  nothing. It is now constructed so the credit gate demonstrably passes
  ($1,560 vs a $1,395 threshold) and only the arb guard can reject it.
- 2026-09-07 Calendar schema v2 — record every mark at MID and FULL TOUCH, so
  the fill assumption stops being unfalsifiable. Also sets E's fill model.
  THE PROBLEM: dc_calendar_snapshots v1 stored only the post-haircut leg price
  and discarded the bid/ask that produced it. That made it IMPOSSIBLE to answer
  the one question that decides D and E — "what would this have done at a
  different fill assumption?" The 2026-09-06 forensic needed exactly that and
  could not do it: it found D had run 19 trades at full touch (agg=1.0) because
  `dry_run_fill_model: 0.5` was written as a bare scalar under the
  double_calendar sub-block, a form the pre-0043298 reader silently ignored
  until 2026-07-20 — and ~74% of D's -$4,877 same-day-era loss was that modeled
  crossing cost, at double the intended setting, unrecoverable after the fact.
  THE FIX: `_dc_fill_price` gains `agg`/`slip` overrides so the same quote can
  be priced at mid (0,0) and full touch (1,0) alongside the acting fill. Two new
  helpers, `_dc_calendar_value_at` / `_dc_net_debit_at`, mirror
  CalendarEntry.calendar_value and the entry-debit computation exactly. Both
  endpoints are recorded, making ANY aggressiveness an exact linear
  interpolation: value(a) = mid + a * (touch - mid). Pinned by a test.
  SCHEMA: DCDataRecorder 1 -> 2, additive ALTER TABLE migration (this DB holds
  D's and E's entire history and must never be rewritten). New columns:
  dc_calendar_snapshots += mid_calendar_value, touch_calendar_value, fill_agg,
  fill_slip; dc_calendar_entries += mid_net_debit, touch_net_debit. Pre-v2 rows
  keep NULL, deliberately NOT 0.0 — the information was never captured, and 0.0
  would read as "the calendar was worth nothing at mid".
  RECORD-ONLY: the detail is computed AFTER the mark-sanity guard and wrapped so
  a failure can never affect a trading decision. A test asserts _dc_refresh_marks
  still commits marks and returns True when the helper raises — the 2026-09-03
  incident (1,138 rejected marks in one session) is the precedent for why a
  recording path must never be able to freeze a live position's P&L.
  VARIANT E: had NO fill-model key anywhere, so it fell through to the code
  default of 1.0 while D ran at 0.5 — meaning the two members of the
  calendar_multiday comparability group were simulated under DIFFERENT cost
  assumptions, making the D-vs-E head-to-head (the whole point of the group)
  invalid. Set to 0.5 to match D. Chosen for CONSISTENCY, not accuracy: neither
  value has ever been validated against a real fill. Schema v2 makes the choice
  re-derivable rather than baked in.
  ALSO: scripts/probe_calendar_spread.py — a READ-ONLY probe that quotes a live
  D-style SPX calendar and reports the real spread and the round-trip cost at
  each aggressiveness, to check the forensic's 14.3%-of-debit figure against a
  live chain. Places no orders. It cannot answer whether a limit order near mid
  would FILL — only a real order can.
  Tests: 20 new (tests/test_dc_mid_touch_recording_2026_09_07.py). Five
  mutations verified to fail it: reusing the liquidation actions for the entry
  debit, coalescing NULL to 0.0, dropping the migration, letting the
  record-only failure abort the mark refresh, and ignoring the agg override.
- 2026-09-06 (third same-day change) STATE-004 restart-gap backstop.
  THE GAP: `_reset_for_new_day()` — where the overnight-position check lives —
  only fires when a RUNNING process observes the ET date change under it. On a
  day where no process survives across ET midnight (VM reboot, crash storm, a
  deploy straddling midnight), `main.py:run_bot` seeds `last_day = today` and
  `strategy.py` stamps `daily_state.date = today` unconditionally at startup,
  so the reset never runs and STATE-004 is silently skipped for that day.
  Real in code; LATENT in production — all 7 units logged "Resetting for new
  trading day" on every date from Aug 14 to Sep 6, so the gap has never yet
  cost an actual check.
  HONEST VALUE FRAMING (found by the adversarial review, recorded here so the
  next reader doesn't over-rate this): the missed check is NOT an unexamined
  blind spot. `_check_hourly_reconciliation`'s orphan sweep runs on the FIRST
  market-hours tick (`_last_reconciliation_time` is None) and fires
  logger.critical + a CRITICAL alert ~2 minutes after the open on a genuine
  overnight leg. So the real delta this buys is halt-BEFORE-the-open instead
  of CRITICAL-alert-AFTER-it — worth having, not a hole being plugged.
  THE FIX: the check body moved to `_run_overnight_position_check()`, which
  returns CLEAN / POSITIONS_CONFIRMED / READ_FAILED rather than deciding
  policy. `_reset_for_new_day` keeps its historical policy byte-for-byte
  (including halting on a failed read — the statements after it wipe
  daily_state). A new pre-market hook `run_overnight_check_if_owed()` runs the
  same check from main.py when owed. `overnight_check_date` is persisted and
  restored (same-day only) so the check runs at most once per ET day across
  restarts; it is stamped ONLY on the clean path, so a halt or a read failure
  leaves it owed and re-derived.
  THE REVIEW'S BLOCKING FINDING, and why READ_FAILED must not halt on the hook
  path: a green broker `/health` only proves the SESSION family is up.
  `get_positions` runs on the independent PORTFOLIO family with its own
  circuit breaker, shared by all 7 processes through the one broker. The naive
  design (lift the body verbatim, keep its read-failure latch) would halt the
  live seat — no entries AND no stop monitoring — for a whole session on a
  FLAT pre-market account, clearable only by another restart, on exactly the
  day a restart just happened. The hook now logs WARNING + a MEDIUM
  DATA_QUALITY alert and leaves the check owed to retry.
  WINDOW: `OVERNIGHT_CHECK_WINDOW_END_ET = 09:20`. The check reads the WHOLE
  account (no symbol/variant filter), so it must complete before ANY variant
  can legitimately hold a position. The fleet floor is 09:30, NOT B's 09:45 —
  variant F sets `entry_times = [09:30]` and is event-triggered from the open.
  09:20 leaves ~10 min over the check's own ~4-minute worst-case retry budget.
  The same market-closed branch also runs at 16:30 with 0DTE legs legitimately
  open, which is why the guard is "before the window ends", not "market
  closed". Two tests pin this invariant.
  NOT TO BE CONFUSED WITH the separate, still-unbuilt work of SCOPING
  STATE-004 to per-variant conids for D/E coexistence — that one is a go-live
  gate that cannot bind until D/E have an execution path at all (see the same
  date's correction in docs/NEXT_STEPS.md), and two design attempts at it were
  adversarially refuted. This change is about WHEN the check runs, not WHAT it
  scopes to.
  Tests: 22 new (tests/test_state004_restart_gap_2026_09_06.py) + the 13
  existing STATE-004 tests still green (one assertion updated: the clean path
  now saves twice — once for the stamp, once at the end of the reset).
  Three mutations verified to fail the new suite: halting on READ_FAILED,
  dropping the stamp, and nesting the restore inside the Brandon `hasattr`
  guard (which would restore on B/C only and re-alert A/D/E/F/G every restart).
- 2026-09-06 (second same-day change) GEX width floor SHIPPED LIVE —
  `gex_provider.MIN_CLUSTER_STRIKES = 2` is now the default everywhere, one
  day after landing as an opt-in parameter.
  WHY IT SHIPPED INSTEAD OF STAYING SHADOWED, which is the point worth
  recording: it was MEASURED inert for B's live entry selection rather than
  assumed to be. Across all 44 real BRANDON-GEX-ADJ SKIPs in the log-retention
  window the cited zone widths were 30(x1), 75(x4), 110, 145, 205(x2),
  210(x3), 250(x5), 270(x3), 295(x2), 330, 335(x4), 350, 355, 375(x2),
  380(x4), 385(x4), 395, 400(x3), 405 — the NARROWEST is 30pt = 7 contiguous
  strikes at SPX's 5pt increment. A floor of 2 changes none of them. Removing
  clusters can only ever reduce SKIPs, and every SKIP that fired cited a
  cluster that survives the floor, so the historical veto record is unchanged
  by construction. What the floor removes is (a) the FUTURE case the live
  2026-09-04 profile proves is real — NEG[7715-7715], one strike, 16.94%, the
  single strongest negative cluster on that board, which simply never happened
  to align with a strike we were selling — and (b) the sole source of the
  defensive overlay's put-side confirmations (relevant only if the hedge ever
  returns; it is disabled on B).
  This corrects an over-cautious call from 2026-09-05, when all three audit
  corrections were lumped together as "wait for the shadow". They are not
  equivalent: shadowing a change that is provably inert delays nothing and
  teaches nothing. The discipline that should have been applied, and is now:
  a change that MOVES BEHAVIOUR AND LACKS EVIDENCE gets shadowed; a
  CORRECTNESS FIX WITH NO BEHAVIOUR CHANGE ships. The other two corrections
  are correctly classified — `windowed` normalization genuinely moves which
  entries are vetoed and stays shadowed, and the sign flip already has a
  verdict of DO NOT FLIP from the 2026-09-06 research.
  Kept as a named module constant, not a config knob: this is a correctness
  floor ("a wall is not one point"), not a tunable — same treatment as
  `_CAL_ARB_EPS` in calendar_strategy_base. Revert = set it to 1.
  The shadow arm was INVERTED accordingly: `width_floor` became
  `legacy_no_floor` (min_cluster_strikes=1), so production keeps measuring
  whether the now-live floor ever actually bites. If that arm never disagrees
  with `live`, inertness is confirmed in production and the arm can retire.
  Tests updated from pinning the legacy default to pinning the live one, plus
  a regression pin on the exact inertness property that justified shipping
  (a 7-strike/30pt cluster — the narrowest real SKIP ever cited — must pass
  untouched). Negative-control-verified: reverting the constant to 1 fails 4
  tests. NOTE for whoever runs these next: clear __pycache__ after changing
  this constant — stale bytecode made the restore look like a failure here.
- 2026-09-06 Shutdown hang FIXED, and its cause corrected on the record.
  SYMPTOM: after a graceful shutdown completed and logged, processes sat until
  systemd's 100s TimeoutStopSec and were SIGKILLed (2026-08-31 during RTH;
  2026-09-03 all seven units in the same second; 2026-09-05 on B).
  THE CAUSE WAS MISATTRIBUTED. The 2026-09-05 "Exception in thread
  Thread-CommitBatchPublisher" traceback made Pub/Sub look responsible. It is
  not: that thread is daemon=True (verified in the DEPLOYED library at
  pubsub_v1/publisher/_batch/thread.py:239) and daemon threads cannot block
  threading._shutdown(); and on 2026-09-03 six of the seven hung units
  (A/C/D/E/F/G) never publish and had no such thread at all. Every thread in
  the SHUTDOWN-DIAG lines is a daemon. The real blocker is CPython
  interpreter finalization (Py_FinalizeEx) with grpc-core's process-global
  native threads (grpc_global_tim / event_engine / lifeguard) resident —
  which AlertService.close() has correctly documented since 2026-08-18 as
  process-wide singletons that CANNOT be torn down per-channel. That is
  precisely why every previous channel-closing mitigation failed: it was
  addressing something that was never going to be sufficient.
  FIX A (bots/hydra/main.py) — _hard_exit() calls os._exit() under the
  __main__ guard, strictly AFTER main()/run_bot()'s graceful shutdown has
  returned, so no bot logic is skipped. Preconditions VERIFIED, not assumed:
  zero atexit handlers anywhere in shared/ bots/ services/ (now pinned by an
  AST scanner test, with its own negative control); DataRecorder commits per
  write; _save_state_to_disk is tmp + os.replace; logging handlers flush per
  record and logging.shutdown() + stream flushes run before the exit.
  main()'s own sys.exit(1) paths are preserved via an explicit SystemExit
  catch — without that, every error exit would report a clean 0 to systemd.
  FIX B (shared/alert_service.py) — publisher.stop() before
  transport.close(), inside the existing bounded daemon thread. Cosmetic:
  closing the transport under an in-flight commit is what truncated that
  traceback. Not a cause.
  FIX C (bots/hydra/brandon/gex_provider.py) — pool.shutdown(wait=False)
  became (wait=False, cancel_futures=True). This is a SEPARATE latent hang
  introduced by the 2026-09-01 deadline work: concurrent.futures registers
  every executor in _threads_queues and _python_exit joins those workers with
  NO timeout, so wait=False alone does not deregister them — a hydration
  worker blocked in a Polygon call at SIGTERM would hang exit on its own.
  FIX D (shared/logger_service.py) — the unbounded self.log_queue.join() on
  the shutdown path is now a bounded poll (5s, matching the thread join
  immediately below it). If the consumer thread died or wedged, that join
  blocked shutdown forever, BEFORE _hard_exit could ever be reached.
  IMPACT: removes a ~155s window (100s TimeoutStopSec + 30s RestartSec + ~25s
  startup) with no stop monitoring on the live 7c seat. Honest scope note: the
  exposure has never actually been realized on B — the one RTH kill
  (2026-08-31 11:44 ET) did not include it. New tests:
  tests/test_shutdown_hard_exit_2026_09_06.py (10). Negative-control-verified
  against the real files (atexit scanner catches a planted handler; reverting
  the __main__ guard fails 5 tests). AFTER SEVERAL CLEAN RESTARTS, consider
  lowering TimeoutStopSec from 100s toward ~40s — but NOT below the 88s
  worst-case APPLICATION-phase math already documented in deploy/hydra.service.
- 2026-09-05 GEX gate: correctness fixes, full forensic instrumentation, and a
  SHADOW gate. Follows the 2026-09-04 audit (7 agents + 2 adversarial
  verifiers, both of which passed the conclusion at high confidence) that
  found the accel-zone gate structurally broken rather than mistuned. FIVE
  defects, all verified against live code and live data:
    BUG 1 (width)  — a run of ONE strike qualified as a "gamma wall". Its
      strike_low == strike_high == peak_strike, so the peak-locality test is
      satisfied trivially. On the live 2026-09-04 profile the only negative
      cluster clearing 0.10 was a single strike at 16.94%, and it was the
      sole source of every put-side overlay confirmation on record.
    BUG 2 (normalization) — cluster strength is scored against the |GEX| of
      the WHOLE chain, which on a 0DTE book inverts the threshold's meaning:
      the genuine 345pt call wing scored 9.25% and FAILED the 0.10 gate while
      one ATM strike scored 16.94% and PASSED. No value of accel_min_pct can
      repair that — the units are wrong, not the number.
    BUG 3 (sign convention) — gex_provider assumes dealers SHORT calls /
      LONG puts, the INVERSE of published SpotGamma (long calls / short
      puts), while the docstring called it "the standard SpotGamma
      convention". That mislabel cost real investigation time. The inversion
      puts essentially all "accel" clusters ABOVE spot (live: 76 pos / 1 neg
      below spot vs 57 neg / 7 pos above), leaving the put branch near-blind:
      0 confirmations in 843 watch ticks inside 25pt of a short, while all
      three real put-side stop-losses in the same window went undefended.
      gex_strike_adjuster's own docstring has described this hemisphere
      collapse since 2026-05-13; accel_peak_locality_pts is a MITIGATION for
      it, not an independent feature.
    BUG 4 (predicate divergence) — the adjuster asks "does a cluster CONTAIN
      the proposed short", the overlay asks "is there a cluster entirely
      BEYOND spot". `use_adjuster_gex_gate: true` shares THRESHOLDS, not the
      predicate. A spot-straddling cluster therefore aborts an entry while
      the overlay reports no accel zone on either side (seen live 2026-09-04
      10:15 and 10:46 ET). Undocumented until now, and invisible in prod.
    BUG 5 — the SHIFT branch has never fired in 17 sessions across B and C;
      the adjuster is a call-side veto only.
  LIVE IMPACT, which is the part that matters and dwarfs the hedge question:
  over 18 sessions the adjuster vetoed 43 entries while B PLACED 39. Every
  veto aborts the whole condor (require-both-sides), and all 43 had already
  cleared the MKT-011 credit gate. Two sessions were wiped out entirely
  (2026-08-25, 6 aborts; 2026-08-27, 7 aborts) with zero entries, $0.00, and
  nothing ever close to threatened. At B's ~$90/entry that is ~$3,900 of
  forgone credit — the same order as the period's entire realized P&L.
  WHAT SHIPPED HERE (deliberately NOT a behavior flip):
    1. `bots/hydra/brandon/gex_provider.py` — `_detect_clusters` gains
       `min_cluster_strikes` (width floor) and `normalization_window_pts`
       (local normalization basis, with a <3-strike fallback to whole-chain
       so a degenerate window can't become a near-zero denominator that
       passes everything). GEXCluster gains `n_strikes` / `strength_pct` /
       `width_pts` — previously NO consumer could tell a 345pt wall from a
       single-strike artifact without re-deriving clusters by hand. BOTH new
       parameters DEFAULT TO LEGACY BEHAVIOR; the live gate is byte-identical
       until someone opts in. Added `GEXProfile.with_flipped_sign_convention()`
       (a pure negation of every strike's signed GEX — the alternate
       convention needs no re-fetch). Module docstring rewritten to state the
       convention honestly and flag it as the open question it is.
    2. `bots/hydra/brandon/gex_shadow.py` (NEW) — scores 5 variants (`live`,
       `legacy_no_floor`, `windowed`, `flipped_sign`, `all_fixes`) against every
       real decision, reporting BOTH predicates so BUG 4's disagreement rate
       becomes measurable. NOTHING ACTS ON IT. Peak-persistence deliberately
       not shadowed (it needs a prior profile; folding it in would make a
       disagreement uninterpretable) — so a shadow False is conclusive and a
       shadow True is an upper bound.
    3. Schema v16 — `gex_profile_snapshots` (one row per refresh, full
       per-strike GEX + derived clusters) and `gex_decisions` (one row per
       real decision + every shadow verdict). This is the PREREQUISITE for
       calibrating anything: gex_shared_cache keeps ONE atomically-
       overwritten profile JSON, so before this every profile that drove
       every historical decision was gone, which is precisely why the
       2026-09-04 audit could not reconstruct a single past decision's
       inputs. Decisions are deliberately NOT deduplicated (repeated
       evaluation of the same side is the razor-edge signal, not noise);
       snapshots ARE deduped per (timestamp, variant) since B and C share a
       fetch and both record it.
    4. Wired into all three real decision points (adjuster call side,
       adjuster put side, overlay watch). Every path is exception-swallowed:
       telemetry must never be able to abort a trade. New
       `BRANDON-GEX-SHADOW` log line fires ONLY on disagreement.
    5. Docs — `defensive_overlay._has_accel_zone_on_side` now documents the
       predicate divergence; `accel_peak_locality_pts` made EXPLICIT at its
       existing 25.0 default in B's and C's configs (no behavior change) —
       the audit found it set in NEITHER config, so live trading ran an
       untuned default asserted on 2026-05-13 and never derived.
  EXPLICITLY DEFERRED, pending shadow data: flipping the sign convention,
  adopting the windowed normalization, adopting the width floor in the live
  gate, reviving SHIFT, and the 43-vs-39 abort-rate policy question. Each
  changes which entries B places and must be decided on recorded evidence,
  not argument. Note also that every butterfly win on record predates a
  config change (trigger 25 -> 15pt, then the 2026-09-02 arming-gate
  promotion), so the historical record describes rules that no longer exist.
  New tests: `tests/test_gex_shadow_and_cluster_fixes_2026_09_05.py` (34
  tests — legacy-behavior preservation first and hardest, the three
  corrections, shadow scoring, v16 tables incl. the upgrade path from a v15
  DB, dedup semantics, and the non-fatal property of every telemetry path).
  Both cluster fixes negative-control-verified against the real file. This
  branch is IBKR PAPER only — an earlier draft of this analysis called it
  "live money", which a verifier correctly flagged as overstated.
- 2026-09-04 Brandon AFTERNOON BUTTERFLY hedge DISABLED on B (live seat).
  `strategy.brandon.defensive_overlay.butterfly_enabled: false`. With
  `debit_spread_enabled` already false (2026-08-25), no overlay hedge can now
  fire on B at all — but `enabled` is deliberately LEFT TRUE so the
  BRANDON-OVERLAY-WATCH distance-from-short telemetry keeps logging (the whole
  `_brandon_check_overlay` call, and therefore that logging, is gated on
  `enabled` at brandon/strategy.py:1042).
  DECIDED ON: the hedge risks MORE than the loss it defends. Every butterfly
  debit actually paid — $1,925 / $1,960 / $2,065 / $2,240 (hedge_placements,
  DB-verified) — exceeds an IC side's loss, which the A2 %-of-width stop
  already bounds at 0.40 x 5pt x 100 x 7c = ~$1,400 nominal (observed live
  stops: $1,190 / $1,215 / $1,295 / $1,610 / $1,785). Adding a ~$2,000
  max-loss position to defend a ~$1,400 already-bounded loss roughly DOUBLES
  exposure on a threatened entry; the IC's left tail was already truncated by
  the stop, so the hedge's one legitimate job (converting an unbounded tail
  into a bounded one) was already done, for free. Supporting evidence: no
  price/EV veto exists anywhere in `evaluate_overlay` (2026-08-31 deployed
  $6,230 of debit in one afternoon against ICs that took $315 of actual
  damage); the structure is 3.57:1 max payoff vs the 6-8:1 a 0DTE-butterfly
  specialist source considers workable, at a ~10-15% pin rate; and the source
  strategy (Brendan Johns, via a SINGLE unaudited Theta Profits interview —
  the codebase's "Brandon" is a misnaming) specifies hedging in TWO SENTENCES
  with no trigger, sizing, strike, or exit rule, so ~80% of this overlay was
  authored locally and should be judged on its own merits, not its pedigree.
  Live-era record (30 DB-verified days, 2026-07-24 -> 09-03): the overlay
  contributed +$1,880 and B made +$4,284.80 with it vs +$2,404.80 without —
  but including 2026-09-04's -$1,960 the whole program goes NET NEGATIVE
  (~-$80 over 31 days), and it REDUCED winning days 16 -> 14 while raising
  losing days 4 -> 6. Butterfly-only: +$3,815 settled, +$1,855 incl. 09-04.
  Already-disabled morning debit spread, for the record: 0 wins / 8 losses
  (-$1,935) on B and 0/4 on C — 0-for-11 combined; that kill was correct.
  EXPLICITLY NOT THE REASON (and refuted in adversarial review, recorded here
  so it is not resurrected): the claim that the butterfly is "guaranteed worth
  zero in the tail" / positively correlated with the IC is FALSE. The IC's
  loss LOCKS at the touch (the stop fires) while the butterfly settles at 4pm,
  so in a poke-and-revert — the dominant loss mode for a stop-based 0DTE IC —
  it genuinely can pay. On 2026-09-01 E#5's put stopped at -$1,610 and SPX
  closed 7630.30; a fly pinned where it would have armed was worth ~+$1,500.
  Relatedly, 3 of the 4 "blowup days the hedge ignored" were MORNING events
  outside the butterfly window entirely (debit-spread territory), so the
  butterfly's tail record is n=1 and that one leans FOR it.
  OPEN QUESTION this deliberately does NOT foreclose: whether the ARMING GATE
  is miscalibrated. It stood down at 1.42pt from a short on 2026-09-01
  (gex_confirmed=False all the way in) and then armed on 2026-09-04 when every
  IC finished 10pt+ OTM. Keeping `enabled: true` preserves the distance-at-tick
  trail needed to answer that at zero cost and zero risk. Also note EVERY
  butterfly win predates a config change (trigger 25 -> 15pt, then the
  2026-09-02 arming-gate promotion), so the historical record describes
  decision rules that no longer exist; post-promotion real-money record is
  0 wins / 1 loss.
  Method: 7-agent workflow (B history, C history, code mechanics, web research)
  + 2 adversarial verifiers, BOTH of which refuted parts of the first-pass
  analysis — one found a missed $490 morning-hedge loss on 2026-07-24 (win-only
  detection query; corrected figures used above), the other falsified the
  structural argument as described. The recommendation was re-argued on cost
  asymmetry, which survives both. New tests:
  `TestVariantBOverlayStructuresDisabled` in
  `tests/test_brandon_strategy_integration.py` pins all three flags — important
  because config_variant_*.json carries skip-worktree on the VM, which does NOT
  prevent a `git pull` fast-forward from silently re-arming a real-money hedge
  (verified 2026-08-19). Negative-control-verified. REVERSIBLE: set
  `butterfly_enabled: true`.
- 2026-09-03 Two bugs found in a routine daily audit of 2026-09-02 (D/E, all
  variants), fixed same day:
    1. D's mark-sanity guard (`CalendarStrategyBase._dc_refresh_marks`, the
       2026-07-10 calendar-arbitrage check) applied unconditionally regardless
       of `dc_phase` — correct for the CALENDAR phase it was built for
       (different expiries per leg, so "long >= near short" genuinely holds),
       but WRONG once TRANSFORMED, when both call legs (and both put legs)
       move to the SAME expiry and become a plain debit vertical, where the
       further-OTM long strike legitimately prices BELOW the short strike
       every tick. This rejected 1,138 consecutive real, correct marks for
       D's transformed `dctm_20260901_001` across the entire 2026-09-02
       session (~1 every 20s, the whole RTH day) — not a P&L bug (the guard
       kept the position's prior stale mark rather than acting on it, so
       nothing wrong got booked), but its live unrealized P&L was frozen for
       a full session. Fixed by gating the check on
       `entry.dc_phase == DCPhase.CALENDAR`. New tests in
       `tests/test_calendar_fill_model.py::TestRefreshMarkSanityGuard`
       reproduce the exact real 2026-09-02 quote values (call long-short=
       -2.85, put=-1.40) and confirm they're now accepted once transformed,
       while an explicit regression test pins the original CALENDAR-phase
       protection is unchanged. Negative-control-verified against the real
       file (phase gate removed → both new tests fail as expected).
    2. `log_daily_summary()` (`bots/hydra/base_strategy.py`) unconditionally
       logged "Daily summary logged to Google Sheets" whenever
       `self.trade_logger` was truthy, without checking whether a write
       actually happened — since `google_sheets.enabled=false` on every
       variant (post Sheets->DB migration), this fired every day on every
       variant, always false. Traced one level deeper:
       `TradeLoggerService.log_daily_summary` (`shared/logger_service.py`)
       had no `return` in either branch (implicit `None` always), discarding
       the real success/failure signal `GoogleSheetsLogger.log_daily_summary`
       already reports. Fixed both: the service method now returns the real
       result (`False` when disabled, propagated bool when enabled); the
       caller gates its log line on that return value (INFO when it actually
       logged, DEBUG when it didn't). Purely cosmetic — no dollar or
       behavioral impact, found while auditing E's log for the calendar
       fix above. New tests: `tests/test_sheets_log_message_accuracy_2026_09_03.py`
       (5 tests, source-level wiring checks given the heavy mock surface of
       `log_daily_summary` itself). Negative-control-verified.
  Both found and fixed same-day via a 7-variant parallel daily-audit workflow
  (also used to verify the 2026-09-02 metrics-drift fix + B's 11:15 slot
  removal — see those entries below — both held up cleanly on their first
  live day, including a real self-heal correction caught in the act: A's
  total_stops 161->157, B's 19->34 with double_stops 0->8). Full suite 2577
  passed throughout (2572 prior + 5 new; the calendar-fill-model additions
  land inside the existing file's count).
- 2026-09-01 GEX hydration cap fix (Brandon B/C) — raised 80 -> 250, added
  a wall-clock deadline, made a binding cap alertable.
  Root cause: `bots/hydra/brandon/gex_provider.py`'s two-pass Polygon fetch
  (chain snapshot for OI, then individual per-contract calls to hydrate
  greeks/IV, since Polygon's Starter tier omits both from the bulk
  endpoint) capped the per-contract hydration pass at a hardcoded 80
  contracts. Found while investigating a real 2026-09-01 put-side stop on
  B: the defensive-hedge's GEX-confirmation check logged `gex_confirmed=
  False` continuously for 2+ hours while a real threat developed. Traced
  to the cap — live-checked against the real SPX chain (spot ~7630): 195
  real, liquid (OI>=50), near-the-money (±5% of spot) contracts qualified,
  but only 80 (41%) got hydrated. An un-hydrated contract contributes
  EXACTLY ZERO to the GEX picture (no partial/discounted contribution, no
  IV fallback — a stale module docstring claiming otherwise was also
  fixed) and is also ineligible for delta-target strike selection. Not new
  that day — a 2026-07-17 incident (already documented in this file, see
  the DEGRADED-DATA FLOOR entry) hit an even more extreme version of the
  same gap (80/1000 raw chain) and caused real damage: 3 phantom $0-credit
  entries on B, churn on C. That incident's fix added a floor guard, but
  only for the entry-time delta-target picker — the accel-zone strike
  adjuster and the defensive-hedge's GEX-confirmation gate, both live
  consumers of the same undersized profile, were never protected, and the
  coverage gap itself was never made visible (logged at INFO only, no
  comparison to the real candidate count, no alert).
  Fix (`bots/hydra/brandon/gex_provider.py`, `bots/hydra/brandon/strategy.py`):
    1. `max_contracts_to_hydrate` raised 80 -> 250 (~28% headroom over the
       195-candidate peak observed), now config-driven via
       `strategy.brandon.gex.max_contracts_to_hydrate` (config_variant_b/c.json)
       instead of a bare literal, matching every sibling GEX knob.
    2. `GEX_HYDRATE_WORKERS` raised 8 -> 12 and a new
       `GEX_HYDRATE_DEADLINE_S = 15.0` wall-clock deadline added on the
       hydration pass itself — this fetch runs SYNCHRONOUSLY in the
       entry-time decision path (force_refresh=True), so an unbounded
       `pool.map()` at the raised cap risked stalling an entry decision up
       to 160s on a genuinely bad Polygon day (up from today's already-
       uncapped 50s at the old cap/worker count). Whatever hasn't
       completed by the deadline is abandoned — same disposition as an
       ordinary per-call failure (un-hydrated, contributes zero GEX), not
       a crash or a raised exception. Implemented by submitting futures
       explicitly and calling `pool.shutdown(wait=False)` rather than a
       `with ThreadPoolExecutor(...) as pool:` block — the latter's
       `__exit__` blocks until EVERY submitted call finishes regardless of
       how long `concurrent.futures.wait(..., timeout=...)` was told to
       wait, silently defeating the deadline (verified via negative
       control — reverting to the `with` form makes the deadline test
       fail exactly as expected).
    3. `fetch_polygon_chain_with_greeks()` now returns
       `(contracts, candidates_found)` instead of a bare list —
       `candidates_found` is the real pre-cap count of contracts that
       passed the OI+spot-window filter. Logged alongside the existing
       chain/hydrated counts, and when it exceeds the cap, fires a
       MEDIUM-priority `DATA_QUALITY` alert via the same
       `_brandon_send_telegram` pattern already used for the 2026-07-17
       incident's guard — static/generic title (numbers only in the
       message body/details, not the title) so AlertService's dedup
       fingerprint collapses repeats instead of alerting fresh every
       3-minute refresh cycle while the condition persists.
  Explicitly out of scope (deferred, not forgotten): no degraded-data
  floor/guard added to the accel-zone adjuster or the hedge's GEX-
  confirmation gate itself (mirroring the delta-target picker's existing
  floor) — fixing the root cause plus adding real visibility should
  substantially close the gap; a decision-layer guard is better scoped to
  a follow-up if the raised cap still gets exceeded on an unusually liquid
  day (which the new alert will now actually surface). `spot_window_pct`
  (5%) and `oi_threshold` (50) also left untouched — narrowing the window
  would change `total_abs_gex` (the denominator every cluster-strength
  threshold divides by, shared by the strike adjuster, the hedge gate, AND
  the GEX breach-exit), a live decision-logic change that doesn't belong
  riding alongside a pure infrastructure fix.
  Design independently reviewed before implementation (changed the cap
  size from an initial 200 to 250, added the wall-clock deadline that
  wasn't in the original draft, caught that the fix needs a function
  signature change rather than just a log line, confirmed severity was
  worse than initially estimated — zero contribution, not discounted).
  New tests: `tests/test_gex_hydration_cap_2026_09_01.py` (11 tests: raised
  default pinned two ways — the function default AND the separate
  strategy-config-read default that actually matters in production, since
  a negative control found the function-default check alone wouldn't have
  caught a reverted config-read line; the wall-clock deadline actually
  bounds the wait and logs; the alert fires only when genuinely binding,
  not at/under the cap). Existing tests updated for the new return
  signature across `tests/test_brandon_gex_provider.py`,
  `tests/test_gex_fetch_reliability_and_guard.py`, and
  `tests/test_brandon_strategy_integration.py`. Every sub-fix
  negative-control-verified against the real production files (config
  default reverted, alert logic removed, deadline restructuring reverted
  to the old blocking `with` form) — all three failed exactly as expected.
  Full suite 2555 passed throughout.
- 2026-09-02 Fleet-wide metrics/DB drift audit — two real bugs closed, plus a
  one-time historical remediation. Found while answering a routine "has D/E
  made money" question: E's `hydra_metrics.json` showed a -$2,599.20 lifetime
  loss; the real, `dc_outcomes`-verified result was only about -$151 (~17x
  overstated). Traced to two independent bugs, one calendar-only and one
  fleet-wide:
    1. CALENDAR DOUBLE-COUNTING (D/E). A carried multi-day calendar's
       `total_pnl` re-includes the still-OPEN position's live unrealized
       mark on EVERY day it's held (`_get_total_saxo_pnl` sums
       `active_entries`, and `CalendarStrategyBase._reset_for_new_day`
       re-attaches a carried entry to `daily_state.entries` on every reset —
       intentional, for the carry mechanic itself). `_book_daily_cumulative`
       and `_record_daily_summary_to_db` both booked that inflated value as
       if it were a fresh day's result, so the SAME open trade's running
       mark got counted again for every day it stayed open. Fixed via a new
       overridable `_cumulative_tracking_pnl(summary, net_pnl)` hook on
       `MEICStrategy` (`bots/hydra/base_strategy.py`) — a no-op for
       A/B/C/F/G (same-day strategies, where `total_pnl` already IS today's
       own result) — overridden in `CalendarStrategyBase`
       (`bots/hydra/calendar_strategy_base.py`) to book $0 on a pure hold
       day and the real close P&L (net of that day's commission) only on
       the day a position actually closes. Wired into both the in-memory
       cumulative-metrics booking (`base_strategy.py:log_daily_summary`)
       and the DB write (`strategy.py:_record_daily_summary_to_db`) so
       `daily_summaries.gross_pnl`/`net_pnl` stop re-corrupting on every
       future settlement too — the existing 2026-07-20 self-heal
       (`_reconcile_cumulative_metrics_from_db`) then keeps `daily_returns`/
       `cumulative_pnl` correct automatically from here on, same as it
       already did for the non-calendar variants.
    2. total_stops NEVER COVERED BY THE 2026-07-20 SELF-HEAL (all variants).
       That fix only ever re-derived `cumulative_pnl`/`daily_returns`/
       win-loss from the DB — `total_stops`/`double_stops` kept the exact
       same "increment once, idempotent-by-date, never revisited" fragility
       that caused the original drift. Confirmed live on C: metrics file
       said 7 stops, `trade_stops` actually held 29 rows. Root cause of the
       gap's SIZE: Brandon's take-profit/GEX-breach exits and the shared
       MKT-018/047 early-close/flatten path all close a position through
       `_close_entry_early` (writes a real `trade_stops` row via
       `_record_stop_to_db`), never through `_execute_stop_loss` (the only
       place that increments the in-memory counters). Fixed by extending
       `_reconcile_cumulative_metrics_from_db` (`strategy.py`) to also
       re-derive `total_stops`/`double_stops` from `trade_stops`, using the
       "genuine stop" definition `shared/sheets_db_shim.py` already
       established (`exit_reason IN ('stop_loss','gex_breach')` — excludes
       take-profit wins and early-close/EOD flattens; a legacy NULL
       `exit_reason` — pre-v11 rows, written before Brandon's TP/breach
       paths existed — falls back to `net_pnl < 0`). Self-corrects on the
       next real settlement for every variant; no manual remediation
       needed (unlike bug 1, there was no already-reported-to-the-user
       wrong number riding on it).
    Also aligned `dashboard/backend/services/db_reader.py`'s
    `get_cumulative_overrides` total_stops query to the same canonical
    definition (was a raw unfiltered `COUNT(*)`, overcounting in the
    opposite direction from the bot's undercount) — guarded behind a
    `PRAGMA table_info` check so a DB predating the v11 `exit_reason`
    column (or a bare test schema) degrades to the `net_pnl < 0` fallback
    instead of raising `sqlite3.Error` on the missing column and silently
    blanking every OTHER field in the same combined query too (`_query`'s
    broad except swallows any SQL error into an empty result) — a real
    regression this rewrite would otherwise have introduced, caught by its
    own test suite before deploy.
    One-time historical remediation (D/E only — bug 2 needed none): with
    both services stopped, `daily_summaries.gross_pnl`/`net_pnl` rewritten
    from `dc_outcomes` (authoritative per-trade ledger) — a close date gets
    `dc_outcomes.realized_pnl` minus that day's already-recorded commission
    delta, every other date zeroed — then `hydra_metrics.json`'s
    `daily_returns`/`cumulative_pnl` re-derived by hand using the identical
    algorithm `_reconcile_cumulative_metrics_from_db` runs on every
    settlement (done manually once so the correction was visible
    immediately rather than waiting for that night's close). This also
    fixed a separate, pre-existing, already-partially-fixed issue found
    along the way: D's 2026-07-10 `daily_summaries` row still held the
    stale pre-mark-sanity-guard phantom stop (-$797.40), never corrected
    after `dc_outcomes` itself was fixed to the real -$117.40 (see the
    2026-07-10 entry below); the uniform "trust dc_outcomes" remediation
    rule fixed this for free. D: cumulative_pnl
    -$8,899.85 -> -$6,129.05 (34 of 55 daily_summaries rows corrected). E:
    -$2,599.20 -> -$109.00 (50 of 56 rows corrected) — E's real lifetime
    result was near-flat, not a meaningful loss.
    New tests: `tests/test_metrics_drift_fix_2026_09_02.py` (16 tests
    covering the hook's default/override behavior, the two wiring call
    sites, and the extended self-heal's stop-definition filtering —
    including a legacy-NULL-exit_reason fallback case and a case proving a
    total_stops-only mismatch alone still triggers a save even when
    cumulative_pnl is already correct, which the pre-fix self-heal would
    have missed entirely). `tests/test_dashboard_cumulative_baseline.py`
    gained a canonical-filter regression test plus two existing fixtures'
    bare-bones `trade_stops` schemas widened to match what a real table has
    always had (`net_pnl`), exposing the missing-column regression above.
    Every sub-fix negative-control-verified against the real production
    files (the calendar hook override removed, the total_stops self-heal
    extension neutered) — both failed exactly as expected. Full suite 2572
    passed, 15 skipped, throughout.
- 2026-08-31 STATE-004 permanent-halt fix + fleet-wide halt detection.
  Root cause: at 09:30:29 ET a ~20-27s calypso-broker reconnect blip (the
  broker's own session-auth recovered normally within seconds — this was
  purely a strategy-layer overreaction) caused `_reset_for_new_day()`'s
  overnight-position check to catch one failed `_read_open_positions`
  call and latch `_critical_intervention_required=True` PERMANENTLY, no
  retry. That flag is checked FIRST in `_run_strategy_check_internal`, so
  it froze market-data updates, entry logic, and everything else for A,
  C, D, E, F (5 of 7 live variants) for ~6 hours until a manual restart.
  A and C silently sat out their entire trading day (zero entries). The
  dashboard's SPX chart also rendered as a flat blue line instead of
  candlesticks for the affected variants — not a separate bug, a correct,
  honest downstream consequence: the chart's `chooseSeriesType()` (see
  dashboard/frontend/src/components/market/SPXChart.tsx) draws a plain
  line when >50% of visible 1-min bars are "dojis" (open=high=low=close),
  which every bar was during the ~2h16m freeze.
  Fix (bots/hydra/strategy.py):
    1. New `_read_open_positions_for_new_day_reset()` — bounded retry
       (STATE004_MAX_ATTEMPTS=4, STATE004_RETRY_DELAY_S=20s between
       attempts, matching main.py's own BROKER_OUTAGE_RECHECK_S
       precedent) before the except block's existing (unchanged)
       CRITICAL-log + alert + permanent-latch on final exhaustion — that
       terminal behavior is CORRECT and stays; only the missing retry
       budget was the bug. A bare "stop halting on first failure" fix
       without this would have been WORSE than today: main.py's call
       site sets `last_day = today` unconditionally regardless of
       success, so a bare failure would leave the bot silently stuck in
       DAILY_COMPLETE forever with zero retry and zero alert.
    2. Confirm-before-alarm on the adjacent "genuine overnight positions
       found" branch: a single re-check (not a loop) before latching, so
       a transitional/misleading non-empty read during a reconnect blip
       doesn't false-alarm. On a re-check failure, falls through treating
       the original read as confirmed (fail closed, matches strict=True's
       existing house philosophy) — and now logs a WARNING naming that
       ambiguity explicitly (an adversarial post-implementation audit
       caught this as a silent `except: pass` with zero log trace in the
       first draft; fixed, test now asserts the log line fires).
    3. The halt flag is now persisted to the state file
       (`critical_intervention` / `critical_intervention_reason` in
       `_save_state_to_disk`'s `state_data`, key name matching
       `get_dashboard_metrics()`'s existing key; read via `getattr` with
       safe defaults since not every partial-construction/test path has
       these attributes set) — previously invisible outside the
       in-process flag, which is why ARGUS (running every 15 min the
       whole time) never caught it. Explicitly NOT wired into the
       restore-on-restart path — "restart clears the halt" stays the
       unchanged operational convention; this is persist-for-visibility
       only. `_save_state_to_disk()` is also now called explicitly at
       both latch points, closing the ~10s window before main.py's
       periodic save would otherwise catch it.
  Covers ALL 7 variants with this ONE base-class fix — confirmed every
  variant override (`calendar_strategy_base.py` D/E, `ghauri_strategy.py`
  F, `brandon/strategy.py` B/C) calls `super()._reset_for_new_day()` as
  its first line with no wrapping try/except; G doesn't override the
  method at all.
  ARGUS (`services/argus/health_check.sh`), separately:
    - Fixed a real bash bug in `is_market_hours()` — `date +"%H"` is
      zero-padded, and `[[ ]]` arithmetic parses a leading-zero operand
      as octal, so "08"/"09" threw `value too great for base` every
      8:00-8:59 and 9:00-9:59 ET hour (no `set -e`, so it silently
      misbehaved rather than crashing) — exactly the hour of this
      incident. `is_trading_session()` already had the correct `10#`
      fix; ported it over.
    - Added a per-variant `critical_intervention` check reading the new
      state-file field — unconditional, not gated on trading-session
      hours, since a halt matters at any hour. Failure text is
      unambiguously prefixed `CRITICAL_INTERVENTION: <unit> HALTED —
      <reason>` so it can't be mistaken for routine noise (disk space,
      stale log) when skimming the alert inbox.
    - Extended variant coverage from {A, B, C} to all 7 (A-G) — D, E, F,
      G previously had ZERO ARGUS coverage of any kind. D and G are
      dry-run-locked (no real orders) but still make the real broker
      overnight-position call, so they were just as exposed to this bug.
      Refactored the duplicated B/C-only block into a loop.
  A one-time, non-blocking staged fire drill (deliberately trip STATE-004
  on a dry-run-locked variant post-deploy, confirm the real alert/log
  pipeline on the live VM) is still open — see the plan file for context;
  not required before this fix ships.
  Also investigated but NOT part of this fix: today's original incident's
  own CRITICAL alert produced zero trace anywhere in the journal despite
  the code provably executing all the way through — exhaustively ruled
  out log-level filtering, logger shadowing, custom filters, anti-spam
  gate suppression, Pub/Sub-availability short-circuiting, and journald
  rate-limiting via code reading. A two-layer reproduction test
  (tests/test_state004_overnight_check_2026_08_31.py, mirroring
  tests/test_alert_send_failure_logging_2026_08_04.py +
  tests/test_alert_publish_reliability.py's patterns) drove the REAL
  AlertService code and the CRITICAL alert line fired cleanly — proving
  the Python code is correct in isolation, so the incident's silence was
  environment/infra-specific to that host that morning, not an
  application bug. ARGUS's new fleet-wide check means the fleet no longer
  depends solely on that one alert-delivery path succeeding regardless.
  Plan + 2 Explore agents + 1 independent design-review agent + 1
  independent adversarial post-implementation audit (found 2 real gaps,
  both fixed: the missing version-history entry you're reading now, and
  the silent except-swallow in item 2 above). Full suite 2545+ passed
  throughout; negative-control-verified for every sub-fix.
- 2026-08-29 Two minor cosmetic/doc gaps found by the 2026-08-28 fleet audit,
  fixed on operator approval:
  1. G (bots/hydra/strangle_strategy.py) now overrides
     `_show_ic_schedule_in_heartbeat = False`, mirroring F/Ghauri's identical
     fix from the day before. Without it, G's heartbeat inherited HYDRA's
     "E1-EN: full IC" schedule line, which reads `self._base_entry_count` —
     an attribute G's `__init__` never sets (G reuses HYDRA's scheduled-entry
     gating but is a 2-leg naked strangle, not a scheduled 4-leg IC), so the
     line would have raised AttributeError the first time it executed live.
     Log/cosmetic only, caught before it ever fired in production. 2 new
     tests (tests/test_strangle_strategy.py::TestHeartbeatDoesNotClaimFullIC),
     negative-control confirmed both fail with the exact AttributeError
     without the fix.
  2. shared/alert_service.py: 13 stale "Telegram + Email" references (module
     docstring's Alert Priorities block, the AlertPriority enum comments, 2
     section-header comments, 6 convenience-method docstrings) left over from
     before the 2026-08-28 CRITICAL-only email change — corrected to
     "Telegram only" (or removed where no longer accurate). Comments/
     docstrings only, no behavior change; the 3 remaining "Telegram + Email"
     mentions (CRITICAL cases) are still accurate and left as-is.
  Full suite re-run clean after both fixes.
- 2026-08-28 (fourth same-day change) Alert email narrowed to CRITICAL-only
  (shared/alert_service.py) — operator request after B alone (the only
  variant with alerts.enabled=true) was generating 4-8+ emails/day into a
  personal inbox: every stop loss, every position close, every profit-
  target close, the daily summary. Replaced the old per-type
  _EMAIL_ALWAYS/_TELEGRAM_ONLY override lists (in place since 2026-06-11)
  with a pure priority check — email now fires only for CRITICAL (circuit
  breaker, critical intervention, daily halt, naked position, emergency
  exit, ITM risk close), everything else stays Telegram-only. Telegram
  itself is completely unaffected — every alert still reaches it at its
  normal priority; only the second, noisier channel was narrowed. 5 tests
  rewritten to pin the new behavior (3 of the 4 old ones asserted the now-
  removed exceptions and would have been actively wrong to keep); negative-
  control run confirmed 4 of the 5 fail without the fix. Also updated
  CLAUDE.md's Alert System table, which was already stale (never reflected
  the 2026-06-11 override lists in the first place). Full suite 2530
  passed.
- 2026-08-28 (third same-day change) MKT-046 disable extended from B to C,
  F, and G. Rationale: MKT-046's 10s confirmation wait is confirmed NOT
  part of Tammy Chambless's or Sandvand's original MEIC research anywhere
  in this codebase — it's a CALYPSO-only addition (v1.23.0) applied
  uniformly across every HYDRA-family variant, not something tied to any
  one variant's specific design. Given that, and given C's own history
  (queried the same day) independently confirmed the identical result to
  B's (6/6 delayed stops closed worse, 0 better, $718.55 additional cost),
  disabling it was extended to every variant sharing the actual MKT-046
  mechanism (A, C, F, G) rather than requiring each one's own multi-month
  stop history first — reasonable since A/C/F/G carry zero real-money risk
  either way (only B is live). Checked F (Ghauri) and G (Strangle) first
  for any dependency on the confirmation window specifically: Ghauri's
  trail-to-breakeven adjusts the STOP LEVEL over time, a separate
  mechanism from the confirmation TIMING, no conflict; Strangle has no
  MKT-046-specific code at all, pure inherited default. D and E
  deliberately NOT touched — they have their own separate, entirely
  different "MKT-046 analogue" in calendar_strategy_base.py /
  double_calendar_strategy.py that has not been investigated and
  shouldn't be assumed to behave the same way. No new code — this reuses
  the exact mkt046_confirm_seconds config key + _check_stop_with_
  confirmation logic already implemented and tested for B; only the 3
  variant config samples changed, plus the code comment describing the
  rollout scope. Full suite reconfirmed green (config-only change, no new
  behavior to test beyond what the original 6 tests already cover).
- 2026-08-28 (second same-day change) MKT-046 anti-spike confirmation
  disabled on B, following the same investigate-then-act pattern as the
  2026-08-27 morning-hedge disable. Prompted by a real live loss that day
  (Entry #4 put, -$1,785) prompting a "did the confirmation delay help or
  hurt, historically" study, mirroring the earlier hedge study's rigor.
  Pulled B's FULL trade_stops history (104 stops, 2026-06-03 to today) +
  tick-level spread_snapshots (back to 2026-05-07) directly from the DB —
  not log-scraping, which only goes back 8 days. Found: of 16 stops where
  the 10s confirmation delay was actually exercised, 13 closed at a WORSE
  price for having waited, 0 closed better, 3 were flat — $3,075 total
  price drift specifically attributable to the wait (separate from $4,165
  of ordinary execution slippage that would exist regardless). Zero cases,
  across the entire post-A2 period (2026-07-24 onward, 40 entries), where
  a breach reached the stop trigger and the position was never actually
  stopped that day. Cross-checked C (same MKT-046 mechanism): 6/6 delayed
  stops also closed worse, $718.55 additional cost, 0 better — same result,
  independent sample. Findings independently re-derived via a second, raw
  SQL query (exact match) and stress-tested for confounders before acting:
  confirmed the 2 blank-exit_reason 2026-06-11 rows are a genuine early-
  period column-population gap (exit_reason wasn't recorded before
  2026-06-24), not a different stop type contaminating the sample; checked
  the settlement_hold (0.7x-width, last-20min) override couldn't have
  masked any "avoided" cases (moot — zero were found either way); confirmed
  MKT-046 already has an unrelated >=2x severity bypass (fires instantly,
  no wait) that scopes this whole analysis to the 1-2x marginal-breach band
  specifically, not all breaches. Real complication surfaced and disclosed
  before acting: MKT-046's own documented origin (docs/HYDRA_STRATEGY_
  SPECIFICATION.md) cites it as fixing a historical "80% of false call
  stops" problem — the most likely reconciliation is that the separate
  2026-06-10 L-C2b wide-quote clamp fix (base_strategy.py's
  call_spread_value/put_spread_value) already fixed the underlying phantom-
  value problem independently, making MKT-046's own 10s wait now largely
  redundant on top of it — consistent with 100% of the post-clamp-era
  sample showing no benefit. Implemented as a new per-variant config key
  (strategy.mkt046_confirm_seconds, default 10.0 preserving every other
  variant's exact current behavior unchanged) replacing a hardcoded
  MKT046_MIN_CONFIRM_SECONDS=10 constant in
  HydraStrategy._check_stop_with_confirmation; B's config sets it to 0
  (still requires the breach on 2 consecutive ticks, not a same-tick
  instant stop — matches the method's own docstring-described original
  intent of "two consecutive heartbeat cycles"). 6 new tests (config-read
  defaults/override, real 0s-vs-10s timing behavior through the actual
  unmocked method, negative control confirming the severity-bypass and
  breach-recovery paths are untouched) + negative-control run (reverted,
  confirmed the timing test fails without the fix). Full suite 2529 passed.
- 2026-08-28 First-live-day fleet audit (7-agent workflow covering A-G +
  fleet infra, deep dive on B/F/G, adversarial verification on the two most
  consequential findings) turned up 2 real bugs + 2 cosmetic issues, all
  fixed same-day, THE GOLDEN LOOP (audit, implement, negative-control test
  per fix, full-suite verify):
  (1) [medium] calendar_strategy_base.py check_after_hours_settlement()
  crashed 43x overnight (00:00-09:29 ET) on D with "CalendarEntry object has
  no attribute call_only" — it fell through to HydraStrategy's 0DTE-shaped
  settlement path (_process_expired_credits, which assumes
  HydraIronCondorEntry) whenever a calendar variant had zero open positions,
  new as of D's Aug-18 position settling overnight. Caught by main.py's
  broad except (never crashed the bot) but polluted the log with a
  misleading "positions still open" line. Fixed: never delegate to super()
  here — _dc_settle_due (called just above) is already this class's own
  complete settlement mechanism; there was nothing for the base path to
  legitimately do.
  (2) [high] base_strategy.py _execute_stop_loss's dry-run real-bid/ask
  close-cost branch required `long_bid is not None` — a condition written
  for the iron-condor family that a naked strangle (G, no long legs, ever)
  can never satisfy, so every G stop silently fell to the pessimistic
  spread-mid×1.10 fallback even with a live fresh ask sitting right there
  the same tick. Overstated G's real 2026-08-28 stop loss by ~14% ($88.25
  booked vs. ~$77.50 real-ask-based). The stop DECISION itself was verified
  independently twice as genuinely correct (real SPX move, correct trigger
  formula, correct MKT-046 confirmation) — only the booked dollar amount was
  wrong. Fixed by recognizing long_{side}_strike == 0 as "structurally no
  wing" (correctly zero, not a data gap) rather than requiring a long_bid
  that can never exist; IC-family behavior (a real wing, missing bid this
  tick) is unchanged — pinned by a negative-control test.
  (3) [cosmetic] strategy.py's "logged to Sheets" entry log line was stale
  (Sheets writes are disabled repo-wide) — reworded to not claim a specific
  destination.
  (4) [cosmetic] HydraStrategy's shared heartbeat printed "E1-EN: full IC"
  for Ghauri (F), whose entries are EM-boundary-touch triggered, never
  clock-scheduled — misleading, not a trading-logic issue. Added
  _show_ic_schedule_in_heartbeat (default True, unchanged for every other
  variant), overridden False on Ghauri to omit the line entirely.
  Also fixed on the VM (not a code change): hydra_variant_e had
  UnitFileState=disabled (wouldn't survive a reboot, inconsistent with every
  other unit) — re-enabled without restarting the running process. And
  corrected CLAUDE.md's stale "cap 110pt" MKT-027 doc line to the live VM's
  actual 75pt (verified against a real 2026-08-28 A entry).
  Full suite 2523 passed. D/E/F/G/A/C restarted same-day; B (live, open
  positions + more scheduled entries) deferred to its own after-hours
  window per the established restart-only-when-flat discipline.
- 2026-08-27 (second same-day change) Variant G — wired StrangleStrategy
  (already-built, already-tested code from earlier this week; was registered
  in bots/hydra/registry.py but had no taxonomy entry, config, or systemd
  unit, so it had never actually run) as a new dry-run-locked variant: added
  a new solo, non-comparable GroupMeta ("undefined_risk_0dte" — a naked
  strangle's undefined risk makes it structurally incomparable to ic_0dte's
  defined-risk ICs, even though both are premium-selling/credit strategies;
  deliberately NOT comparable=True and NO group-comparison renderer built,
  since there's nothing to compare against with one member — flip both
  together if/when a second undefined-risk strategy is added) + StrategyMeta
  ("g", structure_family="strangle" — a genuinely NEW value, not a reuse of
  "iron_condor" like F, since a strangle's legs are ALWAYS naked with no long
  wing at all, unlike F's true one-sided IC subset; still routes through the
  existing ic_state dashboard reader since entries use the same
  HydraIronCondorEntry shape, just without History/Analytics capabilities
  that assume real IC wings). Added config_variant_g.json + hydra_variant_g.service
  (modeled on F's), a dashboard/backend/config.py settings block, and a small
  EntryCard.tsx fix (a strangle's "short/0" strike display read as a broken
  spread — now shows "short (naked)"). Applied the lesson from the SAME-DAY
  Ghauri construction bug directly: ran a real-construction smoke test
  (real config, mocked broker, no __init__ bypass) locally before touching
  the VM — construction was clean on the first attempt (Strangle, unlike
  Ghauri, reuses HydraStrategy's _parse_entry_times/_should_attempt_entry
  unchanged, so it never had that category of gap) — and added the same
  real-construction regression test class to test_strangle_strategy.py,
  which had the identical monkeypatch/__new__-only test coverage gap Ghauri's
  test file had, just never triggered. Full suite 2516 passed, frontend
  typecheck clean. Deployed to the VM, verified running with zero errors.
- 2026-08-27 Variant F (Ghauri) real-construction crash fix, found during
  first VM deploy attempt: GhauriMeanReversionStrategy's _parse_entry_times
  override never set self.vix_gate_enabled/_vix_gate_resolved/_vix_gate_start_slot/
  vix_medium_threshold/vix_high_threshold — attributes HydraStrategy.__init__
  itself (not just the 7 methods this class overrides) reads unconditionally
  right after calling _parse_entry_times(). 100% reproducible crash on every
  real construction; every one of the 26 pre-existing Ghauri tests either
  monkeypatched HydraStrategy.__init__ into a no-op or bypassed __init__
  entirely via __new__, so the gap was invisible to the test suite and only
  surfaced when hydra_variant_f.service was actually started on the VM
  (crash-looped via Restart=always before being caught and stopped). Fixed
  by having _parse_entry_times replicate the base's vix-gate attribute
  initialization (config-driven, always False for this variant). Added 2
  real-construction regression tests (empty-minimal config + the actual
  shipped config_variant_f.json) that never bypass __init__ — the
  category of test coverage that was missing, not just the one attribute.
  Full suite 2514 passed. Service then verified starting cleanly on the VM.
- 2026-08-25 (second same-day change) Brandon defensive-overlay: disable
  the morning debit-spread hedge on B and C, keep the afternoon butterfly
  (THE GOLDEN LOOP: plan, 2-agent adversarial audit-before via the earlier
  same-day design discussion, implementation, tests-with-code incl. a
  verified negative-control run, 2-agent adversarial audit-after). Follows
  directly from a P&L reconstruction done after the hedge fixes above
  landed: querying every B entry where realized_pnl > total_credit
  (mathematically only possible with an external/hedge contribution, since
  a plain IC can never earn more than 100% of its own credit) found the
  morning debit spread has a clean, consistently-losing real-dollar record
  with zero offsetting wins anywhere in the data — Aug 19 (-$765 combined,
  flipping a would-be +$154 IC-only day into -$611) and Aug 24 (-$525,
  reconciling exactly to the number an earlier same-day chat-only
  investigation found). The afternoon butterfly's one clearly-attributable
  large outcome (Jul 21, dry-run — B wasn't live yet) was a genuine win:
  SPX closed within ~2.6pts of the butterfly's pin strike, the exact
  scenario the structure exists to exploit, not a pricing artifact. A
  second, smaller butterfly-or-debit-spread win was also found (Aug 14,
  ~$2,296) but its structure type couldn't be confirmed from available
  data. The one butterfly event independently confirmed since (Aug 19,
  previously an unresolved loose thread — see below) settled for a trivial
  -$28. Full sourcing for every number above (log lines, SQL queries, exact
  methodology) — not just an unlocatable "audit" reference — is written up
  in docs/postmortems/2026-08-25_brandon_hedge_pnl_reconstruction.md, added
  specifically because a convergence audit (see below) correctly flagged
  that these figures had no durable, checkable source.
  Fix: `bots/hydra/brandon/defensive_overlay.py`'s `OverlayConfig` gained
  independent `debit_spread_enabled`/`butterfly_enabled` switches (both
  default True — unchanged legacy behavior for any config that doesn't set
  them), threaded through `evaluate_overlay`: when the applicable window's
  structure is disabled, it returns None rather than falling back to
  propose the OTHER structure at the wrong time of day — the two are not
  interchangeable (the source interview ties debit spreads to "earlier in
  the session" and butterflies to "later in the day"). `strategy.py` reads
  the two new config keys and threads them into the sole `OverlayConfig(...)`
  construction site in `_brandon_check_overlay`. Both config_variant_b.json
  and config_variant_c.json set `debit_spread_enabled: false`,
  `butterfly_enabled` left at its default (unchanged) — this is a REAL,
  intentional live-behavior change on B, not gated/staged like the
  confirmation-delay/GEX-gate work above, since it's a straightforward
  disable of a mechanism with a fully evidenced losing record, not new,
  unproven logic.
  KNOWN TRADE-OFF (surfaced by audit-after, not a bug): from an entry's
  open until butterfly_cutoff (12:30 ET default), a threatened position now
  has NO overlay hedge of either kind — previously the debit spread was
  always live in that window. The credit+buffer stop remains the backstop
  throughout regardless; this trade-off follows directly from the decision
  to cut the morning structure, not from an implementation gap.
  Also fixed (same audit-after pass): the BRANDON-OVERLAY-WATCH log
  computed and logged `gex_confirmed=True/False` even on a window whose
  structure is disabled — misleading, since the hedge can never fire there
  regardless of GEX. Now logs "<structure> DISABLED for this window" instead
  when applicable, skipping the (now-pointless) GEX-confirmation computation.
  RESOLVED LOOSE THREAD: while investigating the butterflies' historical
  record, tracked down a previously-unexplained gap — B's 2026-08-19 E#5 put
  butterfly (fully filled, 3 legs, no partial/unwind) never produced a
  BRANDON-OVERLAY-SETTLED log line, and its cost never reached B's official
  P&L. Root cause: the exact bug already described in this file's
  2026-08-20 entry (multiple same-entry hedges collapsing into one
  settlement, with one hedge's separate identity silently vanishing from
  the log) — already fixed the next day, not a live issue. Real financial
  size was trivial regardless: SPX closed 157pts from the butterfly's pin,
  so the ~$28 entire structure cost simply expired worthless and was never
  captured in that day's total.
  CONVERGENCE-AUDIT PASS (same day, after deploy — a fresh, 3-agent
  re-review of BOTH of today's Brandon changes combined, explicitly told
  not to trust either change's own earlier audit verdicts, run specifically
  because "audit once, fix once" is not the same as "converged"). Found and
  fixed two real, pre-existing bugs plus the documentation gap addressed
  above:
  (1) `_brandon_open_hedge_recorder` never created `DATA_DIR` before
  opening the SQLite file, unlike every other per-variant DB opener in this
  codebase (`HydraStrategy.__init__`'s `DataRecorder` setup,
  `_brandon_save_hedge_state`). On a genuinely fresh variant install,
  `sqlite3.connect()` would raise, `BrandonHedgeRecorder.__init__` would
  catch it and permanently set `self._conn = None` for the process
  lifetime — hedge recording silently and permanently disabled until the
  next restart. Low practical risk today (B/C's `data/variant_{b,c}/` dirs
  have existed since February) but a real, demonstrable inconsistency.
  Fixed with the identical `os.makedirs(DATA_DIR, exist_ok=True)` call the
  other openers already use.
  (2) MORE SERIOUS, PRE-EXISTING (not introduced by either of today's
  changes, but found while auditing them): `_brandon_load_hedge_state`
  restored `self._brandon_hedge_legs` from the sidecar JSON on a same-day
  restart, but never reconstructed `self._brandon_overlay_placed` — the
  anti-double-fire guard `_brandon_check_overlay` checks before considering
  a new hedge. So after ANY same-day restart (including the ones used to
  deploy today's own changes), a side that already had a real, live,
  already-placed hedge would look "never placed" — if that side was still
  within `trigger_distance_pts` and GEX still confirmed, the bot could have
  placed a SECOND, duplicate hedge on top of a real, already-open position.
  Today's own restarts were safe only because B/C were confirmed flat (0
  active entries) at restart time — the gap itself was live and unrelated
  to that luck. Fixed: `_brandon_load_hedge_state` now also adds
  `(leg.entry_number, leg.threatened_side)` to `_brandon_overlay_placed`
  for every restored leg. Provably one-directional-safe: a restored key can
  only ever suppress a redundant placement, never suppress one that should
  legitimately fire.
  Both fixes verified with real negative-control test runs (reverted each
  fix, confirmed the new tests fail; restored, confirmed they pass) —
  tests/test_brandon_hedge_recorder_2026_08_25.py::TestOpenHedgeRecorderCreatesDataDir,
  tests/test_brandon_hedge_state_restart_dedup_2026_08_25.py. Full suite
  green after both fixes. The interaction-sweep and live-safety re-audit
  legs of this same convergence pass found no further issues in the
  already-deployed confirm_seconds/use_adjuster_gex_gate/debit_spread_enabled
  logic itself — B's live decision path was independently re-traced end to
  end and confirmed byte-identical to pre-8/25 behavior except for the one
  intended change (debit spread never proposed).
- 2026-08-25 Brandon defensive-overlay hedge fixes (THE GOLDEN LOOP: plan,
  adversarial audit-before with 3 independent reviewers, implementation,
  tests-with-code, adversarial audit-after). Prompted by the 2026-08-24
  full-strategy audit (hedge cost real money on both B and C defending a
  threat that evaporated) plus a 2026-08-19 9-event historical replay
  (0-of-9 hedge firings ever defended a side that was actually breached).
  Four changes, all in bots/hydra/brandon/{strategy.py,defensive_overlay.py}
  + a new bots/hydra/brandon/hedge_recorder.py — B and C run the identical
  file, so items 2-3 below are config-gated (see the staging note) rather
  than code-gated:
  (1) C's dry-run hedge-leg pricing switched from a flat-18%-IV
  Black-Scholes model (+ a compensating flat ±$0.25/leg spread-crossing
  hack, itself now removed) to REAL broker quotes at the mid — the same
  convention every other simulated leg in this codebase already uses
  (base_strategy._estimate_entry_credit_ib's `_mid(conid)` pattern). The
  audit found the old model diverged from B's real fill by 4.4x on an
  identical structure. hedge_position.estimate_fill_price is now a
  fallback ONLY for a leg whose live quote is genuinely unavailable
  (logged, so the rare fallback path is visible). Ships active on both B
  and C immediately — naturally isolated to the dry-run branch, zero
  effect on B's live orders.
  (2) A confirmation delay before the hedge actually places
  (defensive_overlay.confirm_seconds, new self._brandon_overlay_trigger_
  first_seen_at pending-timer dict) — the hedge previously fired on the
  very first qualifying monitoring tick with no persistence check, unlike
  every other trigger-sensitive path in this codebase. Mirrors
  _brandon_check_pctwidth_shadow_stop's confirm-then-fire pattern
  (strategy.py ~line 1560) — NOT MKT-046, which an earlier design draft
  reached for and adversarial review caught as the wrong precedent: the
  critical detail is that self._brandon_overlay_placed is added to ONLY
  inside the elapsed>=confirm_seconds branch, never before — adding it
  on the first qualifying tick (as the original draft would have done)
  would let the existing dedup check permanently block re-evaluation of
  that (entry, side), so the pending timer could never reach its
  threshold and the hedge would silently never fire again. A severity
  bypass (defensive_overlay.severity_bypass_distance_pts, new logic, no
  in-file precedent — mirrors the INTENT of MKT-046's L-M6 "≥2x stop
  fires immediately" rule) skips the delay entirely when the threat is
  already inside a tighter distance band, so a genuinely fast real
  breach doesn't wait it out.
  (3) The hedge's own GEX-confirmation gate (defensive_overlay._has_
  accel_zone_on_side) gained the SAME peak-locality gate
  (accel_peak_locality_pts) and 2-independent-reads persistence gate
  (accel_peak_persistence_enabled/_tolerance_pts) the strike adjuster
  already has (gex_strike_adjuster.AdjusterConfig) — reusing that
  already-tested logic, not reimplementing it. The adversarial audit
  found the hedge's original check had NO locality gate at all (just a
  flat 0.05 min-strength threshold, vs. the adjuster's 0.10 for the
  identical concept) — meaning a single wide same-sign GEX cluster could
  rubber-stamp confirmation for any threatened short on that side
  regardless of how far the actual peak sat, plausibly the real reason
  behind the 0-of-9 replay result (bumping the threshold alone would
  have treated a symptom, not the cause). The overlay's OWN persistence-
  gate rotation (_brandon_overlay_rotate_prior_gex_profile, a NEW
  dedicated `_brandon_overlay_prior_gex_profile` pointer) is deliberately
  separate from the strike adjuster's `_brandon_prior_gex_profile`: that
  pointer only rotates once per entry decision, so reusing it for the
  hedge (which checks on every monitoring tick, all day) would compare a
  live threat against a potentially hours-stale entry-time read and fail
  persistence confirmation almost always between entries — a correctness
  bug caught during implementation, not a shared-state optimization.
  Also fixed a second, unrelated hardcoded 0.05 (defensive_overlay.
  _choose_butterfly_pin's decel-wall pin selection) to read
  self.brandon_decel_min_pct instead of a bare literal — ships on both
  immediately (values coincide today; this only removes a future silent-
  drift risk).
  STAGING (2 and 3): both change the SAME shared pre-fork code path
  (evaluate_overlay / _brandon_check_overlay's OverlayConfig
  construction) that B and C call identically before any dry-run/live
  split — B's config keeps confirm_seconds=0 / use_adjuster_gex_gate=
  false (the exact behavior-preserving defaults), C's config turns both
  on for a dry-run trial. This distinction matters because brandon_
  accel_min_pct / accel_peak_locality_pts / accel_peak_persistence_
  enabled are ALREADY live-tuned, non-default values on both B and C (0.1
  / persistence ON) for the strike adjuster — simply reusing them for the
  hedge unconditionally, as an earlier design draft assumed was a
  "no-op" (same reasoning error the original plan made before audit),
  would actually have been an immediate live behavior change on B, not
  inert. Mirrors the project's own established pattern of proving a new
  mechanism on C before ever touching B's live decisions (the narrow-
  spread %-of-width stop's ~2-week A2-SHADOW trial).
  (4) Durable hedge-history tracking — bots/hydra/brandon/hedge_
  recorder.py (BrandonHedgeRecorder), a new isolated per-variant DB
  (data/variant_<id>/brandon_hedges.db) modeled directly on dc_
  recorder.py's pattern for Strategy D/E, NOT an extension of the shared
  backtesting.db (which would add two Brandon-only tables to A/D/E's
  databases too, for no benefit, and cuts against the documented
  "Brandon-hedge precedent" for per-variant isolation this file's own
  history already established for D). Two tables (hedge_placements — one
  row per leg, hedge_settlements — one row per settled hedge), written
  fire-and-forget from _brandon_place_overlay (both dry-run and live
  branches) and the BRANDON-OVERLAY-SETTLED site — a recording failure
  never affects trading logic, same convention as every other recorder
  in this codebase. Before this, hedge history lived only in the daily-
  wiped brandon_hedge_legs.json sidecar and the log file.
  AUDIT-AFTER FINDING (same day, caught by adversarial review of the
  implemented diff, before any deploy): item 3's persistence-gate
  rotation (_brandon_overlay_rotate_prior_gex_profile) originally
  advanced a SINGLE pointer on first touch of a new fetched_at — but
  _brandon_check_overlay runs every ~2-5s monitoring tick, for every
  active entry (up to 7 concurrent slots on B), while a GEX profile only
  refetches every ~180s. Only the very first call after a fresh fetch
  got a real "prior != current" comparison; every later call that tick
  and every tick until the NEXT refresh saw prior==current and got
  force_unconfirmed=True — starving persistence confirmation almost
  permanently once enabled, which would have defeated the entire point
  of C's staged trial (use_adjuster_gex_gate=True +
  accel_peak_persistence_enabled=True) had it shipped. Fixed to a true
  2-slot ring buffer (_brandon_overlay_current_gex_profile /
  _brandon_overlay_prior_gex_profile) that only advances on a genuinely
  NEW fetch, so the prior stays valid for the full lifetime of the
  current profile across every entry and every tick. Regression tests
  added (tests/test_brandon_overlay_confirmation_2026_08_25.py,
  TestOverlayGexProfileRotation +
  TestPersistenceGateSurvivesMultipleEvaluationsOnSameProfile) and
  verified via negative control (temporarily reverted to the buggy
  rotation — 3 of 4 new tests failed as expected, including the direct
  end-to-end reproduction; restored the fix, all pass). Full suite:
  2484 passed, 0 failed after the fix.
- 2026-08-21 full-day audit LOW/INFO follow-ups (THE GOLDEN LOOP, 1 review
  round + 1 investigation). Same-day full-strategy execution audit for
  2026-08-21 (itself CLEAN — confirmed the prior night's MKT-047 deploy held
  up correctly in every scenario the day produced) surfaced 3 minor items;
  closed all 3:
  (1) base_strategy.py / strategy.py — the stop-loss "Stop loss executed"
  summary log line printed the static/undecayed buffer level (e.g. $317.50)
  instead of the actual MKT-042-decayed trigger that caused the breach (e.g.
  $405.76, already shown correctly one line above in the STOP-DETAIL/
  MKT-046 output) — display-only, DB/state/P&L math were already correct
  (a 2026-08-20 fix already recorded the decayed value into
  trade_stops.trigger_level, but only for that DB column, not this line).
  Fixed with a new `display_trigger_level` parameter on the shared
  MEICStrategy._execute_stop_loss (base_strategy.py) that changes ONLY the
  final returned string; HydraStrategy's override now computes
  `effective_trigger_level` BEFORE calling super() (verified safe —
  _get_effective_stop_level depends only on entry state + the wall clock,
  nothing super() mutates) and reuses the same value for both the existing
  DB write and the new display parameter. The sibling MKT-025 short-only-
  stop branch (currently dormant — short_only_stop=false on every tracked
  config) had the identical bug in its own separately-implemented return
  string; fixed for completeness, reusing its own already-computed
  effective_trigger_level. Review confirmed this has ZERO observable effect
  on B tonight — B runs narrow_spread_stop.enabled=true (A2 %-of-width
  mode), under which _get_effective_stop_level short-circuits to the same
  static value stop_level already equals, so the fix's visible effect is
  confined to A and C's shadow logs. Also flagged (documented, not fixed):
  the Telegram/email alert body and the (globally-disabled) Sheets log still
  source the static level for the same event — pre-existing, unaffected by
  this diff, a candidate for a future full-accuracy pass.
  (2) base_strategy.py — `_estimate_entry_credit_ib` returned unrounded
  floats, so an economically-exact credit (e.g. mid 0.15 - mid 0.10 =
  $0.05/share = $5.00 total) could land as a float artifact like
  4.999999999999993 and miss a credit-gate `>=` threshold it should clear by
  noise alone. Real incident: variant C's Entry #1 put credit missed the
  MKT-029 fallback-acceptance branch this way (made no difference that day —
  the call side was independently vetoed). Fixed by rounding both
  estimated_call_credit/estimated_put_credit to the cent at the point of
  computation, mirroring the pre-existing rounding already applied a few
  lines below for the MKT-048 fillable-credit stash. Review brute-forced
  ~14,400 realistic penny/nickel-tick bid/ask combinations and confirmed the
  true noise-free credit is always an exact $0.50 multiple given IBKR's
  option-tick quantization — round-half-to-even ties are not a reachable
  risk here; round() only ever cleans up ~1e-13 IEEE-754 noise. Review also
  found (documented, not fixed) the identical unrounded-credit pattern in
  MKT-020/MKT-022's progressive OTM-tightening scans — currently dead code
  on B and C (both set brandon_disable_progressive_tightening=true), only
  reachable on A (dry-run-shadow, no real orders); worth the same fix if
  tightening is ever re-enabled on a live variant. A MEDIUM-severity version
  of this same finding was raised then adversarially REFUTED for
  overclaiming "live, reachable... real paper money" risk — correctly
  downgraded once B/C's config gating was traced.
  (3) D's "unexplained near-nightly restart pattern" (flagged as an audit
  LOW item, not a confirmed bug) — investigated and fully explained by
  benign causes, no code/config fix needed. Every one of 7 restarts in a
  2-week lookback traces to a `sudo systemctl restart...` audit line from
  the operator account within 1-2 minutes prior (routine post-deploy
  restarts and debug sessions) — no autonomous crash-loop, no timer, no
  cron, no OOM kill anywhere in the window. The one ungraceful SIGKILL
  (2026-08-18, all 5 units simultaneously, not D-specific) is the same
  fleet-wide grpc-core client-teardown shutdown-hang first flagged
  2026-08-03 and already root-caused + mitigated the very next morning in
  commit 3bce8940 — likely the incident that motivated that fix. Zero
  SIGKILLs have recurred on any hydra unit since.
  10 new tests in tests/test_audit_minor_fixes_2026_08_21.py, both code
  fixes negative-controlled (reverted, confirmed RED, restored, confirmed
  GREEN). 1 review round (2 reviewers + verify pass on every finding): both
  fixes PASS, 5 findings confirmed (all INFO/LOW, no defects — reassuring
  observations + this version-history reminder + documented adjacent gaps),
  1 MEDIUM finding adversarially refuted (see above). Full suite: 2393
  passed, 15 skipped.
- MKT-047 EOD-flatten continuous re-check + dry-run cost correction
  (2026-08-20, THE GOLDEN LOOP, 2 review rounds). Prompted by the same-day
  full-strategy execution audit, which surfaced two real production
  incidents:
  (1) strategy.py — new _eod_flatten_dry_run_correct(entry, side_name) fixes
  a dry-run zero-cost booking bug on A/C: in dry-run, _close_position_with_
  retry (SAFETY-DRY-04) never produces a simulated fill price for an early
  close, so the side's FULL credit was booked as if it closed for free.
  Mirrors Brandon's existing TP/breach correction pattern (fall back to the
  pre-close spread-value mark). Real incident: variant A's day flipped from
  a reported +$24.85 to a true ~-$40/-$55; C overstated by ~$490 (+$619.50
  reported vs ~+$129.50 true). Wired into both the primary
  _execute_eod_flatten sweep and the new re-check below.
  (2) strategy.py — new _check_eod_flatten_recheck() closes a real near-miss
  on B (live paper money): the primary MKT-047 sweep decides once, at 15:50
  ET, whether each side is safe to ride to free expiry — two short puts
  measured 11pt OTM at that single check and were left riding, but SPX
  drifted and the cushion shrank to 0.84pt (near-ATM) at 15:57:30 before
  recovering to 1.4pt by close. No loss resulted, but nothing re-evaluated
  the decision as price kept moving. The new function re-watches every side
  left riding on every tick (reusing the existing ~2-12s monitoring cadence)
  from the moment the primary sweep fires until close, closing a side that
  drifts back within the cushion and applying the dry-run cost correction
  above.
  Round-1 review (3 reviewers) found 2 HIGH + 3 MEDIUM/LOW issues before
  this could ship: a 90s failed-close cooldown that only cleared on eventual
  success, not on recovery — a side that failed, went briefly safe, then
  drifted back at-risk within the same 90s window stayed silently
  unprotected; the per-entry retry loop had no wall-clock bound across
  multiple entries in one tick, letting several stuck legs compound serially
  and starve every other entry's safety check for up to the full ~10min
  window; a hardcoded now.hour>=16 market-closed bound that ignored
  early-close (1:00pm ET) days; a new _eod_side_is_live_short helper missing
  the pivot_closed exclusion already present in the pre-existing
  _eod_flatten_can_skip_side gate; and a trade_stops DB write-ordering gap
  (inherited from Brandon's pre-existing correction pattern, does not affect
  real P&L, documented not fixed). Fixed: clear the cooldown the instant a
  side is observed OTM-safe again, not only on a later successful close; a
  60s per-tick wall-clock budget (time.monotonic) so a stuck leg can only
  block one tick, not compound across entries within it; mins_to_close now
  computed via shared.market_hours.get_market_close_time(now), matching the
  existing pattern in _place_marketable_close; pivot_closed added to
  _eod_side_is_live_short.
  Round-2 review (3 reviewers + independent verification of every finding)
  confirmed all 4 round-1 remediations hold, but surfaced one new real HIGH
  finding via a dedicated interaction-focused pass: the two HIGH fixes above
  compound ACROSS ticks, not just within one — a persistently
  oscillating/failing early entry, repeatedly re-armed by the clear-on-safe
  fix, can dominate the 60s budget on many consecutive ticks (fixed
  iteration order restarts from the front every tick), starving a later,
  unrelated entry of its own recheck coverage for a meaningful fraction of
  the ~10min window — reopening HIGH#2's own anti-starvation intent. Fixed
  with a round-robin iteration order (_eod_recheck_next_start_idx): each
  tick starts where the previous tick left off, so an entry that blows the
  budget gets pushed to the back of the queue instead of perpetually
  occupying the front. Two other round-2 claims (an alert-spam risk from the
  clear-on-safe retry cadence; an intermittent full-suite test flake) were
  independently adversarially verified and refuted — the alert path already
  goes through AlertService's existing content-dedup gate, and the flake
  claim could not be reproduced (0/3 full-suite runs, 0/1 targeted prefix
  run, 10/10 isolated runs) and had no plausible mechanism given the test's
  full determinism/isolation.
  30 new/updated tests in tests/test_eod_flatten_recheck_and_dryrun_fix_
  2026_08_20.py — every fix (both original + all 5 remediations)
  independently negative-controlled (reverted, confirmed RED, restored,
  confirmed GREEN). Full suite: 2383 passed, 15 skipped. Deploy note: NOT
  yet deployed as of this entry — B is live and trading; deferred to the
  next confirmed-flat window.
- Full-strategy execution audit follow-up fixes (2026-08-20, THE GOLDEN LOOP,
  2 review rounds). Prompted by a comprehensive audit of every variant's full
  2026-08-19 trading day plus independent re-verification of everything
  deployed the night before. P&L itself was correct everywhere (every
  variant's ledger reconciled exactly); these fixes close real tracking/
  attribution/analytics gaps found in that audit, all on variant B (the live
  seat) except A1:
  (1) base_strategy.py — a failed entry's leg-in that gets safely unwound
  (_unwind_partial_entry) or an ORDER-010 accumulated partial that gets
  market-flattened (_flatten_accumulated_partial) now books the round-trip's
  commission (2x commission_per_leg x quantity — open, never booked since the
  entry never completed, + this close) into daily_state.total_commission.
  Previously invisible entirely; the reported day cost understated the true
  economic cost of a failed attempt. Real 2026-08-19 incident: variant B
  entry #6's ~25-contract round trip.
  (2) brandon/strategy.py — _brandon_settle_hedges() now groups
  _brandon_hedge_legs by placed_at (shared exactly across every leg of one
  _brandon_place_overlay() call) before settling, so an entry that receives
  TWO independent hedge placements hours apart (e.g. a call debit spread
  morning, a put butterfly afternoon) settles as two correctly-labeled
  HedgeSettlements instead of one merged, mislabeled record (aggregate $ was
  always right; structure/threatened_side attribution was not). Real
  2026-08-19 incident: variant B entry #5 (4 real placements, only 3
  BRANDON-OVERLAY-SETTLED lines). Round-1 adversarial review found and fixed
  a genuine atomicity regression this refactor introduced (booking could
  complete for one group while a later group's logging/Telegram raised
  before the entry-level guard was set, risking a double-book on a same-day
  restart) — restructured into a pure-compute phase (settle_hedge, no side
  effects), then an atomic book+guard phase (pure arithmetic, zero I/O), then
  logging/Telegram strictly after. Empirically reproduced and closed.
  (3) brandon/strategy.py — _expected_position_quantities() and
  _get_current_position_size() now exclude entries already in
  _brandon_overlay_booked (settled). _brandon_hedge_legs is intentionally
  NEVER cleared of settled legs (the dashboard's brandon_hedge_legs.json
  sidecar reader needs them to keep showing settled hedges after close — see
  the dashboard fix below), but a settled hedge's real IBKR position no
  longer exists — without this exclusion, every same-day restart after a
  hedge settled logged a permanent POS-003 "ambiguous, leaving for manual
  review" warning indistinguishable from a genuinely stuck leg. Round-2
  review confirmed this is safe on the normal path (an entry can't reach
  _brandon_overlay_booked before POS-004's broker-confirmed-flat check
  passes, since that check reuses this same method) and flagged one DORMANT
  gap for the future: MKT-018 early-close (disabled on every variant today)
  has no broker-confirmation wait and Brandon doesn't flatten hedge legs in
  that path — documented in the code, not fixed (not reachable while
  early_close_enabled stays false).
  (4) strategy.py — _execute_stop_loss()'s non-short-only branch now records
  the MKT-042-decayed _get_effective_stop_level() value (what the live
  trigger check actually fires against) into trade_stops.trigger_level,
  instead of the static entry-time base level — any stop firing inside the
  ~4h decay window (most 0DTE stops) had this DB column off by the decay
  multiplier, feeding wrong data into buffer-calibration/slot_edge/HERMES
  analysis. Real 2026-08-19 incident: variant A entry #2 put (DB showed
  $405, log showed the stop fired against an effective ~$530 trigger).
  Round-1 review found the initial version leaked the decayed value into
  _record_stop_to_db()'s net_pnl fallback too (used when actual_close_cost
  is unknown), diverging from daily_state.total_realized_pnl (which stays
  static, booked separately inside super()._execute_stop_loss()) — fixed by
  adding a dedicated effective_trigger_level parameter that feeds ONLY the
  trigger_level column; the original stop_level parameter keeps its exact
  prior meaning and net_pnl-fallback behavior. Round-2 review found the same
  gap, still unclosed, in the MKT-025 short_only_stop branch (currently
  dormant — false on every tracked config) — closed for completeness.
  (5) CLAUDE.md — corrected two stale claims found during the audit: the
  documented B/C stop formula (credit+buffer) is no longer what actually
  fires on B, which has run the A2 %-of-width override since the 2026-07-24
  swap; and skip-worktree does NOT block a git pull's fast-forward from
  overwriting config_variant_*.json content (only suppresses git status/
  diff/add from flagging local edits) — empirically confirmed the same
  night when a routine pull silently (and harmlessly, this time) applied a
  tracked value to the VM's live B/C configs.
  Also same night: 2 real dashboard display bugs fixed and deployed (see the
  entry below this one) plus verification that the 2026-08-19 shutdown-hang
  fix genuinely works (3-6s clean restarts vs the prior 58-84s, once
  properly exercised by a restart that actually loaded the fixed code).
  15+ new/updated tests across tests/test_failed_entry_commission_tracking_
  2026_08_20.py, tests/test_brandon_strategy_integration.py, tests/
  test_brandon_overlay_live_sizing_2026_07_21.py, tests/
  test_stop_db_decay_recording_2026_08_20.py, and a fixture fix in tests/
  test_preflight_audit_fixes.py — every negative control independently
  re-verified by BOTH review rounds, not just the author. Full suite: 2353
  passed, 15 skipped. Deploy note: NOT yet deployed as of this entry — B is
  live and trading; deferred to the same night's safe window (B flat).
- Brandon defensive-overlay hedge tightening + PII fix-forward (2026-08-19,
  THE GOLDEN LOOP, 2 review rounds). Prompted by a live-day review of B/C's
  overlay hedge history: an event replay found the hedge (debit-spread pre-
  12:30 ET / butterfly after) was arming well before real danger on B/C's
  narrow 5-10pt spreads, and never once defended a side that was actually
  breached. Two changes, both scoped to the defensive_overlay layer only —
  the credit+buffer stop-loss and the independent GEX-fallback stop
  promotion are untouched:
  (1) brandon/strategy.py:_brandon_check_overlay() — OverlayConfig's
  require_gex_confirmation was `(profile is not None)`, an unreviewed
  default from the original 2026-05-05 commit that let a hedge fire on
  distance alone whenever the Polygon GEX profile was simply present,
  without an actual accel-zone confirming real danger. Changed to always
  `True`. Does not weaken Polygon-outage protection — that path already
  runs through the separately-tested _brandon_alert_gex_fallback stop
  promotion, independent of this overlay.
  (2) config_variant_b.json / config_variant_c.json — trigger_distance_pts
  25 -> 15pt. See each file's _comment_trigger_distance_pts for the full
  rationale and confidence caveat (LOW-MEDIUM; small event sample).
  Added BRANDON-OVERLAY-WATCH instrumentation (60s-throttled per side) that
  logs distance-at-tick + gex_confirmed whenever price is within 2x the
  trigger distance, so a future replay has real recorded data instead of
  inferred bounds. Round-1 review found 4 real issues, all fixed: missing
  put-side test coverage for the GEX-confirmation fix; no config-wiring
  test proving the JSON value actually reaches the strategy; the new WATCH
  log had no throttle (would spam every tick near a threatened strike);
  gex_confirmed could read misleadingly. Round-2 re-verified all fixes
  independently and found none further. 13 new tests across
  tests/test_brandon_strategy_integration.py, negative-controlled
  throughout (each fix reverted in isolation, confirmed red, restored,
  confirmed green) — 100/100 passing in that file, full suite 2331
  passed/15 skipped. Bundled in the same commit: a PII fix-forward —
  bots/hydra/config/config_variant_{b,c}.json's alerts.email had been
  overwritten from the "your@email.com" placeholder to a real address by
  an autonomous on-VM commit (HOMER's git auto-commit, a known gotcha —
  see the operator memory) that reached origin; restored the placeholder
  going forward per an explicit operator decision (fix-forward only, not a
  history rewrite — this is a private repo and an email address, not a
  credential). Deploy note: NOT yet deployed as of this entry — bundled
  with the shutdown-hang hardening below, both deferred to the same safe
  window (B flat or market closed).
- Strategy-process shutdown-hang investigation + client-hygiene hardening
  (2026-08-19, THE GOLDEN LOOP, 2 review rounds). Root-caused the recurring
  "SIGTERM logs 'Shutdown complete' but the process doesn't actually exit
  for 44-82+s, needing a forced SIGKILL" symptom first flagged 2026-08-03
  (broker-side fixed then; strategy-process side left open). Workflow-driven
  investigation (code audit + live VM evidence + grpcio-internals research)
  found: the lingering grpc_global_tim/event_engine/lifeguard child threads
  seen at SIGKILL time are grpc-core PROCESS-GLOBAL singletons, lazily
  spawned by the first channel any client library constructs (Secret
  Manager, used by every variant at startup; Pub/Sub, constructed even on
  alert-DISABLED D/E per AlertService's L-C2 comment) — confirmed via
  grpcio 1.80.0's own compiled source strings that these can only be torn
  down by grpc's internal shutdown sequence at real interpreter exit, not
  by closing an individual channel. The "abandoned Pub/Sub publish future"
  theory was checked against real logs and does NOT fully explain it alone
  (D hit the identical hang with zero Pub/Sub calls that day, alerts
  disabled). Shipped as honest, real client-hygiene hardening — NOT a
  proven elimination of the underlying grpc-core teardown latency:
  AlertService.close() (new) releases the Pub/Sub publisher's channel
  promptly on a bounded background thread (CLOSE_TIMEOUT_S=5s, matching
  shared/logger_service.py's _sheets_call_with_timeout convention), called
  from bots/hydra/main.py's shutdown sequence via two new testable helpers
  (close_alert_service_safely, log_shutdown_diagnostics — the latter logs
  live Python thread names + /proc/self/status's native thread count right
  before "Shutdown complete", filling the exact evidence gap that made
  this investigation need a full forensic pass instead of a log read).
  shared/secret_manager.py's get_secret()/update_secret() now release
  their per-call SecretManagerServiceClient the same way. Round-1
  adversarial review (3 reviewers) found 6 real issues, ALL fixed: (1) an
  initial future.cancel() "fix" was a hard no-op for Pub/Sub futures
  (verified against the installed library source) — removed rather than
  left in place implying a mitigation that doesn't exist; (2)
  AlertService.close()'s close call initially had no timeout, breaking
  this codebase's own bounded-blocking-call convention — fixed; (3) an
  unsynchronized self._publisher read-then-use (TOCTOU) — narrowed via a
  local snapshot; (4) HIGH — the initial secret_manager fix used the
  client as a context manager, and a close-time exception AFTER a
  successful RPC propagated past the pending return, reporting a real
  secret fetch/update as a failure (reproduced empirically) — fixed by
  moving the close into an explicit `finally` that can never override an
  already-decided RPC outcome; (5) matching test-coverage gap — closed;
  (6) the new helpers were only wired into run_bot()'s main-loop finally:
  block, not its ~6 earlier startup-failure early-return paths — fixed,
  all now call both helpers (passing None for `strategy` where it isn't
  in scope yet). Round-2 review re-verified all 6 fixes independently
  (fresh code reads + empirical repro, not just re-reading round-1's
  claims) and found ONE more real issue via a fresh sweep:
  _close_secret_manager_client's own threading.Thread()/.start() calls
  were unguarded, so a failure to even spawn the close thread (e.g. OS
  thread exhaustion) reproduced the identical success-masked-as-failure
  bug through a different trigger — fixed by wrapping the spawn itself.
  25 new tests (tests/test_shutdown_hang_grpc_cleanup_2026_08_18.py),
  negative-controlled throughout both rounds (each specific fix reverted
  in isolation, confirmed the matching test goes red, restored, confirmed
  green) — caught 2 real bugs in the tests THEMSELVES along the way (a
  simulated-hang duration shorter than the bound being tested, silently
  passing either way; the process-wide `time` module patch from an
  existing autouse fixture silently neutering a time.sleep()-based hang
  simulation) before they could ship as false-confidence coverage. Full
  suite: see the run immediately after this entry for the final count.
  Deploy note: NOT yet deployed as of this entry — 2026-08-19 is a live
  trading day with variant B (the live paper seat) holding real open
  positions; deploy deliberately deferred to a safe window (B flat or
  market closed), never a mid-session restart with positions open.
- Calendar (D/E) daily-reset sidecar race + phantom-activity EOD summary
  (2026-08-18, THE GOLDEN LOOP). Investigated the previously-unresolved
  "D's dc_open_trades.json came back empty" loose thread (proven not caused
  by the 2026-08-17 pnl_history deploy, but never root-caused) and found two
  distinct real bugs in calendar_strategy_base.py, both applying to D and E:
  BUG A (write-ordering race): CalendarStrategyBase._reset_for_new_day()
  re-attaches any carried multi-day position AFTER calling
  super()._reset_for_new_day() — but the base reset ends with its own
  _save_state_to_disk() call, made while daily_state.entries is still the
  freshly-emptied list (the carry re-append hasn't run yet). Via this
  class's _save_state_to_disk() override, that also writes dc_open_trades
  .json EMPTY. Harmless if a later same-day save re-persists the (correctly
  repopulated in-memory) state first; but a restart landing in that window
  reads the empty sidecar on boot and permanently drops the position from
  tracking, no further monitoring ever. Confirmed this exact sequence
  produced the observed 2026-08-17->18 empty file (its mtime lands on the
  reset that also logged the [CAL-CARRY] carry-forward for it). FIX: track
  re_save_needed = bool(carried) and call _save_state_to_disk() again at
  the end of _reset_for_new_day(), once daily_state.entries is correct.
  BUG B (phantom EOD summary): main.py's had_trading_activity gate included
  `len(daily_state.entries) > 0`, which is always true for as long as ANY
  multi-day position is carried (re-attached every reset) — it can never
  distinguish "holding a position, nothing new today" from real activity.
  Observed: at 00:00:36 ET on 2026-08-18, 14 seconds after the midnight
  reset, this falsely read True purely because D's carried Aug-13 calendar
  was in daily_state.entries — triggering log_daily_summary() to book the
  position's stale reset-moment unrealized mark (-$323.75) into
  hydra_metrics.json as a fabricated "realized" result for a day that had
  not started trading, corrupting D's cumulative track record for that
  date (needs a separate manual data reconciliation on the VM; not
  self-healing since the position was never actually settled). FIX:
  extracted the check into MEICStrategy._had_trading_activity_today()
  (base_strategy.py, byte-identical default logic — A/B/C unaffected) and
  overrode it in CalendarStrategyBase to require either nonzero realized
  P&L/entries_completed, or at least one entry whose entry_time falls on
  TODAY — a carried-only entry no longer counts. main.py now calls
  strategy._had_trading_activity_today() instead of re-inlining the check.
  14 new tests (tests/test_calendar_carry_and_activity_gate_2026_08_18.py),
  including a real end-to-end test that writes/reads the actual sidecar
  file. Negative-controlled: 13 of 14 correctly fail with both fixes
  reverted (the 14th is a no-carry no-op check, correctly unaffected).
  Full suite: 2294 passed (was 2280), 15 skipped.
- Fix #84's final-pnl_history-point moved to log_daily_summary() (2026-08-17).
  B's dashboard "today" card showed +$78.40 for the whole evening after the
  true settled total was -$76.60 — exactly the -$155.00 combined loss on two
  Brandon defensive-overlay hedges (entries #3/#4) that settled a few seconds
  AFTER the point had already been written. ROOT CAUSE: Fix #84 wrote the
  "final" _pnl_history point inside check_after_hours_settlement() (strategy.
  py), which main.py calls BEFORE log_daily_summary() — but for a Brandon
  variant, log_daily_summary() is what settles the hedges (_brandon_settle_
  hedges folds their P&L into total_realized_pnl before calling super()), so
  the point captured a pre-hedge-settlement snapshot nothing ever corrected.
  The real Telegram/email alert and DB daily_summaries row were NEVER wrong —
  both are built later, inside log_daily_summary()'s own get_daily_summary()
  call, after hedge settlement. Only the dashboard's in-memory pnl_history
  curve had this staleness bug.
  FIX: removed both Fix #84 call sites from check_after_hours_settlement()
  (strategy.py, ~line 13043 area); added the final-point write to base_
  strategy.py's log_daily_summary() (MEICStrategy — every concrete strategy
  reaches this via super()) instead, positioned right after net_pnl/
  commission are computed and using that SAME net_pnl the alert/Sheets/DB row
  already report. Since a subclass's own settlement work always runs BEFORE
  its super().log_daily_summary() call reaches this method's body, the point
  can no longer be written ahead of any subclass-specific settlement step —
  not just Brandon's, whatever future ones get added too. Same-minute points
  now overwrite instead of appending a duplicate (matches the regular
  heartbeat-driven pnl_history updater's existing convention).
  Applies to all five variants (A/B/C/D/E all reach the shared base method);
  in practice only B/C's Brandon hedges can trigger the staleness this fixes.
  6 new tests (tests/test_pnl_history_settlement_ordering_2026_08_17.py),
  negative-controlled (5 of 6 correctly fail with the fix reverted — the 6th
  covers a zero-expired-credit path that was already a no-op pre-fix). Full
  suite: 2275 passed (was 2269), 15 skipped.
- GEX accel-zone peak persistence gate (2026-08-12, THE GOLDEN LOOP). Ships
  INERT — accel_peak_persistence_enabled defaults False in both AdjusterConfig
  and the strategy config-read; config_variant_b.json/config_variant_c.json
  are NOT edited by this change, so this deploy is a behavioral no-op on both
  live B and shadow C. Flipping it on is a deliberate, separate follow-up
  (C first, observe, then B) — see below.
  CONTEXT: a workflow-driven forensic investigation (source-read + 45-day DB
  baseline + per-event GEX/price detail + price-action counterfactual) into
  B/C's 3-consecutive-zero-entry-day streak (2026-08-10 -> 08-12) found the
  cause: the GEX accel-zone strike-veto — which can abort an ENTIRE entry via
  require-both-sides — fires off a single, unsmoothed GEX-profile read.
  Stable-peak days (08-10) correctly predicted a real pin; drifting-peak days
  (08-11, early 08-12, peak moving 15-40pt between entry-slot reads) did not
  — SPX moved away and never returned. ~1-in-3 hit rate across the week's 18
  events. Not new to this week either: the mechanism has been the dominant
  skip cause fleet-wide since one_sided_entries_enabled=false shipped
  2026-07-16 (C ran an even longer 6-day solo dead streak 07-17->07-24 at
  HIGHER VIX, ruling out "low VIX explains it").
  AUDIT-BEFORE (verified directly against source, not assumed): gex_provider.
  py's _detect_clusters/_flush_cluster recompute GEXCluster.peak_strike fresh
  from scratch on every build_profile() call — zero persistence anywhere.
  gex_strike_adjuster.py's AdjusterConfig.accel_peak_locality_pts defaults
  25.0, unoverridden in either config_variant_b.json or config_variant_c.json.
  strategy.py's _brandon_get_gex_profile has a 3-min TTL cache; _calculate_
  strikes (delta-target picker) is the ONLY call site using force_refresh=
  True, meaning exactly one genuinely-fresh Polygon read happens per entry-
  slot attempt (B's slots are 30 min apart — well beyond the TTL and Polygon's
  own ~15-min update cadence, so consecutive entry slots are genuinely
  independent reads). _brandon_apply_strike_adjuster's call-side
  require-both-sides abort used to `return` immediately, so the put side
  never even ran — zero log evidence of what it would have decided.
  DESIGN: adjust_call_strike/adjust_put_strike gain a `prior_profile` param
  and two new AdjusterConfig fields (accel_peak_persistence_enabled=False,
  accel_peak_persistence_tolerance_pts=10.0). When enabled and a prior read
  is supplied, an in-locality accel-zone SKIP only fires if `prior_profile`
  ALSO shows a covering accel cluster (same expiry) whose peak is within
  tolerance of the current peak — otherwise the decision falls through to the
  existing decel/SHIFT check, then KEEP, exactly as if this accel zone
  weren't in locality range at all (no bolt-on "downgrade to KEEP" branch
  needed — a bare `continue` reuses the function's existing fallthrough).
  A third `force_unconfirmed` param (added in round 3, see below) makes that
  same fallthrough reachable even with `prior_profile=None`, for the case
  where the only "prior" available IS the current read itself (see round 3).
  strategy.py tracks `self._brandon_prior_gex_profile` (per-variant, in-
  memory, unpersisted — B and C run different entry-slot grids, so "the
  previous read" is inherently a per-variant concept; a restart or the first
  slot of the day simply runs with no prior, falling back to today's single-
  read behavior for that one slot). SECONDARY FIX: the call-side
  require-both-sides abort no longer `return`s immediately — an
  `already_aborted` flag now lets the put side still evaluate + log (never
  mutate) after a call-side abort, closing the observability gap.
  REVIEW — 3 rounds, all with independent adversarial verification of every
  finding (not just asserted):
  Round 1 (3 parallel dimension reviewers — correctness, live-trading
  blast-radius, test-coverage — each finding independently re-derived by a
  fresh verifier) found and fixed: (a) HIGH — a self-comparison bug. The
  rotation guard only stopped the POINTER (self._brandon_prior_gex_profile)
  from being reassigned on a repeat sighting of the same profile; it did NOT
  stop that already-rotated pointer from being read back out and handed to
  the confirm check as `prior_profile` against the very profile it was set
  from — a real self-comparison (trivially "confirmed" at 0pt drift,
  indistinguishable in the log/reason string from a genuine independent
  second read). Reproducible via an entry retry reusing the same
  force-refresh cache write (ENTRY_RETRY_DELAY_SECONDS=15s < the 30s
  force-refresh sibling-reuse window), or via any of _brandon_get_gex_
  profile's stale-fallback branches (failure cooldown, spot<=0, fetch
  exception) returning the same cached profile. Fixed in round 1: `prior_
  profile` is nulled to None whenever its fetched_at matches the current
  profile's — a prior that IS the current read is not an independent read.
  (Refined in round 3 below — nulling to None alone turned out to conflate
  this case with "no prior has ever been read," which needs different
  handling; `force_unconfirmed` is the final mechanism.) (b) LOW — a
  misleading "no matching accel zone in prior read" log message when a
  covering cluster WAS found but on a mismatched expiry; split into an
  explicit 3-way branch. (c) MEDIUM test-coverage gaps — missing put-side
  mirrors for two call-side tests, no exact-tolerance-boundary test, no
  dual-side (call+put simultaneously) integration test, and the existing
  same-fetched_at rotation test only asserted the pointer (trivially true
  either way), never the actual confirm-check outcome — all closed with new
  tests, including a precise unittest.mock.patch.object spy test asserting
  prior_profile=None is what actually gets PASSED to the adjuster on a
  same-fetched_at reuse (the mechanism-level proof, since the SKIP/KEEP
  ACTION alone can coincide between "self-confirmed" and "no-prior-
  available" when the peak is in locality either way).
  Round 2 (fresh independent reviewer, no knowledge of round 1's findings,
  + independent verification) converged on the round-1 mechanism: traced
  every return path of _brandon_get_gex_profile by hand and confirmed the
  fetched_at-based guard is generically correct across all of them;
  confirmed the new tests genuinely exercise what they claim (no
  tautological asserts); found only a trivial unresolved forward-reference
  type hint (GEXCluster referenced but not imported in gex_strike_adjuster.
  py — fixed) and a version-history pointer gap. No logic defects.
  Round 3: triggered by a SEPARATE follow-up review (a 3-lens interaction
  check — breach-exit, defensive overlay, and a full state-assumption sweep
  across bots/hydra/brandon/ — run specifically to clear the feature for its
  first real activation, accel_peak_persistence_enabled=true on variant C
  only) whose adversarial verifier, while confirming all three lenses clear,
  independently surfaced a real gap the three lenses themselves weren't
  scoped to catch: round 1's "null to None whenever fetched_at matches" fix
  made a same-profile ENTRY RETRY (ENTRY_RETRY_DELAY_SECONDS=15s, comfortably
  inside the 30s force-refresh sibling-reuse window, so a retry 15s later
  reads back its own prior write) collapse to prior_profile=None — which the
  adjuster treats identically to "no prior has EVER been read," the
  intentional legacy-SKIP path for the genuinely first evaluation of a day.
  Fail-safe in direction (skews toward MORE skipping, never toward placing
  something a clean read would have blocked) but it silently reverted some
  retried entries to pre-persistence-gate behavior while looking identical
  in the logs to a genuine decision — directly undermining the point of the
  C-only observation trial this flip exists to run. Fixed: a new
  `force_unconfirmed: bool = False` param on adjust_call_strike/
  adjust_put_strike, set by the caller specifically for the same-fetched_at
  case, distinct from `prior_profile=None`. It routes straight to
  "unconfirmed" (fall through to SHIFT/KEEP with a distinct log detail:
  "re-evaluating the same GEX read as before — no new independent
  confirmation available yet") without touching prior_profile at all,
  leaving the true "no prior ever" first-of-day path untouched. A follow-up
  fresh-eyes round on this specific fix (single reviewer + independent
  verifier) converged: threading verified symmetric across call/put, all 4
  combinations of (persistence enabled/disabled) x (force_unconfirmed
  True/False) traced and confirmed correct, no AttributeError path, both
  strategy.py call sites verified correct, the retry-timing premise
  re-verified against current source (not stale) — no new logic defects.
  5 SEPARATE NEGATIVE CONTROLS actually run across all 3 rounds (sabotage ->
  confirm RED -> restore -> confirm GREEN), not just asserted: the
  persistence-confirmation check itself; the prior-profile rotation
  ordering (reproducing the round-1 self-comparison bug by re-deriving
  prior_profile AFTER rotating instead of before); the put-side
  observability fix (restoring the old early-return); the round-1 fix
  itself (disabling the fetched_at-nulling guard, confirmed the spy test
  goes red); and the round-3 force_unconfirmed fix (reproducing the exact
  retry-collapse-to-SKIP bug, confirmed both the mechanism-level spy
  assertion and a new outcome-level test — an entry that should KEEP on
  retry instead SKIPs — go red, then green on restore).
  Full suite: 2239 passed / 15 skipped / 0 failed (was 2234 after round 2,
  2228 after round 1, 2208 before this feature).
  New/extended tests: tests/test_brandon_gex_strike_adjuster.py (21 new,
  36 total) and tests/test_brandon_strategy_integration.py (10 new, 87
  total).
  NOT DONE, DELIBERATELY: accel_peak_locality_pts (the 25pt buffer) itself
  is untouched — the same distance range produced both this week's one
  correct veto and its incorrect ones, so shrinking it would trade one
  error type for another without fixing the actual (unsmoothed-single-read)
  defect. one_sided_entries_enabled is untouched — every skip this week was
  call-side; loosening require-both-sides would produce put-only entries,
  the exact pattern the onesided_entry_negative_expectancy memory documents
  as net-negative. No 3-read/2-of-3 confirmation window — a simple 2-reads-
  agree gate is the right first step; a longer window would push the
  earliest possible confirmed veto to ~1 hour into the session for
  marginal, currently-unvalidatable robustness gain against an 18-23-event
  forensic sample. config_variant_b.json/config_variant_c.json are NOT
  edited here — flipping accel_peak_persistence_enabled on is a deliberate,
  separate, auditable follow-up: C first (zero live risk), observe
  entries-taken vs. SKIP-avoided over a handful of trading days, then B.
- Direct-Telegram bypass for CRITICAL/HIGH alerts (2026-08-04, THE GOLDEN
  LOOP). Closes the gap the SAME-DAY "alert-delivery reliability hardening"
  entry below explicitly deferred ("NOT DONE, DELIBERATELY: a fully
  independent bypass-Pub/Sub channel") — that fix made Pub/Sub publish
  failures retry + dead-letter, but every path still depended on Pub/Sub
  itself; a real Pub/Sub outage would still silence a CRITICAL/HIGH alert
  completely. User: "let's fix it properly... that is how we should do
  every single feature or fix on this project too" — referring to THE
  GOLDEN LOOP, ported the same day from the Adventist Intelligence project
  (`feedback_golden_loop.md`): plan -> AUDIT-BEFORE -> implement -> test
  (with explicit negative-control proof) -> AUDIT-AFTER (4 rounds here, not
  3 — round 3 found something non-cosmetic) -> converge. This entry is
  written in that shape.
  AUDIT-BEFORE (done before writing a line of code, not assumed): the
  codebase already talks to the Telegram Bot API directly in THREE places —
  bots/hydra/telegram_commands.py's command-poller reply (variant-A-only,
  unusable as a bypass from B/C/D/E), services/homer/main.py's
  send_telegram_alert (closest shape — standalone, no poller coupling),
  cloud_functions/alert_processor/main.py's own send (IS the Pub/Sub path
  itself). None share code. shared/secret_manager.py had getters for every
  OTHER credential type but no get_telegram_credentials(). Conclusion: add
  ONE new getter + ONE new small module, don't write a 4th duplicate, don't
  refactor the other 3 (live, working, unrelated code paths — out of scope).
  IMPLEMENT: shared/secret_manager.py gained get_telegram_credentials()
  (byte-identical pattern to get_saxo_credentials() etc.). New module
  shared/telegram_direct.py: send_telegram_direct(message, title,
  credentials=None) -> bool, POSTs directly to api.telegram.org, Markdown-
  then-plaintext-on-non-200 fallback (mirrors HOMER's proven pattern), 5s
  timeout/attempt, never raises. shared/alert_service.py::AlertService
  gained _attempt_telegram_bypass, called from send_alert's failure tail for
  CRITICAL/HIGH only, right after _write_dead_letter — credentials cached
  on the instance (only on success, so a transient fetch failure retries
  next trigger rather than being treated as permanent).
  4 ROUNDS OF REVIEW FOUND AND FIXED REAL BUGS (this is what AUDIT-AFTER is
  for):
  Round 1 — (a) a double-fetch bug: the original wiring passed a still-None
  credential cache straight into send_telegram_direct, which would then
  re-fetch internally, doubling Secret Manager timeout exposure on exactly
  the failure path the worst-case accounting cares about most. Fixed to
  short-circuit (skip the Telegram POST attempt entirely) if the one fetch
  attempt already failed. (b) a bot-token leak risk: a `requests` connection
  exception can embed the token in the URL it's raised from; telegram_
  direct.py's except block now redacts it before logging (the SAME risk
  bots/hydra/telegram_commands.py's _TokenRedactingFilter was built to close
  for that module — this is a second instance of the identical lesson, not
  covered by that filter since it's instance-based and this is a stateless
  function). (c) recomputed + corrected the shutdown-margin accounting
  (TimeoutStopSec raised 75s->95s hydra units / 90s->110s broker at this
  point in the review).
  Round 2 — found the round-1 "95s" figure still undercounted two terms:
  _write_dead_letter's own 2s bounded flock wait, and (bigger) that the 5
  hydra*.service units — unlike calypso-broker.service — never set
  GCP_PROJECT, so shared/secret_manager.py's is_running_on_gcp()/
  get_project_id() were paying ~3s of metadata-server HTTP round-trips
  before EVERY Secret Manager fetch on those units, not just this bypass.
  Fixed properly, not just re-documented: added Environment="GCP_PROJECT=
  calypso-trading-bot" to all 5 hydra*.service files, matching the broker's
  own already-proven-in-production setting — this actually removes the
  latency system-wide rather than just accounting around it. TimeoutStopSec
  raised again to 100s (hydra units, 88s worst case) / confirmed 110s
  (broker, 96s worst case) still held.
  Round 3 — found something non-cosmetic: the "Pub/Sub client never
  initialized at all" branch in send_alert (not on GCP, or a sustained
  outage the lazy-reinit hasn't recovered from) used to return early WITHOUT
  ever writing a dead-letter record or attempting the bypass — a MORE severe
  case of the exact "Pub/Sub is down" scenario this whole feature exists
  for, silently unprotected by it. Fixed: that branch now falls through to
  the same dead-letter-write + CRITICAL/HIGH-bypass logic as the publish-
  exception tail. Also caught a stale "95s" left in one comment by an
  earlier edit pass that didn't match the actual 100s directive four lines
  later — corrected.
  Round 4 — converged, no new findings. Independently reproduced the full
  suite pass count and confirmed no stray dead-letter files were left by
  the test run.
  Every fix above was proven, not just asserted: THREE separate negative
  controls were actually run during this work (not hypothetical) — the
  bypass call itself disabled -> 6 tests red, restored -> green; the
  credential short-circuit fix disabled -> the specific test for it red
  (showing the double-fetch), restored -> green; the round-3
  never-initialized fix disabled -> its 2 new tests red, restored -> green.
  Full suite: 2208 passed / 15 skipped / 0 failed (was 2182 before this
  feature, climbing from 2153 across the whole 2026-08-04 alert-reliability
  day of work). New test file: tests/test_alert_telegram_bypass.py (26
  tests).
  NOT DONE, DELIBERATELY: telegram_commands.py's and HOMER's existing
  Telegram-send call sites are NOT refactored to use the new shared module
  (scope discipline — live, working, unrelated code paths). Email is not
  given a second bypass channel (Telegram-only; email already shares the
  same Cloud Function as Telegram in the normal path, and Telegram is the
  higher-value "operator's phone, immediate visibility" target).
- Alert-delivery reliability hardening (2026-08-04). While checking for
  anything left half-dug from the 2026-08-03 audit, live logs showed a NEW
  bug on every strategy restart that night: `shared/alert_service.py`'s
  Pub/Sub publish-failure handler logged `f"Failed to publish alert to
  Pub/Sub: {e}"`, but the underlying call (`future.result(timeout=5)`) raises
  a bare `concurrent.futures.TimeoutError()` on timeout — which stringifies
  to `""` — so the log line was `"Failed to publish alert to Pub/Sub: "` with
  nothing after the colon. Confirmed via 30-day history this recurs (5x/30d
  fleet-wide), not a one-off. User's directive, verbatim: "I wanna do it
  properly... this is going to be a world class product used by a lot of
  people in the future... make the basics 100% correct" — same rigor as the
  2026-08-03 fixes: plan -> implement -> test -> adversarial review to
  convergence (3 rounds; rounds 1-2 found 8 real issues across the surface
  the fix touched, round 3 converged clean).
  CORE FIX (`shared/alert_service.py`): a `describe_exception(e)` helper
  (`f"{type(e).__name__}: {text}" if text else type(e).__name__` — never
  blank) applied at every exception-log site in the file. Publish failures on
  CRITICAL/HIGH now get ONE retry (2 attempts total, ~11s worst case) before
  giving up — this alert may be the last thing a process does before shutting
  down (e.g. an emergency-exit alert), so it's worth the bounded second try;
  MEDIUM/LOW stay at 1 attempt (keeps the common case — routine
  bot_started/bot_stopped alerts on every restart — at the old latency). A
  publisher that failed to construct at process start (`_initialized=False`)
  no longer stays permanently local-only for the process's life: `send_alert`
  now lazily retries `_initialize()` on a 60s cooldown. Alerts that still
  fail after the retry budget get a durable, independent record appended to
  `data/failed_alerts.jsonl` (`FAILED_ALERTS_PATH`) — greppable without
  journalctl/GCP access, so a lost alert isn't purely a line in a log file
  that rotates.
  ADVERSARIAL REVIEW FOUND AND FIXED REAL BUGS IN THE FIX ITSELF (this is the
  point of the process): (1) the lazy-reinit block originally reused the
  pre-existing `_gate_lock` (acquired by `_apply_alert_gate` on EVERY
  send_alert call) while holding it across `_initialize()` — an UNBOUNDED
  call (GCP metadata-server discovery has no timeout). A hung reinit on one
  thread would have blocked every OTHER thread's alerts, including a
  concurrent CRITICAL alert from the Telegram poller thread on variant A.
  FIXED: dedicated `_reinit_lock`, acquired NON-BLOCKING
  (`acquire(blocking=False)`) — if another thread is already mid-reinit, the
  caller falls straight through to local-log-only instead of waiting on a
  possibly-hung call. Proven with a real multi-threaded test (not mocked):
  thread A stuck in a faked hanging `_initialize()`, thread B (same instance)
  returns in <1s instead of blocking. (2) `_write_dead_letter`'s
  `fcntl.flock()` was originally a plain BLOCKING call with no timeout — this
  file is shared by every process that constructs an AlertService (variants
  A-E and calypso-broker), and a real Pub/Sub outage (the scenario this file
  exists for) tends to hit them all near-simultaneously, and the write can
  fire synchronously from the main trading loop. FIXED to match this
  codebase's own established `LOCK_EX|LOCK_NB` polling pattern
  (`shared/token_coordinator.py`'s `_acquire_lock`) with a 2.0s bound
  (`DEAD_LETTER_LOCK_TIMEOUT_S`) — skips the write on contention rather than
  blocking. Proven with a real 12-thread concurrent-write test asserting the
  file stays fully parseable, not just that flock() was called. (3) the
  shutdown-margin comment originally claimed the ~11s CRITICAL/HIGH retry
  worst case was "well inside" the 2026-08-03 TimeoutStopSec budgets —
  corrected to an honest accounting: it CAN stack with a single non-abortable
  order-family retry's ~55s worst case within the same shutdown sequence
  (55+11=66s of the 75s hydra-unit budget), leaving materially less headroom
  than the original comment implied, though the remaining shutdown steps are
  fast/local/no-further-network-calls so this should still be sufficient —
  not closed to zero risk, just accurately described now. Deliberately NOT
  wired to `shared.ib_retry.SHUTDOWN_EVENT` (unlike IBKR session/market
  retries): continuing to retry a CRITICAL/HIGH alert during shutdown has
  real safety value (it's often the alert telling an operator something
  needs attention), so aborting it the instant shutdown begins would defeat
  the point — this is a deliberate difference from the 2026-08-03 pattern,
  not an oversight.
  SAME BUG CLASS, FOUND ELSEWHERE BY REVIEW, NOT THE ORIGINAL SWEEP: 4 sites
  in `bots/hydra/base_strategy.py`/`strategy.py` where a CRITICAL/HIGH
  alert's OWN send-failure was logged at `logger.debug` (invisible in
  production) and mislabeled "(non-fatal)" — an untracked orphan broker leg,
  a deferred settlement booking, a failed short buy-back, and (found by
  round-1 review, not the original sweep) a STUCK EMERGENCY CLOSE
  (`_emergency_close_alert_once`) — arguably the most severe of the four, on
  the escalation path for a live unhedged/stuck position. All 4 now
  `logger.error` + `describe_exception`, matching 5 other "alert send failed"
  sites in the same two files that already used warning/error (these were
  regressions from that established convention, not intentional design).
  ROUND-2 REVIEW FOUND THE ENTIRE `bots/hydra/brandon/strategy.py` MODULE —
  the code that runs LIVE on variant B and dry-run-shadow on C — had NEVER
  BEEN CHECKED (the original sweep and round 1 both stopped at
  base_strategy.py/strategy.py). Fixed 5 sites: the chokepoint
  `_brandon_send_telegram` that every single Brandon alert call routes
  through (the fix that actually matters — includes CRITICAL alerts like the
  overlay-partial-fill naked-position warning), 3 call sites whose own
  try/except around that chokepoint is dead code today (the chokepoint never
  raises) but fixed for consistency/defense-in-depth, and one adjacent
  non-alert site (`log_daily_summary`'s settlement-booking except block) with
  the identical blank-message + misleading "(non-fatal)" pattern on a real
  P&L-mismatch risk (same class as the 2026-07-21 dashboard/cumulative
  mismatch documented elsewhere in this file).
  Also fixed: `services/argus/notify.py` (ARGUS's own health-check alert
  delivery) and `shared/data_recorder.py`'s `_safe_write` (wraps
  record_entry/record_stop/record_daily_summary — real trade-record
  persistence), same blank-`str(e)` pattern, diagnostics-only.
  NOT DONE, DELIBERATELY (AT THE TIME): a fully independent (bypass-Pub/Sub)
  delivery channel (e.g. direct Telegram API as a last resort when Pub/Sub
  itself is down) — confirmed ARGUS shares the same Pub/Sub-dependent path
  today, so it can't watchdog a full Pub/Sub outage either. Genuinely
  valuable, but expands the alert-delivery attack surface and secrets
  footprint; deserved its own discussion, not a decision folded into this
  fix. **SHIPPED LATER THE SAME DAY** — see the "Direct-Telegram bypass for
  CRITICAL/HIGH alerts" entry ABOVE this one; this note is kept for the
  historical record of the decision, not as a current gap. `data/
  failed_alerts.jsonl` has no retention sweep (unlike `pre_start_snapshot.sh`'s
  50-snapshot cap) — deliberately: this file grows only on genuine Pub/Sub
  failures (~5/30 days fleet-wide historically, each a few KB), an entirely
  different growth profile from a per-restart snapshot file; flagged, not
  forgotten. (Still true even with the bypass channel — the bypass reduces
  how OFTEN a lost alert needs the dead-letter file as its only record, it
  doesn't change the file's own growth profile.)
  Full suite: 2182 passed / 15 skipped / 0 failed (was 2153 before this fix).
  New test files: test_alert_publish_reliability.py (18, incl. 2 real
  multi-threaded concurrency tests), test_alert_send_failure_logging_
  2026_08_04.py (7), test_alert_diagnostics_argus_and_data_recorder_
  2026_08_04.py (3), test_brandon_alert_failure_logging_2026_08_04.py (6).
- Three fixes from a full-day, all-5-strategy audit (2026-08-03). A deep-dive
  audit (5 parallel agents, every entry for the day checked against DB+logs+
  state) found zero wrong trading decisions but surfaced 3 real issues, fixed
  to varying degrees of completeness based on confidence in the root cause and
  risk on live-trading code — implemented against a written plan, then 3
  rounds of adversarial review (found and closed 4 real issues across rounds
  1-2, converged clean on round 3).
  (1) CALENDAR DASHBOARD P&L BUG (D/E, schema-neutral, display-only) — FULLY
  FIXED. `_save_state_to_disk`'s `pnl_history` builder (`strategy.py`) used the
  credit-vertical formula (`call_spread_credit - call_spread_value`, written
  for A/B/C) unmodified for `CalendarEntry` (D/E), whose fields mean something
  structurally different (a calendar is a debit purchase, not a credit sale).
  Confirmed live: dashboard showed -$164 on E's open position; real P&L
  (`dc_calendar_snapshots` DB / `dc_open_trades.json` sidecar / heartbeat log,
  all agreeing) was -$8 — wrong in BOTH open phases (CALENDAR and TRANSFORMED),
  accidentally correct only in CLOSED. FIX: `isinstance(entry, CalendarEntry)`
  branch adds `entry.unrealized_pnl` (the existing, correct, phase-aware
  formula already used everywhere else calendar P&L is shown) instead, with a
  fresh/marks-not-loaded-yet guard mirroring the pre-existing IC pattern. No
  consumer changes needed (traced every reader of `pnl_history`; D/E's live
  dashboard already bypasses this field via the sidecar, but the underlying
  state-file data was objectively wrong and any future feature reading it
  would have silently inherited the bug). New tests reproduce the actual -$164
  vs -$8 incident numbers and pin a byte-identical non-regression test for the
  untouched A/B/C math (which had no direct test before either).
  (2) BROKER + STRATEGY-PROCESS SHUTDOWN HANG — BROKER FULLY FIXED, STRATEGY
  PROCESSES CONSERVATIVELY MITIGATED, ROOT CAUSE STILL OPEN. Today's deploy
  restart needed a forced SIGKILL across `calypso-broker` (84 processes) and
  `hydra`/`hydra_variant_{b,d,e}` — first occurrence in 2+ weeks of restarts.
  Broker root cause PROVEN: `_on_shutdown`'s `maintain_thread.join(timeout=30)`
  couldn't interrupt an in-flight `ensure_connected()` retry backoff (a plain
  `time.sleep()`, ~63s documented worst case) — landed exactly while the
  broker was mid OAuth-rehandshake. FIX: `shared/ib_retry.py` gained a
  process-wide `SHUTDOWN_EVENT` + `ShutdownRequested` exception + a new
  `abortable_on_shutdown` flag on `retry_with_backoff` (default True); the
  sleep between retry attempts is now `SHUTDOWN_EVENT.wait(delay)` instead of
  `time.sleep(delay)`, aborting within one tick once the event fires.
  `shared/ib_client.py:_ib_call` passes `abortable_on_shutdown=(family !=
  "orders")` — order placement/cancel/modify is DELIBERATELY NEVER abortable
  (bailing mid order-retry risks a naked/partial leg, strictly worse than a
  slow shutdown); every other family (session/market/portfolio/history/oauth)
  is fast-abortable, which is what actually fixes the broker (`ensure_connected`
  is family='session'). `_on_shutdown`'s body was extracted to a standalone,
  directly-testable `_shutdown_broker()` (`services/broker/main.py`) that sets
  `SHUTDOWN_EVENT` before joining; also added a specific `except
  ib_retry.ShutdownRequested: ... break` in the maintenance loop so a
  deliberate shutdown-abort can't be miscounted as a real re-auth failure and
  fire a false "session re-auth FAILED" alert (caught in round-1 review).
  STRATEGY PROCESSES (hydra/A, B, C, D, E): unlike the broker, these talk to
  IBKR only via `BrokerClient` (HTTP proxy, no `retry_with_backoff` of their
  own) and were NOT stuck in any order-placement retry at restart time (fleet
  was flat) — the exact mechanism that made them need SIGKILL is NOT fully
  root-caused. Deliberately did not guess at a fix inside the order-placement/
  emergency-close retry loops on a live-trading process without solid
  evidence. Instead: (a) `TimeoutStopSec` raised on all 6 units — broker
  30s->90s (comfortably above the ~63s non-abortable orders-family worst
  case), hydra*.service 30s->75s (above the 55s worst case for a SINGLE
  in-flight order HTTP call on a 7-contract B/C entry: `place_and_wait_for_
  fill`'s `min(30+3*(qty-1),45)=45s` server-side timeout + `BrokerClient`'s
  +10s pad). ROUND-2 REVIEW CAVEAT, STILL OPEN: this only bounds a single
  HTTP call — a full iron-condor entry can leg in up to 4 legs x 5 retry rungs
  each (`base_strategy.py`'s `PROGRESSIVE_RETRY_SEQUENCE`) with no
  shutdown-flag check between rungs/legs, so `TimeoutStopSec=75` does NOT
  guarantee a graceful stop if SIGTERM lands mid-entry-placement — it narrows
  the window materially (75s vs the old 30s, and vs the true worst case of
  session-hangs that used to compound across MULTIPLE calls) without closing
  it completely. Do not treat this as a closed fix for the strategy-process
  side. (b) `bots/hydra/main.py`'s `signal_handler` now logs a best-effort
  diagnostic snapshot (strategy state, in-progress entry number) on SIGTERM —
  read-only, try/except-wrapped, cannot affect shutdown behavior — so a
  recurrence's logs pinpoint the cause instead of requiring another round of
  journalctl archaeology.
  (3) B/C DELTA-TARGET "DEGRADED-DATA" GUARD — TELEMETRY ADDED, NO BEHAVIOR
  CHANGE (BY DESIGN). The guard (`brandon/strategy.py`, 4δ floor vs an 8δ
  target, added 2026-07-18 after a real -$138 phantom-loss incident) fired 4x
  in one afternoon on B, previously believed rare. Investigation: NOT a bug —
  the ~16% chain-hydration ratio observed is the near-deterministic output of
  a hardcoded `max_contracts_to_hydrate=80` cap on a ~500-strike chain, and a
  quiet/trending low-VIX session routinely pushes the 8δ target outside that
  window. This is a live-trading risk-parameter question (loosen the floor?
  raise the hydration cap and accept more Polygon load? leave it?), not
  something to decide unilaterally mid-fix — so this ships PURE TELEMETRY,
  zero behavior change. Schema v15 (`skipped_entries`: `hydration_pct`,
  `achieved_delta`, `target_delta`, `delta_floor`, all nullable, populated only
  on this specific skip path). ROUND-1 REVIEW CAUGHT A REAL BUG IN THE
  TELEMETRY ITSELF: hydration counts were first tracked as a per-instance
  counter, updated only on a fresh Polygon fetch — but the skip site always
  calls `_brandon_get_gex_profile(force_refresh=True)`, which can return a
  SIBLING VARIANT's just-cached profile (B and C share entry slots) without
  updating that counter, so `hydration_pct` could silently describe a
  DIFFERENT decision than the one it was attached to (or be stale/None) while
  the delta/target/floor fields were fine. FIXED properly, not patched around:
  `chain_total`/`hydrated_count` are now fields ON `GEXProfile` itself
  (`gex_provider.py`), stamped via `dataclasses.replace()` the moment a fresh
  fetch completes, before the profile is stored/cached anywhere — every reuse
  path (in-process TTL cache, cross-process shared-cache file, sibling-variant
  reuse under the fetch lock) now automatically carries correct counts with
  it, by construction, with no separate bookkeeping. `gex_shared_cache.py`'s
  JSON save/load updated to persist the two fields (`.get(...,0)`
  backward-compat for pre-2026-08-03 cache files).
  Full suite: 2153 passed / 15 skipped / 0 failed. New/updated test files:
  test_pnl_history_calendar_fix.py, test_delta_target_telemetry_v15.py,
  test_ib_retry.py (+7), test_ib_client.py (+1), test_broker_shutdown_hang_
  fix.py, test_main_sigterm_diagnostic.py, test_brandon_degraded_delta_guard_
  2026_07_18.py (+6), test_brandon_gex_shared_cache.py (+2).
- Entry-execution-FAILURE recording + alerting (2026-07-31, live incident on
  variant B). Entry #3 exhausted all order-placement retries — IBKR's paper
  matching engine accepted a market order but never filled it (confirmed via a
  direct broker query: the order was genuinely accepted, not rejected, and sat
  with zero fill despite a live moving 5-cent-wide market; a documented IBKR
  paper-API reliability issue, not a HYDRA logic bug) — and the failure
  produced ZERO operator-visible signal: no DB row, no dashboard detail (the
  entry-slot card rendered as a blank "window passed", indistinguishable from a
  slot that never happened), no alert — only a raw log line and an incremented
  in-memory counter (`daily_state.entries_failed`) nothing surfaced. FIX: new
  `_record_failed_entry` (HydraStrategy) reuses `_record_skipped_entry`'s
  plumbing (append to `daily_state.entries`, `skipped_entries` DB row) but sets
  a new `execution_failed` field/DB column (schema v14, additive
  `skipped_entries.execution_failed INTEGER NOT NULL DEFAULT 0`) and alerts via
  a new `AlertType.ENTRY_EXECUTION_FAILED` at explicit `priority=HIGH` — never
  inherited/LOW, since LOW/MEDIUM alerts are silently dropped when a variant's
  `alerts.enabled=false` (the severity bypass in `shared/alert_service.py` only
  lets HIGH/CRITICAL through regardless). Wired into the 4 retries-exhausted
  sinks: `strategy.py` (the live path — covers A directly, B/C by inheritance
  through Brandon's override), `double_calendar_strategy.py` (D) and
  `spy_double_calendar_strategy.py` (E) with `send_alert=False` (their configs
  document "dry-run path emits none" as an intentional no-paging invariant —
  DB visibility only, no Telegram), and `strangle_strategy.py` (unused). D/E/
  Strangle also pass `used_retry_loop=False` (they place in a single attempt,
  no retry ladder — the message correctly says "on the first attempt" instead
  of claiming a retry count that never happened). Dashboard: a new "FAILED"
  disposition (backend `_entry_disposition`, checked before "SKIPPED" — a
  failure sets both `call_side_skipped`/`put_side_skipped=True` too, for
  backward-compat with existing "no real position" checks) rendered as a
  visually distinct red card/badge/dot across every surface that previously
  computed skip status independently and would otherwise have silently
  collapsed a failure into a routine skip: `EntryCard.tsx`, `EntryTimeline.tsx`,
  `Comparison.tsx`, `EntryGrid.tsx`, the iOS Scriptable widget, and the
  `/api/widget` backend. HERMES's daily analyst (`services/hermes/
  data_collector.py`) also checks `execution_failed` first in both
  `_classify_outcome` and its `entry_type` classification — before this fix it
  would have narrated the failure as a clean, uneventful $0 "put_only" trade.
  Found and fixed via 3 rounds of adversarial review (8 findings total across
  rounds 1-2, converged clean on round 3) after implementing against a written
  plan. +26 tests: 4 new files (test_entry_execution_failure.py,
  test_execution_failed_v14.py, test_calendar_execution_failure.py,
  test_hermes_execution_failed_classification.py) plus updates to
  test_strangle_strategy.py and test_dashboard_variant_buffer_margin.py. Full
  suite 2056 passed / 15 skipped / 0 failed.
- Skipped-entry reasons rewritten for humans (2026-07-22). The dashboard
  skip-reason strings carried backend jargon (MKT-011 / MKT-032 / MKT-010 /
  Downday-035 / Upday-035 / "require-both-sides: one-sided (GEX-skip)
  suppressed") that means nothing to a non-operator. Rewrote every user-facing
  `_record_skipped_entry` reason to say WHY in plain English + show the actual
  minimums: the credit gate now reads "Not enough premium … call spread $X
  (need ≥ $min), put spread $Y (need ≥ $min). Skipped (credit gate)."; the
  require-both-sides skip explains one-sided = negative expectancy / naked-short
  tail risk and names the cause (credit gate vs GEX accel-zone skip); illiquid
  wings + conditional-no-trigger similarly de-jargoned. Backend logs keep their
  MKT codes; only the display strings changed. Also RE-ENABLED C's defensive
  overlays (config) now that the sizing fix below is deployed — C runs the full
  Brandon strategy again (loads at its next restart).
- Defensive-overlay LIVE placement over-placement fix + atomicity (2026-07-21,
  found while auditing the B<->C live-paper swap). Overlay leg `quantity` is
  ALREADY scaled to contracts_per_entry (a butterfly is 10/20/10 = 40 for a
  10-lot variant). The live path looped `for q in range(leg.quantity)` and each
  `_place_option_order` placed contracts_per_entry contracts → it attempted
  leg.quantity × contracts_per_entry (400 on a 40-contract butterfly). The
  max_contracts_per_underlying cap then truncated it mid-structure into a naked
  short with NO unwind. It DID fire once in production — on C, 2026-06-10: the
  overlay placed contracts_per_entry × intended qty (98 vs 14 contracts, i.e.
  C's 7-fold) and C's overlays were DISABLED that day as the mitigation (config
  `_comment_disabled`: "re-enable only after the sizing fix"). It has not
  recurred only because C's overlays stayed OFF and B is dry-run — this IS that
  long-awaited sizing fix. FIX: `_place_option_order`/`_place_option_order_ib`
  gained an optional `quantity` (None ⇒ contracts_per_entry, so the IC path is
  byte-identical; ORDER-006 now validates the ACTUAL requested qty). The overlay
  caller places each leg ONCE at leg.quantity, chunked by max_contracts_per_order,
  and is now ATOMIC — a partial fill unwinds every filled leg
  (`_brandon_unwind_overlay_legs` → `_flatten_accumulated_partial`) instead of
  tracking a partial structure / stranding a naked short. +10 tests
  (test_brandon_overlay_live_sizing_2026_07_21).
- Overlay double-book guard, atomic (2026-07-18, follow-up to the reconcile fix
  below). The aggregate-only overlay booking (hedge whose entry is absent from
  daily_state at settle) had NO idempotency guard, so a settle-sweep re-run after a
  restart could double-book it into gross_pnl (B dry-run; C is overlay=False, immune).
  FIX: a UNIFIED per-day set `_brandon_overlay_booked` that BOTH booking paths check +
  set (also closes the presence-FLIP double-book: absent one run, present the next).
  Persisted in hydra_state.json ATOMICALLY with total_realized_pnl (same os.replace,
  same same-day-gated restore) — NOT the hedge sidecar, which would let a crash restore
  the guard without the booked total and silently LOSE the overlay (2nd review finding).
  +9 tests (booking/flip idempotency + save co-location + same-day-gated restore); two
  adversarial-review rounds each caught a real bug pre-deploy. B/C only reconcile 100%
  including on overlay + restart days.
- Reconciliation overlay-aware + per-day unattributed-overlay column (2026-07-18).
  The per-entry identity `sum(trade_entries.realized_pnl) == daily_summaries.gross_pnl`
  had two blind spots that made an audit false-flag: (a) a Brandon defensive-overlay
  hedge whose entry is ABSENT from daily_state at settle (post-close / cross-day
  restart) is booked aggregate-only — its P&L lands in gross but on no entry
  (2026-07-07 B: per-entry sum $2925 vs gross $392, EXPECTED not corruption); (b)
  pre-feature days (< 2026-07-02) carry unbooked 0.0 realized_pnl. FIX: new
  `_unattributed_overlay_pnl()` (0.0 base; Brandon sums settlements whose entry is
  absent) so the live RECONCILE guard identity is `sum(entries) + unattributed ==
  total_realized_pnl` — derived from THIS process's settlement sweep so a genuine
  aggregate double-book still surfaces as drift (not masked). Persisted via schema
  **v13** (`daily_summaries.unattributed_overlay_pnl`, additive/nullable, HOMER
  parity) — forwarded through `_record_daily_summary_to_db`'s payload — so slot_edge
  + offline audits reconcile too. slot_edge cross-check now overlay-adjusted +
  floored to the reliable window (>= 2026-07-02) + intersected to days present in
  daily_summaries (no cross-table drift). Daily/cumulative P&L UNCHANGED (this only
  fixes attribution + the reconciliation check). +15 tests; 4-lens adversarial review
  caught the un-forwarded-key bug (column would have written NULL) pre-deploy. See
  memory `per-slot-edge-and-realized-pnl`.
- Brandon degraded-Polygon-data guard + honest dry-run (2026-07-17). ROOT CAUSE:
  on 2026-07-17 (OPEX Fri) Polygon's greek feed degraded (80/1000 strikes hydrated);
  Brandon's 8δ delta-target, with no real 8δ strikes in a sparse chain, sold the
  "closest" — actually ~0.5-1δ, far-OTM, ~$0.05 premium. Every existing guard missed
  it (profile FRESH so the stale-guard passed; pick BELOW the max-delta clamp; ~$0
  credit so the too-rich price-veto couldn't fire). Impact: live C churned
  protective-long leg-in/unwinds (the net-credit guard-floor saved it → 0 positions,
  no orphans); dry-run B booked 3 phantom $0-credit ICs → dashboard −$138 (commission
  only). A (non-Brandon) unaffected (+$403 normal day). FIXES: (1) find_strike_at_delta
  gains return_delta=True → (strike, achieved_delta) so the caller sees the picked delta
  (bots/hydra/brandon/gex_provider.py). (2) DEGRADED-DATA FLOOR in _calculate_strikes: a
  short below target × min_delta_pct_of_target (config under delta_target_strike_selection,
  default 0.5 → 4δ for an 8δ target) → SKIP the entry (operator-chosen over the
  OTM-multiplier fallback) via entry.abort_entry_reason + a MEDIUM Telegram alert. (3)
  _initiate_entry routes abort_entry_reason to a new _skip_degraded_entry clean-skip (early
  + post-dispatch, mirrors _skip_require_both_sides). (4) HONEST-DRY-RUN: base
  _simulate_entry skips a sim entry when NO ACTIVE side clears the net-credit floor
  (min_net_credit_per_contract×100 = $5/ct), gated by skip_dryrun_below_net_credit_floor
  (default true) — so B stops booking phantom $0 ICs, but a legit one-sided or
  one-viable-leg entry still books (call_active/put_active mirror _execute_entry;
  2026-07-18 review fix). Both knobs config-reversible; A unaffected (non-Brandon → real
  credit). NOTE: the delta-floor guard's one-sided neutrality assumes B/C keep
  one_sided_entries_enabled=false — revisit if that flag is flipped back on. +15 tests
  (test_brandon_degraded_delta_guard_2026_07_18); 4-lens adversarial review + focused
  re-verify → SAFE-TO-DEPLOY. See memory `brandon_degraded_polygon_data_guard`.
- Require-both-sides / no one-sided entries on B+C (2026-07-16). Data showed one-sided
  entries (put_only-dominant) win 69-77% but carry NEGATIVE expectancy on B and C
  (naked-short fat tail), net -$14.3k (B) / -$3.8k (C) over 2026-07-01..07-16 — worse
  than full ICs. Set `one_sided_entries_enabled=false` on B+C. The credit-gate one-sided
  path (MKT-011/032/039/040) already skips when the flag is false; ADDED coverage for the
  two paths that bypassed it: (a) the Brandon GEX strike-adjuster SKIP (bots/hydra/brandon/
  strategy.py) now sets `entry.require_both_abort` instead of routing one-sided when the
  flag is off, and `_execute/_simulate_entry` return without placing; (b) `_initiate_entry`
  gains two guards (pre-dispatch for credit-gate/E6 one-sided, post-dispatch for the GEX
  abort) that funnel to a new `_skip_require_both_sides` clean-skip helper (recorded as a
  SKIP, not a failed retry). Fully config-reversible (flag→true restores prior behavior).
  Flag reads are getattr-defensive (default true). +6 tests (test_brandon_strategy_integration
  TestRequireBothSidesGuards + TestStrikeAdjusterLive). Also fixed a residual data bug:
  variant C 2026-07-06 two full_ic entries carried stale realized_pnl (-1489.54/-734.49 vs
  the correct +105.00/0.00; SPX never breached, peak cost-to-close $315) — a leftover of the
  07-06 stale-SPX settlement bug (daily/cumulative were corrected, entry rows were not).
  Corrected in C's backtesting.db (GCS-backed); every reliable day now reconciles
  SUM(realized_pnl)==gross_pnl. See memory `onesided_entry_negative_expectancy`.
- Data-integrity + dashboard-plumbing fixes (2026-07-14, from the 07-13 audit).
  (1) `_record_stop_to_db` treated a RESOLVED close-cost of 0.0 (a worthless close
  = full credit kept) as "missing" via a falsy-0 guard, booking the trigger-level
  placeholder -(stop-credit) into `trade_stops.net_pnl` instead of +credit
  (variant B's 07-13 E3 recorded -1500, not +500). Now only None (a fill never
  captured) falls back to the placeholder; the two stop callers map their unknown
  0.0 → None. RECORD-ONLY — realized_pnl / cumulative P&L were always correct
  (this is a reporting column). +4 tests (test_early_close_pnl_signs). (2) HOMER's
  Sheets→DB back-fill fabricated PHANTOM trade_entries/trade_stops rows in variant
  A's MAIN backtesting.db for slots A SKIPPED — the Sheets reflect the LIVE variant
  post-2026-06-02 pivot, and INSERT OR IGNORE can't dedup a skipped slot A never
  wrote. `db_manager` now drops any back-fill row whose (date,entry_number) is in
  the target DB's skipped_entries (no-op on the live variant's own DB). +5 tests
  (test_homer_skip_contamination). (3) Strategy E's SPY underlying isn't read via
  the index (sec_type=IND) path, so its vestigial IC daily_summaries had
  spx_open/high=0.0; E now backfills that row's OHLC from its own recorded SPY
  market_ticks (new read-only DataRecorder.get_spx_ohlc_for_date + an E-only
  `_record_daily_summary_to_db` override — strict no-op for A/B/C/D). +6 tests
  (test_e_daily_summary_ohlc). Companion dashboard fix (commit 4b3d6a0): History
  day-detail entries/stops scope to the picked variant via a shared reader_for()
  instead of always reading primary-C. Full suite: 1918 passed.
- Stale-SPX settlement guard (2026-07-07). A post-close RESTART can re-fetch a
  stale, non-zero current_price — variant C on 07-06 held 7420.22 (a PRIOR-day
  value, ~1.6% below the real 7537.86 recorded close). The daily-summary +
  Brandon-overlay settlement then booked against it → a phantom -$6,037 loss
  (the overlays all settled as total losses vs the wrong low SPX; the RECONCILE
  guard flagged the drift). _resolve_spx_close() only guarded the after-hours-
  decay-to-0 case, not a non-zero-but-stale value. Fix: it now cross-checks the
  clean on-disk recorded intraday close (market_ticks survives a restart) and,
  when live current_price diverges >1%, trusts the recorded close; the Brandon
  overlay settlement (log_daily_summary) routes through it instead of raw
  current_price. Operational: don't restart C/B while settlement is still
  pending. +5 tests (test_aud5_fixes).
- Brandon hedge-legs variant isolation (2026-07-07). ROOT of the 07-06 phantom:
  _brandon_resolve_hedge_state_path used _PROJECT_DATA_DIR (the SHARED base data/
  dir), so Brandon variants B and C both wrote data/brandon_hedge_legs.json and
  clobbered each other. On 07-06 variant C restarted and loaded variant B's 6
  overlays from that shared file (the date matched), settling them onto C's day
  total — the "no matching daily_state entry" E3/E4/E6/E7 orphans that, with the
  stale-SPX settle, produced C's phantom -$6,037. Fix: use the variant-aware
  DATA_DIR (data/variant_<id>/) so each Brandon variant is isolated (still safe
  pre-super() — DATA_DIR is an env-derived module constant). +2 tests
  (test_brandon_strategy_integration); full suite 1898 passed. Deploy: at EOD
  after B/C settle today's overlays, restart B/C (they start fresh under the new
  per-variant path) + delete the now-orphaned shared data/brandon_hedge_legs.json.
- MKT-047 PER-SIDE OTM-skip + calendar per-entry P&L booking (2026-07-06). (1) The
  EOD-flatten OTM-skip was PER-ENTRY all-or-nothing — it only skipped an entry when
  EVERY alive short was >= the cushion, so one at-risk side force-closed the whole
  entry including a far-OTM sibling side. On 2026-07-06 variant C's short calls were
  ~18pt OTM (< cushion) while the short puts were 72-77pt OTM: both entries flattened
  in full, buying the worthless puts back for a needless debit + close commission and
  giving back ~$215 of a ~$215.60 would-be day (booked $105 realized − $104.65 comm =
  $0.35 net). Fix: `_eod_flatten_can_skip_side(entry, side)` gates each side
  independently and `_close_entry_early(entry, skip_sides=...)` leaves the safe
  side(s) UNTOUCHED to ride to free worthless expiry, flattening only the at-risk
  side — the pre-expiry tail protection is preserved where it matters. The
  whole-entry `_eod_flatten_can_skip` fast-path is retained. Threshold default
  lowered 25 → 20pt to match the 84-day final-10-min max move (18.4pt). Shared by
  A/B/C (one strategy.py path). (2) Calendar per-entry attribution: `_dc_close_calendar`
  (CAL-STOP + CAL-EOD-CLOSE), `_dc_settle_entry` (D), and `_spy_dc_partial_close` +
  `_dc_settle_entry` (E) booked realized P&L straight to `daily_state.total_realized_pnl`,
  leaving `entry.realized_pnl` at 0.0 and tripping the settlement RECONCILE drift guard
  (2026-07-06 D: sum $0 != total −$340). All four now route through
  `_book_realized_pnl(entry=...)`; aggregate unchanged, per-entry populated (unblocks
  slot_edge on the calendars). +14 tests (per-side gate/exec/leg-exclusion + calendar
  per-entry); full suite 1888 passed.
- MKT-047 OTM-skip + dashboard EOD-flatten labeling (2026-06-25). (1) The EOD
  safety flatten now LEAVES a 0DTE entry whose every alive short is >= 25pt OTM
  (config eod_flatten.skip_otm_pts) to cash-settle worthless for FREE, instead of
  paying to buy it back in the un-closable window. Data-derived: over 84 days SPX
  never moved >= 20pt in the final 10 min (max 18.4), so a >= 25pt-OTM SPXW short
  (cash-settled, no assignment) has ~0% settlement risk while closing it burns the
  close cost + commission — 2026-06-25 variant C E#2 gave back ~$43 of a $210
  credit closing a 53pt-OTM put. A skipped entry stays fully monitored (the stop
  net is unchanged) and is booked solely by settlement, which books the rare ITM
  tail as a real loss (audited PASS). An entry with ANY alive short within the
  cushion is still fully closed; skip_otm_pts=0 restores the always-close behavior.
  (2) Dashboard: an EOD-flatten was mislabeled as "Expired"/a red stop dot (the
  early-close reuses *_side_expired); now rendered as a distinct "Flattened"
  status with stop markers/realized-P&L gated on early_closed, and the backend
  stamps close_reason="EOD_FLATTEN". DISPLAY-only. +12 tests (eod-flatten 26 incl.
  10 OTM-skip; dashboard); full suite 1847 passed.
- Hold-if-safe cushion 25 → 50pt (2026-06-23, Brandon B/C). Data-derived: 84
  trading days of SPX 1-min paths show a short held to expiry from the final hour
  is TOUCHED 26.5% of the time at a 25pt cushion but only ~4-5% at 50pt. Riding
  to expiry instead of taking the ~80% TP gains only ~20% of a thin credit
  (~$12/contract) against a near-max-loss stop on a breach, so it is +EV only
  below a ~3-7% reversal rate — making the old 25pt decisively −EV and 50pt the
  break-even threshold. Code default raised (B/C leave the knob unset); the
  time-window widening, a shadow logger, and VIX-scaling were all considered and
  rejected (see docs/HYDRA_HOLD_IF_SAFE_ANALYSIS.md). +1 regression-guard test.
- MKT-049 fail-CLOSED + POS-003 recent-close orphan suppression (2026-06-23).
  Two live-C fixes after a market-hours review. (1) MKT-049 take-profit gate
  SUPERSEDES its 2026-06-22 fail-OPEN behavior: it now FAILS CLOSED. The
  net-of-cost gate (brandon/strategy.py _brandon_real_close_capture) returns None
  ONLY when a SHORT leg (the cost driver) is unquoted/crossed; a worthless /
  unquoted / crossed LONG leg is priced as $0 recovery and the side is still
  computed from the short — so one dead long leg can't blind the gate to a
  still-wide short side. And when real_capture is None the gate now HOLDS the TP
  (protected by the GEX breach-exit + credit+buffer stop + expiry) instead of
  closing on the optimistic mid. Why: on 2026-06-23 C E#1/E#2 fired TPs logging
  ~88% MID capture but only ~46-50% REAL (E#2's call side closed at a −$30 loss)
  because a worthless long_call went unquoted near expiry → the old fail-OPEN let
  the mid TP through. The B/C-shared Brandon class means both variants get this.
  (2) POS-003 hourly reconciliation no longer false-CRITICALs on the bot's OWN
  just-closed legs while IBKR's positions feed lags them out: every successful
  real close records its conid (_note_recent_close in base_strategy's
  _close_position_with_retry chokepoint), and the orphan sweep
  (_recon_suppress_recent_closes) suppresses orphans at conids closed within
  RECON_CLOSE_SETTLE_GRACE_S (300s) — a close that PERSISTS past the grace (the
  close didn't take) is still surfaced. The settle-confirm window was also bumped
  30→60s. Dry-run variants never populate the recent-close set (the dry-run
  early-return precedes the hook) and never reconcile. 2026-06-23: a TP-closed
  leg lingered 83s, past the old 30s window → spurious CRITICAL + Telegram on C.
  +13 tests (test_mkt049_tp_net_of_cost.py 17, test_reconciliation_settle_delay.py
  +5); full suite 1817 passed.
- Calendar (D/E) dry-run EDGE reader + settle-commission fix (2026-06-23). Built
  the tool that answers the MVL-D audit's gating question ("V1 — edge sanity")
  from D/E's forward dry-run record alone, so the build-or-don't-build decision
  for MVL-D becomes data-gated instead of a guess: is a debit double calendar +
  20%-debit stop NON-NEGATIVE EV, NET of commission, over a meaningful window?
  New pure-stdlib module bots/hydra/dc_edge.py (+ thin CLI
  scripts/analyze_calendar_edge.py) reads a variant's isolated dc_calendar.db
  (dc_outcomes) and renders a verdict. Audit-hardened (2 independent adversarial
  passes): (1) TRANSFORM SEGMENTATION — transformed outcomes are excluded from
  the verdict (their dry-run P&L is a mid-pricing artifact that won't survive
  real fills, audit §0.3); detection keys on per-outcome transform_credit>0, NOT
  a join to dc_transformations (whose `date` is the transform day, not the entry
  day, and would mis-match a multi-day transform). (2) COMMISSION-NET — the
  verdict gates on realized_pnl − 2×close_commission (realized_pnl is booked
  gross; the round trip is 2× the recorded close side). (3) Student-t (not z) CI,
  gated on the usable return-series size, with a degenerate-sample guard + a
  non-independence caveat (overlapping multi-day trades). (4) "DB not found" is
  distinguished from "0 outcomes." Verdict tiers: INSUFFICIENT_DATA (<10
  trustworthy trades — TODAY's state: n=1) → PRELIMINARY_* (<30) → EDGE_POSITIVE
  / EDGE_NEGATIVE / INCONCLUSIVE / DEGENERATE_SAMPLE. The settle-path fix: D's +
  E's `_dc_settle_entry` leftover-close backstop now stamps entry.close_commission
  (4 legs, mirroring _dc_close_calendar) so that rare path records commission
  instead of $0 — otherwise the reader would over-state the edge on it. DRY-RUN
  ONLY (D/E remain dry-run-locked); recording-only change, no trading behavior
  altered. +30 tests (tests/test_dc_edge.py); full calendar/dc set 188 passed.
- One-sided dry-run mark fix (2026-06-23). Put-only / call-only DRY-RUN entries
  showed a deep-negative P&L even as SPX moved AWAY from the short (so they
  should have been profitable — the reported variant-B bug). Root cause:
  _simulate_put_spread_only / _simulate_call_spread_only never populated the leg
  conids, so the heartbeat couldn't fetch real quotes and fell back to
  _simulate_hydra_entry_prices — a moneyness-BLIND model whose units bug
  (credit/100 instead of credit/(70×contracts)) started the spread VALUE at ~7×
  the credit, i.e. an instant deep-negative P&L that then only time-decayed
  (nothing to do with SPX direction). Fix 1: the one-sided sims now populate the
  active side's conids + the REAL estimated credit (mirror _simulate_entry), so
  the heartbeat marks from real quotes exactly like a full IC. Fix 2: the
  fallback's initial leg prices now make the spread value start at the credit
  (not 7×) — for the one-sided AND the full-IC branch (the same units bug lived
  in `total_credit/200`; it surfaced as a ~−$1378 phantom on a full IC whose
  conids were dropped by a restart-recovery). Fix 3 (the proper one): the
  heartbeat now RE-RESOLVES missing leg conids from the persisted strikes
  (`_repopulate_dry_conids`), so a dry-run entry that came back conid-less after
  a restart marks from REAL quotes again instead of the crude fallback — the
  fallback is now only a genuine last resort. Fix 4 (the shared-account leak):
  the JOURNAL per-entry P&L (`_get_broker_pnl_for_entry`) summed BROKER positions
  whose conid matched the entry's legs — but a dry-run bot holds NO real
  positions; the SHARED IBKR account carries the LIVE variant's (C's) positions.
  Once Fix 3 re-resolved B's conids to strikes overlapping C's, B's journal P&L
  picked up C's real LOSING positions (Entry #3 read −$1452 against a $0 spread
  value). Dry-run now returns the SIMULATED mark (`entry.unrealized_pnl`) and
  never touches the shared account; live (C) keeps the real broker lookup.
  Verified live post-deploy: B's four entries read +$125 / +$450 / +$400 / +$125,
  each satisfying P&L = credit − (call_SV + put_SV). DRY-RUN ONLY — variant C
  (live) places real orders with real conids and was never affected; the bug only
  polluted B's dry-run head-to-head display. Tests:
  tests/test_one_sided_dryrun_mark.py (12).
- Backlog polish batch (2026-06-22). (item 2) CalendarStrategyBase now logs a
  neutral [CAL-*] prefix instead of [DCTM-*] — the base runs for BOTH D and E, so
  the DCTM (DC Time Machine = D) tag mis-attributed E's calendar plumbing to D;
  D's own double_calendar_strategy.py keeps its legitimate [DCTM-*] tags, nothing
  parses the tags. (item 6) Per-command Telegram variant selectors: /status,
  /snapshot and /stops accept an optional variant token (e.g. `/status c`) and
  render that NON-primary variant from its own state file via one unified view
  (reuses _load_variant_state + _build_variant_summary); D/E point at /calendars,
  A falls through to the full view. The dashboard-side items from the same review
  (per-strategy History/Analytics, ConfigDelta baseline) and the decision to keep
  the non-primary WebSocket on polling are tracked in docs/NEXT_STEPS.md §5.
  Tests: tests/test_telegram_variant_selector.py (10).
- MKT-049 net-of-cost take-profit gate (Brandon, 2026-06-22). The exit-side
  mirror of MKT-048. Brandon's take-profit fires on the MID mark
  (entry.*_spread_value), but a thin 0DTE credit spread CLOSES at
  short_ask − long_bid, which can be many times the mid. On 2026-06-22 variant-C
  E#2 the mid said "SV $17.50 → 87.5% captured", but the real close cost was
  $105 (25% captured); after commission the $140 credit netted only +$2.80 — the
  TP gave back ~75% to slippage it never saw, when holding the comfortably-OTM
  put to expiry would have kept ~$140. Fix: _brandon_real_close_capture recomputes
  the REAL net capture from live bid/ask (buy the short at ask, sell the long at
  bid) minus close commission, and _brandon_check_take_profit DEFERS the close
  when it's below brandon_tp_min_net_capture (default = the TP threshold, 0.80) —
  the short then rides to expiry (100%, no close cost), still backstopped by the
  GEX breach-exit + credit-buffer stop. FAIL-OPEN: a missing / crossed quote (or
  any data error) returns None → falls back to the mid decision, so a flaky quote
  never blocks a legitimate close. Gated by brandon_tp_net_of_cost_gate_enabled
  (default true). Tests: tests/test_mkt049_tp_net_of_cost.py (13).
- MKT-048 credit-gate fillability veto (2026-06-22). The 2026-06-22 variant-C
  Entry#1 failed all 3 retries at leg 3 ("Short Call order failed", a HIGH
  entry-window watchdog alert) while variant B "worked" — but only because B is
  dry_run_shadow (simulated fills never test fillability). Root cause: MKT-011
  decides side viability on MID prices, yet an IC side fills with the short at
  its BID and the protective long at ~its MID (its buy-limit starts at mid), so
  a side can clear the mid threshold while its fillable credit
  (short_bid − long_mid) is a debit. The placement net-credit floor
  (_sell_credit_floor_price) then correctly refuses to leg into a debit — but
  only AFTER buying the protective long, so C bled the longs across 3 retries
  and ended put-only anyway. Fix: _estimate_entry_credit_ib now stashes each
  side's per-share fillable credit on the entry (in the quote read it already
  does — no extra IBKR calls), and _check_credit_gate vetoes a still-viable but
  unfillable side UP FRONT so the existing one-sided routing books it cleanly
  (put-only / call-only / skip) with zero retries and no false alarm. FAIL-OPEN
  (vetoes only on a debit the data CONFIRMS; a missing/crossed quote never
  vetoes), gated by mkt011_fillability_gate_enabled (default true). Hardened by
  an independent adversarial review: predict the long cost with its MID not its
  ASK (long fills ≤ mid, so ASK over-vetoed fillable spreads — F1); _sane_bid
  drops crossed books so a nonsense quote can't veto (F2); the per-share stash
  is penny-rounded so a float-subtraction artefact can't trip `< floor` (F3);
  and a tightened-put call-only retry re-checks fillability before committing
  to a full IC (F4). Correct for A/B/C — only ever triggers on a side that
  would have failed at leg 3/4 anyway. Tests:
  tests/test_mkt048_fillability_gate.py (17).
- E Friday-only expiries — the ACTUAL root cause of E never entering (2026-06-18).
  A live broker probe (post strike-snap) showed E STILL skipped: get_option_chain
  returns a generic, non-expiry-validated strike list for ANY weekday, so the old
  prefer_friday=False picked an UNLISTED Monday/Wednesday short (e.g. 07-20) whose
  conids never resolve (only Friday/monthly SPY expiries exist at 30+ DTE). Fix:
  _pick_expiries filters candidates to Fridays (weekday==FRIDAY; the monthly 3rd
  Friday is included) + prefer_friday=True, so both legs resolve. The strike-snap
  below is kept as a secondary guard for monthly($5)-vs-weekly($1) grid mismatches.
  Lesson (again): a LIVE entry-path probe is mandatory — unit tests with mocked
  chains can't see that get_option_chain lists strikes the conid lookup won't qualify.
- E strike-snap to the short∩long grid + shared-SPX dashboard chart (2026-06-18).
  (1) Strategy E never entered because it rounded the ±EM target to a fixed $1 grid
  then required that exact strike on BOTH expiries — but SPY monthlies use a $5
  far-OTM grid vs the weeklies' $1, so it was unlisted on one leg and skipped every
  day. Fix: new CalendarStrategyBase._dc_strikes_for_expiry lists each expiry's
  strikes; E._calculate_strikes now snaps each EM target to the NEAREST strike in
  the short∩long INTERSECTION (a listed-grid strike near ±EM beats a perfect-EM
  strike that doesn't exist). (2) Per-strategy SPX candle charts were sparse/dotted
  (esp. on no-trade days) because they read each variant's THROTTLED DB (only A
  derives market_ohlc_1min; B/C ticks are api_pacing-thinned). Fix: the dashboard
  snapshot now reads SPX bars from the SHARED main market-data DB (SPX is the same
  index for all), so every view gets the dense series; entry markers stay
  per-strategy. 4 E-strike tests + 2 snapshot-mirror tests updated; suite 1726.
- MKT-047 gate — never EOD-flatten the multi-day calendars (2026-06-18). MKT-047
  (the 0DTE expiry-window EOD flatten) is inherited by the calendar variants D/E
  via the shared `_handle_monitoring`, and on 06-18 it WRONGLY force-closed D's
  multi-day calendar at 15:50 ($-9.20) and left its sidecar stale. On a day D
  transforms, it would flatten the risk-free IC the same afternoon and destroy the
  multi-day hold. Fix: `_check_eod_flatten` returns None when
  `requires_protective_wings` is False (the calendars set it False; the 0DTE ICs
  keep it True) — D/E manage their own EOD via `_dc_manage_calendar`. 1 new test
  (test_eod_flatten_safety.py::test_calendar_strategy_never_flattens); suite 1724.
- Calendar dry-run REALISM — spread-crossing fill model for D + E (2026-06-17).
  The calendar sim priced EVERY simulated fill at the bid/ask MID (entry debit,
  transform credit, mark-to-market, liquidation), which made D's transform look
  risk-free far cheaper + faster than crossing 4–6 real spreads allows (the
  "+$845 locked in 47 min" artifact). New CalendarStrategyBase._dc_fill_price
  crosses the spread — BUY toward ask, SELL toward bid — scaled by
  config strategy.dry_run_fill_model.aggressiveness (default 1.0 = full touch,
  the honest worst case for a marketable order; 0.0 = old mid; + an optional
  extra_slippage_per_leg). Applied at: entry debit (_dc_simulate_entry, longs@ask
  / shorts@bid → HIGHER debit), the live mark + every value-driven decision
  (_dc_refresh_marks now marks at the LIQUIDATION fill — longs@bid / shorts@ask →
  honest unrealized_pnl, profit-take ladder, %-stop, transform trigger, and the
  daily close P&L), and D's transform credit (_dc_attempt_transform sells longs@bid
  / buys wings@ask → LOWER credit, so the risk-free gate is honest and can now
  DEFER when the spread eats the cushion). Covers D AND E (shared base). 11 new
  tests (tests/test_calendar_fill_model.py); suite 1723 passed/15 skipped. Note:
  E still can't ENTER until its EM-strike-on-both-expiries selection is fixed.
- IBKR-audit #5b — settlement SPX fallback so an ITM-settled short isn't mis-booked
  as worthless on a post-close restart (2026-06-17). Sibling bug to MKT-047: after C's
  stop-close FAILED (leaving the ITM put unbooked), a post-close RESTART ran settlement
  before the live SPX snapshot warmed up → _settlement_spx_level returned None →
  _settlement_booked_pnl assumed worthless → the ~$3.1k max-loss put was booked as a
  +$336.70 PROFIT (dashboard showed C as a winner). Fix: (1) persist last_spx_price in
  the state file + restore it into self.spx_price on recovery; (2) _settlement_spx_level
  now falls back to the last-known SPX (self.spx_price / current_price) BEFORE assuming
  worthless — only assumes worthless with no reference at all. Latent for every live IC
  (A/B unaffected today: A booked via stops on OTM-ending puts, B via dry-run stops; only
  C, the live broker, hit the stop-close-fail + restart combo). 9 new tests
  (tests/test_settlement_itm_spx_fallback.py); suite 1712 passed/15 skipped.
- MKT-047 — EOD safety flatten + near-expiry MARKET escalation (2026-06-17).
  Trading-safety fix for all 0DTE IC variants (A/B/C). Root cause: on the 06-17
  FOMC selloff, variant C's E#1 put breached its credit+buffer stop at 15:57 but
  EMERGENCY-001's marketable-limit closes "did not fill" and the 0DTE options
  then expired ("Order is already expired" ×5) → full put-spread max loss (~$3.1k).
  Two coupled fixes: (1) _check_eod_flatten/_execute_eod_flatten force-close every
  open 0DTE short at a cutoff (default 15:50 ET, 15:40 on FOMC announcement days)
  BEFORE the un-closable final-minutes window — a SAFETY exit, not profit-gated
  like MKT-018, reusing the MKT-018 leg-closer (books real P&L, B2 naked-short
  guard, Fix #81 worthless-long skip); idempotent per day; does NOT force
  DAILY_COMPLETE so a failed leg falls back to normal monitoring/expiry. (2)
  base_strategy._place_marketable_close escalates straight to a true MARKET order
  when within eod_flatten_market_minutes (default 6) of the actual close (handles
  early-close days via get_market_close_time) — a crossing limit chases-and-misses
  a fast tape near expiry. Config: strategy.eod_flatten {enabled(true), time_et,
  time_fomc_et, market_order_minutes}. Defaults ON for A/B/C; D/E (calendars)
  unaffected (no 0DTE expiry, getattr default 0 → no escalation). 17 new tests
  (tests/test_eod_flatten_safety.py); full suite 1703 passed/15 skipped.
- Strategy D — live mark for TRANSFORMED positions (2026-06-17). Observability-only;
  A/B/C byte-unchanged, no trading-decision change. A transformed (risk-free, held-to-
  expiry) calendar was never re-marked — _check_stop_losses only managed CALENDAR-phase
  entries — so its MTM (CalendarEntry.unrealized_pnl) stayed pinned at the transform-time
  leg prices (e.g. frozen at +$310 for 44+ min while SPX moved). Now _check_stop_losses
  refreshes the legs of TRANSFORMED entries each tick (no management action) and persists
  the sidecar, so the heartbeat + Telegram /calendars + dashboard DC card show a LIVE mark
  converging toward the locked floor (transform_credit − net_debit). Sidecar now carries
  unrealized_pnl + pnl_pct (output-only; deserialize ignores them); both readers
  (bots.hydra.dc_status + dashboard dc_reader) expose them; the DC card renders a "Live MTM"
  row. Costs 4 quote reads + 1 small sidecar write per tick while a transformed calendar is
  held (D's api_pacing_multiplier governs cadence). E unaffected (E never transforms).
- Strategy E (SPY double calendar) + strategy-grouping/naming redesign (2026-06-16).
  All dry-run / additive — A/B/C/D byte-unchanged. Feature branch.
  - New strategy E: SpyDoubleCalendarStrategy (registry "spy_double_calendar", "SPY Double
    Calendar"), a MANAGED SPY double calendar (net-debit call calendar above spot + put
    calendar below), expected-move strikes, low-IV entry gate (VIX proxy), laddered
    profit-taking, NO hard stop, never held to expiry. Dry-run-LOCKED. Sibling of D via a
    new shared base CalendarStrategyBase (D's calendar plumbing lifted verbatim — D stays
    byte-identical; its 135 tests pass with zero edits). Go-live gates (in the class
    docstring): SPY American early-assignment/dividend handling; multi-contract ladder
    net_debit scaling; true IV-rank gate; the shared-account coexistence MUST-FIXes.
  - Strategy taxonomy (shared/strategy_taxonomy.py): single source of truth keyed by the
    unchanged variant letter → display_name + comparability group (ic_0dte credit {a,b,c}
    / calendar_multiday debit {d,e}). main.py banner is taxonomy-driven and FAIL-STOPS if
    the runtime-resolved strategy class disagrees with the table. The alert-wire bot_name,
    the anti-spam fingerprint, and HOMER's Sheets anchors stay FROZEN.
  - Comms: alerts/Telegram/email show display names + group labels (additive payload
    fields; Cloud Function renders with bot_name fallback); /compare is group-scoped (bare
    = the 0DTE-IC group; /compare calendars = the calendar group via a calendar-native,
    no-IC-field renderer); /help regrouped by group; poller stays variant-A-only.
  - Dashboard (read-only): group-aware /api/strategies API + a debit-native DCDBReader
    (no IC-field leakage); a main-page strategy picker (header re-binds to the selection,
    no cross-strategy toasts), group comparison tabs (credit IC and debit calendar never
    share a P&L axis), and EOD auto-update (cumulative + end-of-day cards refresh at close,
    no manual reload). Full suite 1680 passed / 15 skipped.
- Strategy D hardening + dashboard put-only/metrics fixes (2026-06-16). D is dry-run
  (no real money). Triggered by C's GEX-routed put-only day + D's premature stop.
  Strategy D (double_calendar_strategy / DoubleCalendarStrategy), bot-side:
  - Premature-stop fix: _dc_close_calendar no longer RE-refreshes marks (it booked a
    different value than the noisy tick that triggered the close — a -20% trigger
    booked at -6.3%); the 20%-debit stop now requires the breach to PERSIST
    dc_stop_confirm_seconds (default 20s) before closing, clearing on recovery
    (MKT-046 analogue). Optional real-time quote gate (dc_require_realtime_quotes,
    default OFF — the persistence window is the primary defense).
  - Calendar-native observability (the inherited IC heartbeat showed 'Credit $0 /
    -469% cushion / SV ignoring the debit'): get_detailed_position_status override
    (phase, Kc/Kp, both expiries, debit, value, P&L %-of-debit);
    _calculate_capital_deployed override (sum of OPEN net_debit, was the $500 wing
    notional < the $1035 debit); _calculate_max_loss_with_stops/_catastrophic
    overrides (stop_pct×debit / full debit, not IC stop math).
  - Lifecycle/BP: concurrent-calendar cap (dc_max_concurrent, default 1) + per-
    variant BP budget (dc_max_deployed_debit, default $5000 — MUST-FIX #3, caps D's
    footprint on the shared account); calendar-aware get_monitoring_mode (vigilant
    near the stop/transform triggers and during a stop-confirm, vs the inherited
    always-normal ~12.5s). Multi-day realized-P&L was already correct (cost basis on
    the carried entry; realized booked at settlement) — the stale TODO was corrected
    to document it. Tested 15/15.
  Dashboard (read-only): EntryCard shows strikes for put-only/call-only entries (the
  short_call_strike>0 gate hid them); PerformanceMetrics gates annualized ratios
  behind >=20 trading days (a tiny sample made Sharpe=111 and Sortino/Calmar/PF/WL=INF);
  PositionHeatmap axis includes the live SPX (far-OTM put-only had spot off-chart).
  NOTE: C's tiny put-only credit on 06-16 ($70 vs $455 on 06-15) is NOT a bug — the
  GEX strike-adjuster skipped the call side (call short within 25pt of a negative-GEX
  accel-zone peak at 7565) → put-only; 06-15 had no accel wall near the call → full
  ICs. Side effect: put-only credit barely clears commission (~$16-18) — a strategy-
  tuning concern (consider a min-credit floor), not an error.
- Variant-C TP / reconciliation / alert hardening + dashboard observability (2026-06-15).
  Bot-side behavior changes (live on A/B/C after this restart):
  (1) Variant-aware alerts — AlertService bot_name is now HYDRA / HYDRA_B / HYDRA_C
      (was a generic "HYDRA" for all three), so every email/Telegram alert says WHICH
      variant fired and each variant gets its own dedup namespace (base_strategy reads
      the HYDRA_VARIANT_ID suffix). Cloud Function uses bot_name only as a label, so
      delivery is unaffected.
  (2) DataRecorder schema v11 — trade_stops gains exit_reason (stop_loss / take_profit /
      gex_breach / early_close); HydraStrategy._record_stop_to_db threads it (Brandon
      TP/breach tagged from close_reason). Additive + nullable migration. The dashboard
      Stops/Survival analytics now exclude profitable Brandon take-profit exits from
      "stops" (exit_reason, with a net_pnl<0 fallback for pre-v11 rows).
  (3) POS-003 reconciliation confirm-before-alarm — IBKR's positions endpoint lags fills
      ~20-40s, so a reconciliation racing a just-executed close read STALE quantities and
      fired a false CRITICAL "orphan" + HIGH "mismatch" (2026-06-15 variant C, 25s after
      E#2's TP). The FIRST detection now schedules a 30s settle re-check (non-blocking,
      _recon_recheck_at) and only alerts/acts on what persists — also stops
      _handle_position_discrepancies from marking a live leg stopped off a stale qty=0.
      Merge attribution was already correct (_expected_position_quantities sums per conid),
      so same-strike multi-entry positions reconcile by net quantity.
  (4) Brandon take-profit — worthless-leg fix + near-expiry hold-if-safe. The old guard
      skipped TP whenever a side's spread_value==0 (assumed "stale quote"); a genuinely
      worthless leg is also $0, so a worthless-leg IC could NEVER take profit (C E#1's
      7450 put rode to expiry instead). Now a $0 is trusted when the short is >=
      worthless_otm_pts OTM (default 20); and in the final hold_to_expiry_minutes
      (default 60) a comfortably-OTM IC (every live short >= hold_safe_cushion_pts,
      default 25) is held to expiry (keeps 100%, zero close cost) over an 80% TP that
      pays slippage + commission — the credit+buffer stop still backstops a reversal.
      Knobs under strategy.brandon.take_profit; pure helpers _tp_value_trustworthy /
      _tp_hold_to_expiry, tested.
  Read-only dashboard (no bot behavior): comparison-page per-side stop visibility +
  "cost"/"cushion" relabel + SIM vs PAPER-$ badge + distance-to-stop + per-contract
  leaderboard; main/history/analytics correctness (conditional PUT/CALL-ONLY badge,
  one-sided strikes, Brandon TP no longer shown as a red loss, cumulative-P&L color);
  chart-tick accessibility contrast/size.
- Strategy D — strike-selection latency + both-expiry SHOWSTOPPER fix (2026-06-15,
  dry-run-only, A/B/C byte-identical): a LIVE entry-path exercise on the VM broker
  (read-only, market hours — the audit that code review + unit tests could not do)
  found D's real entry took ~4 MINUTES and then SKIPPED anyway. Root causes: (1)
  _dc_delta_target_strike scanned greeks for up to ~40 COLD conids/side (each
  snapshot warmup ~2-4s) ≈ 95s/side; (2) _dc_pick_expiries' day-granular listed-
  filter added ~50s of per-candidate broker calls; (3) it picked the ~Δ strike on
  the SHORT expiry without checking the LONG lists it, so the long leg failed to
  resolve and the whole entry was discarded. A ~4-min broker burst would also
  saturate the ONE shared calypso-broker session and add latency to LIVE C. FIX
  (bounded delta-scan, user-chosen): _dc_pick_expiries is now PURE/fast (returns
  (short, [long candidates]) — no broker calls). _calculate_strikes centers a small
  strike window on the VIX-expected-move estimate (em_1sd × delta_otm_fraction ≈ 35Δ
  OTM distance), fetches each expiry's chain ONCE (one _read_option_chain per expiry
  returns both call+put maps over a combined window) and hands the maps to
  _dc_pick_delta_strike, which SEEDS at the both-expiry strike nearest the estimate
  and STEP-SEARCHES toward target Δ — |delta| is monotonic in OTM distance, so it
  reads ~1-4 cold greeks/side (capped at delta_max_reads, default 6) instead of the
  ~40-cold-scan (~95s/side) or the first bounded pass that still read 10/side (~67s).
  _calculate_strikes iterates the long candidates so a thin long expiry falls back to
  the next instead of skipping. The both-expiry intersection (short_map ∩ long_map)
  is the real gap-day guard (a strike unlisted on the long is structurally excluded),
  making the prior month-granular/ATM-only filter unnecessary (removed). New config
  knobs: delta_otm_fraction (0.40), delta_window (8), delta_max_reads (6). Expected
  broker work per long candidate: 2 chain reads + ~1-4 cold greeks/side (down from
  ~4 chain + ~10-40 greeks). Tests rewritten for the new signatures (seeded step-
  search, both-expiry intersection, long-candidate fallback); full suite 1553 passed.
  D remains dry-run-LOCKED + STOPPED/undeployed pending the live VM entry-path re-test
  (must confirm seconds-not-minutes + all 4 legs resolve + net_debit>0). Lesson: a
  live entry-path exercise is mandatory before trusting D — latency + real strike/
  expiry listing can't be seen statically.
- Strategy D — post-audit re-review fixes (2026-06-15, dry-run-only, A/B/C
  byte-identical): a 14-agent independently-verified re-review of the 3 post-audit
  commits found 0 critical / 0 high / 2 medium / 8 low (deduped to 3 real issues).
  Fixed: (MEDIUM) the expiry-listed filter was a NO-OP — get_option_chain is
  MONTH-granular (JUN26 covers all June expiries) so a gap weekday (Jun 29) still
  looked listed; _dc_expiry_is_listed is now DAY-granular (resolves one ATM conid
  at the exact expiry via _get_option_uic → qualify_option_strikes' maturityDate
  filter, the same path the legs resolve through), so gap days are genuinely
  excluded (the misleading get_option_chain-mock test was rewritten). (LOW)
  _dc_close_calendar now calls _save_state_to_disk (crash-window guard) so a stop/
  EOD close is persisted immediately — a crash before the next heartbeat can no
  longer re-adopt a CLOSED calendar as open from a stale sidecar (mirrors
  _dc_settle_due / _initiate_entry). (LOW) refreshed stale 'backtesting.db'
  docstrings (dc_recorder, dc_reader) + clarified that variant_d_backtesting_db is
  the market-tick DB while the calendar tables live in dc_calendar.db. The
  prior fail-safe (a gap-day pick already failing cleanly at leg resolution) meant
  none of these were trading-correctness or A/B/C risks. +1 test, full suite 1549.
- Strategy D — close the 3 deferred-LOW review findings (2026-06-15, dry-run-only,
  A/B/C byte-identical): (1) get_daily_summary OVERRIDDEN in D to zero the
  IC-credit-vertical breakdown (expired_credits/stop_loss_debits) and report
  realized P&L from total_realized_pnl — a settled CalendarEntry's transform-time
  call/put_spread_credit can no longer surface as a bogus expired-credit. (2)
  _dc_settlement_spx now uses HYDRA's _resolve_spx_close (current_price, else the
  day's last recorded SPX tick) so a LATE settlement doesn't mark against a
  post-close current_price decayed to 0 (still the recorded close, not the
  official SPXW SOQ — a documented dry-run fidelity limit). (3) D's calendar DB
  tables moved to their OWN file (data/variant_d/dc_calendar.db), separate from
  the shared backtesting.db the base DataRecorder uses — eliminates the
  two-connections-on-one-file concern entirely (readers/Telegram/dashboard
  repointed). +3 tests; full suite 1549 passed. D still dry-run-LOCKED, undeployed.
- Strategy D — live two-expiry probe + expiry-gap fix (2026-06-15, market-hours
  VM probe): the gating market-hours check (two simultaneous SPXW expirations via
  the live calypso-broker session, read-only — no deploy, no A/B/C restart)
  CONFIRMED the capability: both a Fri 11-DTE short and a Tue +4 long return full
  chains (714 strikes), conids, quotes, and delta/vega/theta, with the long leg
  correctly dearer. TWO findings: (1) IBKR's snapshot returns delta/gamma/vega/
  theta but NOT implied_vol (field 7633) for SPXW even after warmup [WRONG — SEE
  THE 2026-09-10 ENTRY: IBKR DOES return 7633; our own parser was discarding it,
  because IBKR percent-suffixes it as a string and `float('11.8%')` raised into a
  swallowed except. Not a feed limitation.] — D's CRITICAL
  path (delta-target strikes, mid-based debit, credit-gated transform) does NOT
  use IV, only the informational _dc_front_back_iv signal does (and it already
  degrades to 'no signal'), so D operates fully; the term-structure signal is just
  unobservable on this feed (the offline backtest with real IV is the edge gate).
  (2) BUG FIXED: SPXW has expiry GAPS (Jun 29 is a weekday but NOT a listed
  expiry; Jun 30 is) — generate_candidate_expiries assumed every weekday is
  listed, so D could pick a non-existent long and fail to resolve. _dc_pick_expiries
  now filters generated candidates to ACTUALLY-listed chains (_dc_expiry_is_listed
  via a cheap get_option_chain check) before selecting, so D skips gap days. +1
  test; full suite 1546 passed. D still dry-run-LOCKED, undeployed.
- Strategy D — adversarial-review fixes (2026-06-14, dry-run-only, A/B/C
  byte-identical): a 26-agent independently-verified review of the full Phases 0-7
  build found 0 critical / 2 high / 1 medium / 14 low (all D-internal or dry-run-
  fidelity; A/B/C confirmed untouched). Fixed: (HIGH) sidecar clobber on startup —
  _dc_save_sidecar is now guarded by a _dc_loaded flag (set before super().__init__)
  so the base recovery/reset can't overwrite the real sidecar with an empty list
  before _dc_load_sidecar reads it; (HIGH) _reset_for_new_day duplicated carried
  calendars when the base reset early-returns (broker outage/STATE-004) — now
  identity-deduped; (MEDIUM) _dc_simulate_entry rejects a net-credit/zero
  "calendar" (inverted term structure) instead of opening an unmanaged position;
  (LOW) wing_width stamped at OPEN (fixes spread_width/capital_deployed=0 in the
  CALENDAR phase); (LOW) _dc_refresh_marks returns freshness and _dc_manage_calendar
  acts on transform/stop ONLY when all leg marks are fresh this tick (EOD close
  stays time-based); (LOW) leg conids nulled on close/settle (no spurious base
  reconcile pass); (LOW) settlement persists base state + sidecar (not just
  sidecar); (LOW) pick_calendar_expiries backtracks when the preferred Friday
  short has no long in the gap; (LOW) dc_status opens the DB read-only (matches the
  dashboard reader); (LOW) refreshed stale "SCAFFOLD/STUBBED" docstrings + config
  comments. DEFERRED (documented, contained): the IC-credit-vertical daily-summary
  leak (LOW — every D output sink is disabled, fix before enabling D sheets/
  alerts), settlement marking against the intraday SPX vs the official PM/SOQ
  close (dry-run fidelity), and two DataRecorder connections on one DB (fine under
  WAL, single-threaded). The Telegram-poller-gated-to-A change is INTENDED (it
  fixes the live multi-poller race), not a regression. +5 tests; full suite 1545.
- Strategy D Phase 7 — D-native Telegram + dashboard observability (2026-06-14,
  dry-run-only, completes the dry-run build): D is surfaced through its OWN view,
  NOT folded into the 0DTE iron-condor /compare or dashboard _VARIANT_IDS
  (credit/Sharpe head-to-head is apples-to-oranges for a multi-day net-DEBIT
  calendar — the Phase-0 exclusions stay, by design). (1) bots/hydra/dc_status.py
  (pure): reads D's sidecar (open calendars) + dc_outcomes and renders them;
  build_telegram_calendars (HydraStrategy) + a new /calendars Telegram command
  (variant A's poller renders D cross-variant — only A polls per Phase 0).
  (2) Dashboard: dashboard/backend/services/dc_reader.py (dashboard-owned pure
  reader, no bot import) + GET /api/dc/status (routers/dc.py) returning D's open
  calendars + outcomes + summary; registered in dashboard main. A React DC panel
  consuming /api/dc/status is the remaining UI polish (needs a frontend build +
  browser to verify — not doable offline). +10 tests; full suite 1540 passed.
  This completes the dry-run build (Phases 0-7). REMAINING before any go-live
  consideration: run _dc_probe_two_expiry_data on the VM (live non-0DTE
  entitlement/warmup, the one offline-unverifiable assumption) and, ideally, an
  offline historical backtest go/no-go. D dry-run-LOCKED, undeployed.
- Strategy D Phase 6 — calendar DB schema (2026-06-14, dry-run-only, shared
  DataRecorder UNTOUCHED, A/B/C byte-identical): D records its trades truthfully
  in its OWN isolated DB (data/variant_d/backtesting.db). New bots/hydra/
  dc_recorder.py:DCDataRecorder owns calendar-shaped tables — dc_calendar_entries
  (debit, 2 expiries, DTEs, conids), dc_transformations (transform_credit,
  is_risk_free, wing strikes), dc_outcomes (terminal_state + realized_pnl with
  BOTH entry_date and close_date so P&L attributes to the entry date), and
  dc_calendar_snapshots — all CREATE IF NOT EXISTS with their own dc_schema_info,
  so NO shared SCHEMA_VERSION bump (A/B/C DBs unmigrated). The shared DataRecorder
  is left exactly as-is. Wired into D: record_calendar_entry in _initiate_entry,
  record_transformation on a fired transformer, record_outcome on stop/EOD/
  settlement; and _record_heartbeat_to_db is OVERRIDDEN to write the generic
  market tick + dc_calendar_snapshots instead of the IC-shaped spread_snapshots
  (call/put_spread_value in IC-named columns would mis-describe a debit calendar).
  All writes fire-and-forget (never block trading); a bad DB path degrades to a
  no-op. +6 tests; full suite 1530 passed. STILL: Telegram/dashboard Phase 7; sim
  fidelity rests on live two-expiry mids (run _dc_probe_two_expiry_data on the
  VM). D dry-run-LOCKED, undeployed.
- Strategy D Phase 5 — multi-day persistence + per-expiry settlement (2026-06-14,
  dry-run-only, ZERO base edits, A/B/C byte-identical): D survives restarts and
  books P&L on the right date. Persistence is a SIDECAR (data/variant_d/
  dc_open_trades.json — the Brandon-hedge precedent) so the fix-scarred 0DTE base
  save/load is NOT touched: _save_state_to_disk calls super() (base file
  unchanged) then writes the sidecar with the multi-day fields the fixed IC
  schema can't hold (dc_phase, per-leg expiry, net_debit, transform_credit,
  wing_width, is_risk_free, flags); _recover_positions_from_saxo calls super()
  (base today-only recovery) then _dc_load_sidecar re-adopts open calendars —
  including ones opened on a PRIOR day, which the base date!=today guard drops —
  replacing any base-loaded IC-shaped version by strategy_id. Settlement:
  check_after_hours_settlement now calls _dc_settle_due — any position whose SHORT
  expiry has arrived settles at the SPX close: a TRANSFORMED IC books
  transform_credit - net_debit - IC-intrinsic (each side capped at the wing; >= 0
  when the risk-free gate held), a leftover CALENDAR liquidates at mark; both mark
  CLOSED + side-expired so active_entries drops them. +8 tests (serialize/load
  round-trip, dedup, CLOSED-exclusion, OTM/ITM settlement, settle-due past/future/
  spx-defer). Full suite 1524 passed. STILL: DB Phase 6, Telegram/dashboard Phase
  7; sim fidelity rests on live two-expiry mids (run _dc_probe_two_expiry_data on
  the VM). D dry-run-LOCKED, undeployed.
- Strategy D Phase 4 — transformer + risk controls (2026-06-14, dry-run-only, NO
  running-bot behavior change while undeployed): _check_stop_losses is now real —
  the DC Time Machine's defining mechanic. Per open calendar each tick
  (_dc_manage_calendar, priority order): (1) at >= dc_profit_trigger_pct profit,
  attempt the TRANSFORMER (_dc_attempt_transform) — sell the 2 back-dated longs +
  buy wings at Kc+wing / Kp-wing on the SHORT expiry, and FIRE ONLY IF the
  realized transform credit >= net_debit + wing_width*100*contracts (structurally
  risk-free); on fire the long legs become the wings (calendar -> same-expiry
  iron condor), dc_phase -> TRANSFORMED, is_risk_free set, [DCTM-TRANSFORM] +
  [DCTM-RISKFREE] logged; if the gate fails it HOLDS (no non-risk-free transform).
  (2) else at <= -dc_pre_transform_stop_pct (default 20% of debit) -> hard close
  ([DCTM-STOP]). (3) else past the EOD cutoff (dc_eod_cutoff_et, default 15:55) ->
  EOD-day-1 close ([DCTM-EOD-CLOSE]). A closed calendar books realized P&L from
  the mark, marks CLOSED, and sets side-done flags so active_entries drops it; a
  TRANSFORMED position holds to expiry (settled in Phase 5). +9 tests; full suite
  1516 passed. STILL: cross-restart persistence Phase 5, DB Phase 6, Telegram/
  dashboard Phase 7; sim fidelity rests on live two-expiry mids (offline-
  unverified — run _dc_probe_two_expiry_data on the VM). D dry-run-LOCKED, undeployed.
- Strategy D Phase 3 — entry + dry-run simulation (2026-06-14, dry-run-only, NO
  running-bot behavior change while undeployed): D's actual entry path. (1)
  _dc_delta_target_strike — scans on-grid OTM strikes outward from spot, reading
  per-strike delta from the broker greeks, and picks the strike closest to
  dc_target_delta within dc_delta_band (the 30-40delta short selection). (2)
  _calculate_strikes — picks the two expiries + the call/put short strikes and
  stamps them on a CalendarEntry (short+long of a side share the STRIKE, differ
  in EXPIRY). (3) _dc_simulate_entry — opens the net-DEBIT double calendar from
  REAL mids (no broker order; net_debit = buy-longs - sell-shorts; synthetic DRY
  ids + per-leg fills). (4) _initiate_entry — orchestrates gates -> strikes ->
  simulate -> book (debit, 4-leg commission, state save). (5)
  _min_buying_power_per_unit overridden to a debit-based floor
  (min_buying_power_per_calendar, default $2000/contract) since a calendar's
  defined risk is the debit, not the IC floor. D stays dry-run-LOCKED — no real
  order ever reaches the broker. +12 tests; full suite 1507 passed. KNOWN GAPS
  (by design): _check_stop_losses is still a Phase-4 stub (an opened calendar
  HOLDS with no transformer/stop/EOD-close yet); DB recording is Phase 6;
  cross-restart persistence of dc_phase/expiry is Phase 5; and the simulation's
  fidelity depends on the live two-expiry mids whose entitlement/warmup is still
  offline-unverified (run _dc_probe_two_expiry_data on the VM). D is NOT deployed.
- Strategy D Phase 2 — two-expiry data layer (2026-06-14, dry-run plumbing, NO
  running-bot behavior change): the broker-data plumbing to pick + read BOTH
  expirations. (1) New bots/hydra/calendar_chain.py (pure, broker-free):
  generate_candidate_expiries (trading-day SPXW candidates, holiday-aware) +
  pick_calendar_expiries (short = in-window expiry, prefer the following-week
  Friday; long = smallest gap in [long_extra_min, long_extra_max] after it). (2)
  DoubleCalendarStrategy gains thin wrappers over the EXISTING broker-data
  methods called with explicit non-0DTE expiries: _dc_pick_expiries,
  _dc_resolve_calendar_legs (4 conids across 2 expiries via _get_option_uic),
  _dc_read_iv / _dc_front_back_iv (per-expiry IV for the term-structure signal;
  None — not 0 — on a flaky read), _dc_read_leg_quotes, and _dc_probe_two_expiry_data
  (a LIVE on-VM diagnostic that verifies non-0DTE SPXW entitlement + snapshot
  warmup — the one Phase-2 item that can't be checked offline). +25 tests; full
  suite 1495 passed. STILL OFFLINE-UNVERIFIED: the live two-expiry entitlement/
  warmup probe must be run on the VM in market hours before Phase 3 relies on it.
- Strategy D Phase 1 — CalendarEntry foundation (2026-06-14, model-only, NO
  running-bot behavior change): the two-expiration / net-DEBIT position model
  every other D surface depends on. (1) Leg gains an additive optional `expiry`
  field (bots/hydra/leg.py) — None on the 0DTE iron-condor family (byte-identical),
  set per-leg on a calendar where the short/long of a side share a strike but
  differ in expiry. (2) New bots/hydra/calendar_entry.py: DCPhase (moved here) +
  CalendarEntry(IronCondorEntry). It SUBCLASSES IronCondorEntry so it reuses the
  Leg bridge, active_entries recognition, state save/load and (conid,quantity)
  reconciliation UNCHANGED — a double calendar's 4 legs map onto the canonical
  leg names, and post-transform the longs move to wing strikes so it becomes a
  genuine same-expiry IC — and OVERRIDES every economic property (total_credit /
  spread_width / call+put_spread_value / unrealized_pnl) with phase-aware,
  debit-rooted math so the IC credit-vertical formulas (which degenerate at
  width=0 on same-strike legs) NEVER run for a calendar. Adds net_debit /
  transform_credit / wing_width / is_risk_free + the risk-free invariant
  (transform_credit >= net_debit + wing*100*contracts). double_calendar_strategy
  now imports DCPhase/CalendarEntry from calendar_entry. A/B/C construct no
  CalendarEntry, so they are unaffected. +18 tests; full suite 1478 passed.
  (Phase 2+: two-expiry chain/quote, entry+sim, transformer, multi-day
  lifecycle/state, DB, Telegram, dashboard — still to come.)
- Strategy D "DC Time Machine" SCAFFOLD + Phase-0 coexistence safety (2026-06-14):
  Adds Strategy D — a multi-day SPX double calendar that transforms into a
  risk-free iron condor (Steve Burnich, video JtGW1wNFNIY) — as a dry-run-LOCKED
  4th variant SCAFFOLD. New DoubleCalendarStrategy(HydraStrategy)
  (bots/hydra/double_calendar_strategy.py): BOT_NAME="DCTM",
  requires_protective_wings=False, a __init__ dry-run LOCK (ConfigError unless
  dry_run=True, BEFORE super() — mirrors StrangleStrategy), a DCPhase enum
  (CALENDAR/TRANSFORMED/CLOSED), multi-day lifecycle overrides (_reset_for_new_day
  carries open positions across the daily reset instead of wiping; check_after_
  hours_settlement treats a held position as normal, not "pending forever"), and
  the three abstract hooks OVERRIDDEN to inert stubs so D never runs HYDRA's IC
  logic. D opens NOTHING (stubbed entry) and cannot place a real order (lock +
  stub). Registered in registry.py ("double_calendar"); config_variant_d.json +
  deploy/hydra_variant_d.service added (HYDRA_VARIANT_ID=d, dry_run, alerts+sheets
  OFF). Phase-0 safety so D can't disturb the live variants: (1) the Telegram
  command poller is now gated to variant A ONLY (main.py) — getUpdates allows one
  consumer per token, so B/C/D no longer each spin a poller; this also FIXES a
  latent live B/C race. (2) print_banner is variant-aware (D gets a DCTM banner,
  not "0DTE Iron Condors"). (3) /compare (strategy.py _discover_variant_ids)
  excludes D — interim, until Phase 7 structure-aware rendering renders its
  net-debit correctly instead of as a credit. (4) dashboard config pre-staged
  (variant_d_* paths + accent) but 'd' deliberately NOT in _VARIANT_IDS yet. (5)
  DCTM-* greppable log tags. Full build (entry/transformer/debit-P&L/two-expiry
  sim/DB/dashboard) is planned (Phases 1-7, dry-run only) — NOT in this commit.
  +14 tests (test_double_calendar_strategy.py + registry); full suite 1460 passed.
- Alert anti-spam gate + Brandon strike-veto + %-of-width shadow (2026-06-11):
  Three changes after a variant-C retry-loop flooded the inbox and the same day's
  Entry#2 mis-placed a short. (1) AlertService gained a single anti-spam GATE at
  the send_alert chokepoint (shared/alert_service.py): content-dedup per priority
  window + per-type token bucket + global email ceiling, fail-open, with a
  _NEVER_SUPPRESS set for halt/naked/breaker/emergency. _should_send_email was
  reordered so _TELEGRAM_ONLY beats the CRITICAL/HIGH bypass (LOW = Telegram-only).
  The Brandon orphan-close alert was re-typed EMERGENCY_CLOSE/HIGH + a 90s
  per-(entry,side) cooldown so a doomed 0-leg close stops re-firing every tick;
  the "IBKR session lost (will restart)" notice was demoted to LOW (self-healing
  in broker mode); ARGUS got file-based cross-run dedup. (2) Brandon delta-target
  PRICE VETO (brandon/strategy.py _calculate_strikes): the 0DTE delta the picker
  keys off under-states moneyness ~2x, so the max_delta clamp passed a ~30delta
  short selected as "8delta" (Entry#2 7250 put). After selection we estimate the
  spread credit and fall back to the conservative OTM-multiplier when a side's
  credit exceeds max_credit_pct_of_width of its width (default 0.20); fail-safe on
  a flaky/0 estimate. (3) %-of-width stop SHADOW (narrow_spread_stop.shadow): logs
  the would-fire trigger vs the acting credit+buffer without acting, for a
  zero-risk head-to-head on live C before flipping the decoupled stop on. +26
  tests; full suite 1425 passed.
- L-C2 Brandon credit+buffer BACKSTOP (2026-06-10): on the Brandon variants
  (B/C), HYDRA's credit+buffer stop now ACTS as a live backstop in BOTH GEX
  states, not just when GEX is fully down (L-C1). Previously, when GEX was armed
  the credit+buffer ran shadow-only and the GEX breach exit was the sole acting
  stop — but the breach exit only fires when spot breaches a decel-wall EDGE,
  which can sit far from the short (a wide/low wall, or a strike placed off a
  stale-greeks profile). The 2026-06-10 variant-C Entry#1 put hit this gap: deep
  ITM at ~16% cushion with the only decel wall 340pt below the 7290 short, so the
  breach exit could never fire and the shadowed credit+buffer never acted — the
  short rode unstopped toward max loss. Fix (brandon/strategy.py _check_stop_losses
  step 3): the GEX breach still gets first crack (PRIMARY, returns early when it
  fires); if it does not close a side, super()._check_stop_losses() runs as the
  MKT-046-confirmed backstop. Mutually exclusive per tick → no double-stop. The
  shadow check is retained as a ~10s early-warning (renamed BRANDON-HYDRA-BACKSTOP).
  Pairs with the same-day stale-greeks guard (which prevents the mis-placement);
  the backstop guarantees protection even if a short ends up far from the wall.
  +1 test rewritten, +1 added (TestGexFallbackStop). Polygon-independent (the
  credit+buffer reads broker quotes, not Polygon) — no subscription change needed.
- 2.0.0-rc.1 modularity refactor — instrument parameterization (2026-06-08, NO
  behavior change): the hardcoded SPX / VIX / SPXW / CBOE / 5pt-grid / 0DTE-expiry
  literals are now config-driven via _load_instrument_params (underlying_symbol /
  volatility_symbol / trading_class / exchange / strike_increment / target_dte),
  each defaulting to today's literal so an absent config is byte-identical. A
  startup assertion (ConfigError, subclass of ValueError) fails fast on an
  unset/invalid value; class-level fallbacks on MEICStrategy keep __new__-built
  objects safe. Threaded through: the option-chain path (qualify_contract /
  qualify_option_strikes / get_option_chain gained an `exchange` param + the live
  caller passes trading_class/exchange), the SPX + VIX index reads, the strike grid
  (HydraStrategy._snap_to_grid + the MKT-020/022 + MKT-040 step sites + Brandon's
  AdjusterConfig.strike_increment), and _get_todays_expiry (target_dte, weekday-aware;
  exchange-holiday-aware expiry deferred). Item 2 of docs/MODULARITY_AUDIT.md /
  docs/PR_SCOPE_LEG_INSTRUMENT.md. +29 tests (test_instrument_params); full suite
  1189 passing.
- 2.0.0-rc.1 modularity refactor — Leg/LegSet substrate (2026-06-08, NO behavior
  change): IronCondorEntry's 24 flat leg fields (short_call_strike … *_mid_at_fill)
  are now backward-compat @property bridges over a `legs` dict of first-class `Leg`
  objects (bots/hydra/leg.py + bind_leg_bridge). Reads, writes, and dynamic
  getattr/setattr all resolve to the legs; the on-disk state schema, serialization,
  and all ~1,011 flat leg references are unchanged. Substrate for future
  non-iron-condor strategies (strangle/butterfly/ratio/…) — item 1 of
  docs/MODULARITY_AUDIT.md / docs/PR_SCOPE_LEG_INSTRUMENT.md. Pinned by 79 new
  tests (test_leg, test_state_serialization_roundtrip, test_entry_leg_accessors);
  full suite 1160 passing.
- 2.0.0-rc.1 post-AUD5 go-live hardening (2026-06-03 → 06-04): the first real
  live-paper fills exposed a cluster of IBKR-path bugs the dry-run masked.
  • Phantom daily-summary (`4dd0a41`): the bot booted after the open into stale
    prior-day state and wrote a daily summary from it (the duplicate Jun-3 row,
    SPX=0). `_daily_summary_is_stale` now vetoes both the DB recorder and the
    main.py after-hours write when the state's date ≠ today or close is 0.
  • One-sided live entry (`57be626`): the Brandon GEX adjuster routes ~86% of
    entries put-only, but the live `_execute_entry` placed all four legs
    unconditionally → a $0.0-strike Long Call leg → "Entry failed at leg 1".
    It now places ONLY the active side(s), mirroring the dry-run path.
  • C1-sweep misses (`46b93c2`): the Saxo→IBKR migration's C1 fix (gate action
    paths on the conid `*_uic`, since IBKR has no per-leg position id so
    `*_position_id` is ALWAYS None live) fixed `_execute_stop_loss` but MISSED
    its siblings. A 10-finder audit found `_close_entry_early` — the close
    method behind BOTH Brandon take-profit AND GEX breach exit — still gated on
    `*_position_id`, so the Jun-4 13:12 TP "closed 0 legs", orphaned the live
    position, and booked $0 (the "+$285 → −$23" cliff). Fixed `_close_entry_early`,
    `_execute_pivot_side_close`, `_count_active_position_legs`, and
    `active_entries.has_any_position` to gate on `*_uic`. Brandon TP/breach exit
    made fail-closed (mark a side stopped ONLY if a leg actually closed; else
    CRITICAL log + orphan-close Telegram). Settlement `_process_expired_credits`
    re-books a side a 0-leg TP/BREACH spuriously marked stopped (forward-safe;
    genuine HYDRA stops are not double-booked). Recovery restores `is_complete`
    and detects active entries conid-aware.
  • Daily-summary Sheet idempotency (this commit): `log_daily_summary` removed
    a day's existing row(s) before appending, so a legitimate same-day re-write
    (restart / multi-pass settlement / manual correction) REPLACES rather than
    appends a second row (the duplicate Jun-2 Sheet row). Mirrors the DB path
    where `daily_summaries.date` is the PRIMARY KEY; self-heals pre-existing dups.
  Tests: tests/test_aud5_fixes.py (+TestLiveCloseGating, TestRecoveryActiveEntries,
  TestSettlementRebook, TestDailySummarySheetIdempotent),
  tests/test_brandon_strategy_integration.py fail-closed updates — 1075 passing.

- 2.0.0-rc.1 go-live hardening + AUD5 (2026-06-02): post-cutover fixes atop
  rc.1. Context: the Saxo→IBKR cutover executed 2026-05-29 (A on IBKR paper;
  B/C dry-run via the shared `calypso-broker` session service); commission
  modelled at IBKR ~$1.15/leg (was Saxo $2.50, `078049f`); the 30-agent AUD4
  migration audit fixed 79 findings (`38ac9d6`). The **AUD5** go-live audit
  (20 domain agents + 3 meta-auditors + 16 backfill agents over `38ac9d6..
  d83d50b`; see docs/migration/AUD5_FINDINGS.md) then fixed:
  • GL-2: ORDER-004 buying-power gate no longer fails open on the IBKR path —
    `margin_pct` is None there, and three f-strings formatted it with `.1f%`
    (TypeError, swallowed by the broad except → gate silently skipped on every
    live entry). Now rendered "n/a" via the existing `_util_str`.
  • C-1: completed the real-time market-data gate that 651a5cc only half-built.
    Index `current_price`/`current_vix` now refuse a quote whose 6509 flag is
    Z/Y/N (frozen / frozen-delayed / not-subscribed), consistent with
    MarketData.update_spx; `_check_market_halt` treats Y/N like Z; a new
    `_option_quote_is_realtime()` gate (None/absent flag passes; explicit
    non-'R' blocks) is wired into MKT-020/022 strike tightening and the MKT-033
    salvage path, and `_read_option_quotes_batch` now surfaces `availability`.
  • C-2: an empty position snapshot shrinks the Sheets Positions tab to
    header-only instead of leaving the prior snapshot's stale rows.
  • C-3: the post-settlement `log_performance_metrics` call uses a
    throttle-exempt period ("End of Day") so the settled-P&L write isn't
    dropped by the intraday Sheets-write throttle.
  • GL-1: flip_a_live.sh / flip_ac_live.sh / broker_paper_smoke.py pin the
    smoke PASS sentinel + the flip's freshness check to the Eastern (market)
    day; flip_ac_live.sh's false "scheduled via systemd timer" comment
    corrected — it is operator-run (manual); see RUNBOOKS RB-8.
  Regression tests: tests/test_aud5_fixes.py. Doc sweep: PROJECT_STATUS,
  strategy spec commission note, CALYPSO_IBKR_MAX_RPS comments (8→5),
  data_recorder docstring, this history.

- 2.0.0-rc.1 (2026-05-22, branch: hydra-ibkr-standalone): IBKR-standalone
  migration. Saxo Bank → Interactive Brokers Web API (ibind OAuth 1.0a,
  no gateway, no local container). All seven phases F1–F7 are
  code-complete (see docs/migration/HYDRA_STANDALONE_REWRITE_PLAN.md):
  F1 auth + LST handshake, F2 contract qualification, F3 option chain
  via probed secdef behavior, F4 conid-quantity reconciliation (IBKR
  has no per-leg position id), F5 closedpositions + activities for
  fill-price authority, F6 order write-path with cOID dedup safety,
  F7 broker-agnostic strategy read helpers + account balance. All
  five P1–P7 cleanups: P1 imports + module purges, P2 dead Saxo
  helper removal, P3 method ranges audit, P4 broker abstraction
  flattening, P5 streaming subsystem, P6 retry + per-family circuit
  breakers, P7 go-live (re-auth gate, systemd LoadCredentialEncrypted=
  credentials, multi-agent code audit). The P7 audit found and fixed
  4 Critical + 13 High + 17 Medium + 15 Low/Nit issues across the
  branch — see docs/migration/P7_AUDIT_FINDINGS.md. This branch trades
  IBKR paper only — there is no live-money path. The legacy `--live`
  CLI flag is retained as a no-op for back-compat. Saxo client +
  token_keeper service are kept on the main branch unchanged; HYDRA
  uses neither on this branch.

- 1.27.2 (2026-05-05 PM): Hedge position tracking for the defensive overlay.
  Closes the dry-run gap where overlay placements were logged but not journaled.
  New `bots/hydra/brandon/hedge_position.py` module: HedgeLeg dataclass,
  Black-Scholes call/put pricers, per-leg P&L at expiry (long: +(intrinsic −
  fill); short: +(fill − intrinsic), × 100 × quantity), aggregated debit-spread
  and butterfly payoff math. `BrandonHydraStrategy._brandon_place_overlay` now
  creates HedgeLeg objects with synthetic DRY_OVERLAY_* position ids and
  Black-Scholes-estimated fill prices (default IV 0.18 for SPX 0DTE) and stores
  them on `self._brandon_hedge_legs[entry_number]`. New
  `_brandon_settle_hedges(spx_settle)` runs at log_daily_summary time, computes
  per-hedge net P&L vs SPX_close, fires per-hedge `BRANDON-OVERLAY-SETTLED`
  Telegram + a day-aggregate `BRANDON-OVERLAY-DAY` Telegram. Idempotent within
  the day. New override `log_daily_summary` calls settlement before parent
  super(). Reset in `_reset_for_new_day`. Tests: 166 passing (was 138). Added:
  `tests/test_brandon_hedge_position.py` (23 tests covering BS pricing,
  per-leg P&L, debit-spread payoff at all three regions, butterfly payoff
  including symmetric +/-100pt sanity check, settle_hedge aggregation),
  `TestOverlayHedgeTracking` integration class (5 tests covering placement
  → HedgeLeg creation, idempotent placement, settlement returns settlements,
  settlement is idempotent within day, reset clears hedge state).

- 1.27.1 (2026-05-05): Brandon Trojan Horse stack — promoted to FULLY LIVE in
  variants B/C. Removes the "shadow" framing on GEX strike adjuster, GEX
  breach exit, and defensive overlay — all three now act in dry-run mode
  (and would act in live mode when dry_run is flipped off). The ONLY
  shadow-only behavior is HYDRA's existing credit+buffer stop, which runs
  in parallel as a counterfactual and Telegrams when it would have fired,
  but never closes a position in B/C — Brandon's GEX breach is the live
  stop. (a) GEX strike adjuster mutates `entry.short_*_strike` and
  `entry.long_*_strike` BEFORE _execute_entry / _simulate_entry runs;
  SKIP routes through HYDRA's existing one-sided entry path by setting
  `*_side_skipped` and `*_only` flags. (b) GEX breach exit closes the IC
  via `_close_entry_early` on a confirmed 90s sustained breach, marking
  sides via `*_side_pivot_closed` (same disposition as a directional-pivot
  close). Filter is anchored to the entry's short strike, not current
  spot, so a wall stays "relevant" even after spot has moved past it.
  (c) Defensive overlay places the proposed debit-spread / butterfly legs
  via `_place_option_order` in live mode; in dry-run mode logs the legs
  to journal + Telegram and skips the Saxo round-trip (per
  SAFETY-DRY-01). (d) GEX cache TTL: 1-day → 15-min refresh, with 60s
  failure cooldown. Polygon Starter is unlimited so cost is zero. (e) New
  config knobs promoted from hard-coded defaults to per-variant tuning:
  `gex.{decel_min_pct, accel_min_pct, max_shift_pts, shift_buffer_pts}`,
  `defensive_overlay.{butterfly_cutoff_hour, butterfly_cutoff_minute}`,
  `hydra_stop_shadow.enabled`. (f) Tests: 138 passing (was 131 in 1.27.0).
  Added: TestStrikeAdjusterLive (4 tests), TestBreachExitLive (2 tests),
  TestHydraShadowStop (3 tests). Removed obsolete shadow-only tests.

- 1.27.0 (2026-05-04): Brandon Trojan Horse stack — new variants B/C replace the
  retired pivot experiments (old B = stressed_only, old C = both_sides, both at
  75pt). New variants share Brandon's three additions on top of HYDRA: (a) flat
  80% take-profit closes the IC when its mark decays to 20% of credit received
  (LIVE in B/C); (b) GEX-aware strike adjustment via Polygon SPX option chain —
  shifts wings to enclose positive-gamma deceleration walls or skips a side
  inside negative-gamma acceleration zones (SHADOW for first 4 weeks); (c) GEX
  breach exit signal on sustained 90s breach of the outermost decel wall on the
  threatened side (SHADOW); plus defensive overlay (debit spread before 12:30 ET
  / butterfly after) when SPX threatens a short strike + GEX confirms accel
  (SHADOW). Variant B uses HYDRA's MKT-027 dynamic widths (75pt cap, matches A);
  variant C uses Brandon's narrow 5/10pt rule (5pt at VIX<22, 10pt otherwise) via
  the new `narrow_spread` module — strategy.brandon.narrow_spread.enabled=true
  overrides _get_vix_adjusted_spread_width. Implementation lives in
  bots/hydra/brandon/ as a `BrandonHydraStrategy(HydraStrategy)` subclass loaded
  by main.py when `strategy.brandon.enabled: true`. Variant A's path is
  untouched (zero Brandon references in strategy.py). Polygon dependency: set
  POLYGON_API_KEY env var on the VM; absent key disables GEX features
  gracefully (no crashes). All three variants run dry-run on the VM —
  promoting B/C to live is one config flip per file. directional_pivot is
  disabled across all variants in v1.27 (Brandon's GEX-breach exit plays
  the same role) but the pivot logic remains togglable. 131 new tests +
  79 pre-existing = 210 passing.

- 1.26.0 (2026-05-01 PM): Directional pivot strategy + spx_open 9:30 anchor + 75pt × 2c
  baseline. (a) `MarketData.update_spx` / `update_vix` now gate intraday-OHLC capture
  (spx_open, spx_high, spx_low, vix_open, vix_high, vix_low) to >= 9:30 ET via new
  `_is_regular_session_or_later` static — pre-market Saxo extended-hours ticks no
  longer pollute the "% from open" reference used by Upday-035, Downday-035, whipsaw
  filter, ROC gate, and the new pivot. (b) `_restore_market_ohlc_from_state_file_unconditional`
  is called once at end of HYDRA __init__ so mid-day restarts in dry-run still
  preserve the actual 9:30 anchor (the existing recovery path short-circuits in dry
  mode before reaching `_load_state_file_history`'s OHLC restore). (c) New directional
  pivot strategy gated by `directional_pivot.enabled` (variant B/C only): pre-entry
  defer-and-watch (skip up to `pre_entry_defer_minutes`, default 15) when SPX is
  already breached at entry time, plus a continuous breach monitor (any-time SPX
  ±0.25% from session open closes open base entries via configured `close_mode`:
  `stressed_only` = close the side facing the move; `both_sides` = close all 4 legs).
  Conditional E#3 at 14:00 (Upday-035 / Downday-035) is unaffected. Idempotent within
  the day; cascade-skips deferred entries on fire. New `IronCondorEntry.{call,put}_side_pivot_closed`
  flags + 4 new `MEICDailyState` fields persisted/restored. Stops take precedence over
  pivot (Option 1). Main-loop hook in `bots/hydra/main.py` wrapped in try/except. New
  Telegram alerts: LOW "Entry Deferred" + MEDIUM "Directional Pivot Fired". Dashboard
  variant labels updated. VM: all 3 → 75pt × 2c; B/C `entry_times` = ["10:15","10:45"]
  with pivot block enabled (B: stressed_only, C: both_sides); A unchanged (control).

- 1.25.1 (2026-05-01): N-way variant comparison + variant C scaffolding. Backend `dashboard/backend/
  routers/variants.py` refactored from hardcoded a/b ternaries to a `_VARIANTS` registry (add a
  variant by appending to `_VARIANT_IDS` + adding 5 `variant_<id>_*` settings fields). Frontend
  `Comparison.tsx` renders N variants from `/api/variants/health`; 3+ variant grouped-bar daily
  delta chart added. Bot `_discover_variant_ids()` globs `data/variant_*/` so Telegram `/compare`
  and end-of-day `VARIANT_COMPARISON_DAILY` auto-discover all running non-A variants. New
  `api_pacing_multiplier` strategy config (default 1.0 = variant A no-op) scales monitoring
  loop + heartbeat intervals — variant B at 1.5×, C at 2.0× — to keep combined Saxo API rate
  under ~60 req/min. Vigilant mode (stop detection) is intentionally NOT scaled (safety-critical).
  Variant C config: max_spread_width=25, dry_run, alerts off, sheets off. `deploy/hydra_variant_c.
  service` mirrors variant B's unit with HYDRA_VARIANT_ID=c.

- 1.25.0 (2026-04-30): Path-B dry-mode bookkeeping + MKT-024 multiplier tuning + 1v1 variant
  comparison + 4 SAFETY-DRY defense-in-depth gates. (a) `_process_expired_credits` now treats
  `DRY_*` synthetic IDs as settled — fixes Apr 28-29 false net_pnl=-$20 (commission-only) on
  winning days; DB + metrics file backfilled. (b) MKT-024: call_starting_otm_multiplier 3.5→2.5,
  put_starting_otm_multiplier 4.0→2.75, upper clamp 240→180pt. ~40-50% less wasted scan. (c) New
  `dry_run_force_normal_day` flag bypasses FOMC date-based skips in dry mode; live untouched.
  (d) Variant B = parallel HYDRA process (HYDRA_VARIANT_ID=b env var) running in dry mode with
  max_spread_width=110 (vs A's 50). Isolated data/variant_b/* paths, hydra_variant_b.service.
  Dashboard /comparison page (gated by DASHBOARD_COMPARISON_MODE_ENABLED) + 16th Telegram
  command /compare + end-of-day VARIANT_COMPARISON_DAILY alert (idempotent). (e) Defense-in-depth
  `if self.dry_run` gates at _place_option_order, _handle_naked_short, _unwind_partial_entry,
  _close_position_with_retry — every Saxo-order entry point self-protects.

- 1.24.0 (2026-04-21): scale-to-2-contracts support + non-HYDRA bots kill-switched at code level.
  Phase 1: All stop-level math (call/put buffers, theoretical put, MIN_STOP_LEVEL floor, MKT-042 buffer
  decay) scales via self.contracts_per_entry (live path) or entry.contracts (recovery path). All
  commission sites and close-order amounts scale via entry.contracts so mid-day config flips close the
  right quantity on legacy entries. ORDER-004 margin gate scales MIN_BUYING_POWER_PER_IC. MKT-033 long
  salvage threshold scales. DB schema v8: per-row `contracts` column on trade_entries, trade_stops,
  spread_snapshots, shadow_entries, and `contracts_per_entry` on daily_summaries — transactional
  migration with rollback. Metrics file daily_returns record gains contracts_per_entry for HERMES
  per-contract normalization. State file now persists contracts_per_entry at both top-level and
  per-entry levels (null-safe restoration with `.get() or fallback` pattern handles JSON null from
  crash-mid-write scenarios).
  Phase 2 telemetry: AlertService auto-prefixes `[Nc]` on title + enriches details dict — 14 HYDRA call
  sites updated to pass `contracts=entry.contracts`. Dashboard `/api/hydra/summary`, `/api/hydra/bot-config`,
  `/api/widget` expose contracts_per_entry with 3-level fallback. Google Sheets Daily Summary adds
  Contracts column (append-only). HERMES cheat_sheet gets net_pnl_per_contract + per-contract averages;
  CLIO prompt has mixed-week normalization rule; HOMER Section 2 gains Contracts row; all four agent
  system prompts (HERMES/CLIO/HOMER/APOLLO) + hydra_strategy_context.md updated. 8 Telegram builders
  route through `_with_contracts_footer` helper; `/config` banner warns prominently when contracts>1.
  Cosmetics: STOP-DETAIL diagnostic ask_sv/bid_sv scale with entry.contracts for apples-to-apples log
  comparison. Startup banner includes `Contracts per entry: N` line with warning icon when >1.
  Effective entry numbering rename: live code emits `Entry #1 = 10:45, #2 = 11:15, #3 = 14:00` (post-VIX
  regime) instead of canonical `E#1 = 10:15`. `_effective_total_entry_count()` helper used in all
  user-facing displays (heartbeat, /snapshot, /status, startup log). Pre-2026-04-17 records use
  canonical numbering — agents guided to use entry_time as authoritative slot ID. Kill-switches on
  bots/delta_neutral/main.py, bots/iron_fly_0dte/main.py, bots/rolling_put_diagonal/main.py, bots/meic/main.py
  (DISABLED_FOR_SAFETY=True + _check_disabled_kill_switch() exit before any side effects). MEIC
  strategy.py module remains importable as HYDRA's parent class. 55/55 new regression tests pass.
- 1.22.3 (2026-04-09): Fix #86 — Clear position IDs and UICs on entry object after stop loss.
  Without this, POS-003 hourly reconciliation finds closed positions as "missing from Saxo" and
  fires false "Position Mismatch Detected" HIGH alerts on Telegram after every stop. Base MEIC
  path clears both legs (both closed). MKT-025 path clears only short ID/UIC (long stays for
  settlement/MKT-033 salvage).
- 1.22.2 (2026-04-06): Full codebase audit. Fixed VIX regime credit gate ×100 bug, dangerous code defaults
  (spread widths 60→25, smart_entry True→False, conditional entries True→False). Heartbeat and Telegram
  cushion display now uses MKT-042 effective stop level (was showing base level, not decayed). Buffer decay
  logged at entry time and shown as [decay→$X] tag in Telegram /snapshot. Config template synced to VM values.
  Dashboard: DailyPnLCard /5→/{baseCount}, backtest config put_only_max_vix 25→15, theo put $2.50→$2.60,
  upday_threshold_pct 0.004→0.0025. All docs updated.
- 1.22.0 (2026-04-02): MKT-042 Buffer Decay + MKT-043 Calm Entry. MKT-042: time-decaying stop buffer —
  starts at buffer_decay_start_mult × normal buffer (default 2.10×), linearly decays to 1× over
  buffer_decay_hours (default 2.0h). Wider stops early when premium is rich, normal later. MKT-043:
  calm entry filter — delays entry up to calm_entry_max_delay_min (default 5 min) when SPX moved
  > calm_entry_threshold_pts (default 15.0 pts) in last calm_entry_lookback_min (default 3 min).
  MKT-041 Cushion Recovery DISABLED (buffer+cushion interfere; cushion_nearstop_pct/cushion_recovery_pct
  set to null on VM).
- 1.21.0 (2026-04-01): MKT-041 Cushion Recovery Exit. Closes individual IC sides when they nearly hit
  their stop (>= 96% of stop level) then recover (<= 67% of stop level). Backtest: Sharpe 2.182 vs 2.094
  baseline over 938 days, fires on ~101 days (10.8%). Config: cushion_nearstop_pct (default null/disabled),
  cushion_recovery_pct (default null/disabled). Both in strategy section.
- 1.19.0 (2026-03-29): Walk-forward backtest convergence. 3 base entries (was 5) at 10:15, 10:45, 11:15
  (E4/E5 dropped — negative EV in backtest). E6 upday put-only ENABLED at 14:00 (threshold 0.25%).
  E7 DISABLED. Spread width: VIX x 6.0, floor 25pt, cap 110pt. Credit gates: call $2.00, put $2.75,
  call_floor $0.75, put_floor $2.00. Stop buffers: call_stop_buffer $0.35 (renamed from stop_buffer),
  put_stop_buffer $1.55. FOMC skip FALSE (fomc_announcement_skip=false), T+1 call-only TRUE.
  Downday threshold 0.57%, theo put $2.60. Upday threshold 0.25%. Max spread width 110pt.
  NEW: whipsaw filter (whipsaw_filter.enabled=true, threshold 1.75x EM) — skips entries when
  intraday range exceeds 1.75x expected move (high whipsaw = bad for iron condors).
  put_only_max_vix lowered to 15.0.
- 1.17.0 (2026-03-23): Upday-035 conditional up-day put-only entries. Mirror of MKT-035 for bullish days:
  when SPX rises >= upday_threshold_pct (default 0.25%) above session open, conditional slots E6/E7 fire as
  put-only instead of being skipped. Stop = put_credit + put_stop_buffer. Configurable via
  conditional_upday_e6_enabled / conditional_upday_e7_enabled / upday_threshold_pct / upday_reference.
  DISABLED on VM by default. Dashboard EntryCard shows "Upday-035" label for override_reason="upday-035".
  Backtest support added (backtest/engine.py is_upday_conditional, backtest/config.py, backtest/optimize.py).
  APOLLO scout.py system prompt updated to reflect correct MKT-035 reference price (session open, not high)
  and to document Upday-035.
- 1.16.1 (2026-03-19): MKT-029 graduated call fallback in credit gate. Previously only puts had MKT-029 fallback (-$0.05, -$0.10) in _check_credit_gate(); calls used hard $0.60 minimum. Now both sides use graduated fallback: call $0.60→$0.55→$0.50, put $2.50→$2.45→$2.40. MKT-035/MKT-038 call-only skip checks also lowered from $0.60 to $0.50 floor. Fixed stale comments referencing $0.75 calls and $1.75 puts. All agent prompts updated.
- 1.16.0 (2026-03-16): Skip alerts + dashboard improvements. Telegram ENTRY_SKIPPED alerts at all 8 skip paths in _initiate_entry() with detailed reasons (MKT-011 both non-viable, MKT-032 VIX gate, MKT-035 not triggered, MKT-038 call non-viable, MKT-010 illiquidity, margin). Skipped entries now persisted in state file with skip_reason field for dashboard display. entry_schedule (base + conditional times) added to state file. Dashboard: mobile-responsive header, pending entry cards show scheduled times, skipped entry cards show reason. HERMES can see entry_schedule + skip_reason in trimmed state.
- 1.15.1 (2026-03-16): MKT-040 call-only entries when put non-viable. When put credit below minimum but call viable, place call-only instead of skipping. Data: 89% WR for low-credit call-only, +$46 EV per entry. Stop = call + theo $2.50 put + buffer (unified with MKT-035/038). Override reason: "mkt-040".
- 1.15.0 (2026-03-16): MKT-039 put-only stop tightening + MKT-032 VIX gate raise. Put-only stop changed from 2×credit+buffer to credit+buffer — $5.00 put buffer already prevents 91% false stops, 2× was redundant (max loss $750→$500). MKT-032 VIX gate raised 18→25 (tighter stop makes put-only viable at moderate VIX). Call-only later unified to call + theo $2.50 put + buffer. All agent SYSTEM_PROMPTs updated to v1.15.0.
- 1.14.0 (2026-03-15): MKT-038 FOMC T+1 call-only mode. Day after FOMC announcement: all entries forced to call-only. T+1 = 66.7% down days, 23% more volatile. Stop = call_credit + theoretical $2.50 put + buffer. MKT-036 stop confirmation timer documented as DISABLED (code preserved, $5.00 put buffer is the chosen solution). All agent SYSTEM_PROMPTs updated to v1.13.0.
- 1.13.0 (2026-03-13): Stop timestamps in state file (call_stop_time/put_stop_time on IronCondorEntry). Dashboard SPX chart now shows red circle stop markers at actual stop time + white price lines for active entry strikes. Negative P&L bar fill fix for stopped entries. MKT-035 scoped to conditional entries only — base entries E1-E5 always attempt full ICs regardless of down-day status ($5.00 put buffer provides sufficient protection). Conditional entries E6/E7 still fire as call-only on down days (SPX < open -0.3%). Threshold reverted to 0.3%.
- 1.12.1 (2026-03-12): MKT-036 asymmetric put stop buffer ($5.00 put vs $0.10 call). 21-day backtest: $5.00 put buffer avoids 91% of false put stops (+$6,885 NET). Configurable via put_stop_buffer (falls back to call_stop_buffer if not set). Telegram /set put_stop_buffer support. Full IC alert shows asymmetric stops. Sheets retry logic (3 attempts with 2s delay). HOMER stop matching fix for same-strike entries. Code audit: all docs, agents, config updated.
- 1.12.0 (2026-03-11): MKT-036 stop confirmation timer code deployed. Subsequently DISABLED on VM — $5.00 put buffer chosen as the solution instead. Code preserved, configurable via stop_confirmation_enabled.
- 1.11.0 (2026-03-11): MKT-035 call-only on down days. When SPX < open -0.3%, place call spread only (no puts). Stop uses theoretical $2.50 put credit instead of 2× call credit. 20-day data: 71% put stop rate on down days vs 7% call stop rate, +$920 improvement. Two conditional entry times (12:45, 13:15) that only fire when MKT-035 triggers. Configurable via downday_callonly_enabled, downday_threshold_pct, downday_theoretical_put_credit, conditional_entry_times.
- 1.10.4 (2026-03-11): Raise put credit minimum $1.75→$2.50, lower call credit minimum $0.75→$0.60. 20-day data analysis: $2.50-$3.49 put credit bucket = 66.7% survival, +$159 avg EV (best); $2.00-$2.49 = 33.3% survival, -$8 EV (worst); $1.50-$1.99 = 48.3%, +$23 EV. Higher put min forces MKT-022 to scan closer to ATM, landing in Week 1 sweet spot (42-65pt OTM). Lower call min = less MKT-020 tightening = calls stay further OTM. Disable MKT-031 smart entry — enter at scheduled times only.
- 1.10.3 (2026-03-11): Disable MKT-034 VIX time shifting + remove VIX entry cutoff (max_vix_entry=999). Neither Tammy nor Sandvand use VIX cutoffs. Entry times revert to 10:15 AM start. Spread widths reverted to 50pt. MKT-034 remains configurable.
- 1.10.2 (2026-03-10): Replace MEIC+ stop formula with credit+buffer (Brian's approach): stop = total_credit + $0.10. Per-side stop level validation fix. Telegram /set updated: call_stop_buffer replaces meic_plus.
- 1.10.1 (2026-03-09): Fix #83: Emergency close improvements for "limit orders only" failures. Fix #83a: Skip closing worthless long legs (bid=$0) during stop loss — prevents cascading 409 errors when Saxo restricts market orders on illiquid deep OTM options. Fix #83b: $0.05 minimum tick fallback in place_emergency_order() when quote returns no valid price. Fix #83c: Cancel zombie pending orders after 409 Conflict before retry. Fix #83d: Removed narrow is_limit_only_period time check (Saxo can restrict at any time, not just 3:45+ PM). Commission tracking now counts only actually-closed legs. Fix #84: Dashboard P&L history updated after settlement (was showing stale pre-settlement snapshot). Strike-not-found log level changed from ERROR to WARNING.
- 1.10.0 (2026-03-08): MKT-034 VIX-scaled entry time shifting. Entry times shifted to :14:30/:44:30 (30s before :15/:45 marks for execution precision). VIX gate checks at :14:00/:44:00 — blocks E#1 if VIX >= threshold (20/23), shifts schedule to later slots. Floor at 12:14:30 (always enters). MKT-031 early entry integrates with VIX gate. Early close cutoff raised from 12:00 to 12:30 PM. Configurable via `vix_time_shift` config section.
- 1.9.4 (2026-03-08): Configurable stop close mode via `long_salvage.short_only_stop` (default: false = close both legs). MKT-025/MKT-033 preserved but gated behind flag. Added /clio Telegram command (15 total). Updated all agent prompts (CLIO, APOLLO, HERMES, HOMER) to v1.9.3 parameters.
- 1.9.3 (2026-03-07): Actual stop debit tracking for per-entry P&L accuracy. Added actual_call_stop_debit/actual_put_stop_debit fields — records real market order cost (including slippage) instead of theoretical trigger level. Dashboard uses actual when available, falls back to theoretical when 0. Fixed pre-existing gap: MKT-033 long salvage flags were missing from preserved_stopped_entries restoration path. Fixed SPXChart price lines for active entries (is_complete → entry_time).
- 1.9.2 (2026-03-05): MKT-033 long leg salvage (requires `short_only_stop: true`). After MKT-025 closes short, sells surviving long if appreciated >= $10. Two trigger points: immediate post-stop + periodic heartbeat check. Tracked in state, Sheets, heartbeat display.
- 1.9.1 (2026-03-05): MKT-032 VIX gate for put-only entries. Put-only only allowed when VIX < 18 (80% WR in calm markets). At VIX >= 18, skip instead of put-only (2× stop with no hedge = 50% WR, unacceptable risk). Configurable via put_only_max_vix. Telegram /set support.
- 1.9.0 (2026-03-05): Telegram commands expanded to 14: /set (edit config), /restart, /stop (with position warning). Message splitting replaces truncation for HERMES/APOLLO reports. Atomic config writes with file locking.
- 1.8.1 (2026-03-05): Entry times shifted to :15/:45 offset (11:15-13:15). 19-day MAE analysis: :15/:45 has 10% lower 30-min adverse excursion vs :05/:35 (12.39pt vs 13.76pt) with better tail risk (P90: 21.71pt vs 23.84pt). Early close day keeps 11:15/11:45.
- 1.8.0 (2026-03-04): Entry schedule shifted +1hr (11:05-13:05 — journal data: 10:05 -$695, 10:35 -$510 vs 11:05+ all positive). MKT-031 smart entry windows (10min pre-entry scouting, 2-parameter scoring: post-spike ATR calm 0-70pts + momentum pause 0-30pts, threshold 65 triggers early entry). Early close day cutoff raised to 12:00 PM (keeps 11:05/11:35 viable).
- 1.7.2 (2026-03-03): Lower call minimum from $1.00 to $0.75 (credit cushion analysis: 68.1% call cushion vs 61.5% — crosses 65% safety threshold from Week 1 data). Less MKT-020 tightening = calls stay further OTM = safer.
- 1.7.1 (2026-03-03): Re-enable MKT-011 put-only entries (data: 87.5% WR, +$870 net from 6 entries). Strict $1.00 call min (remove MKT-029 call fallbacks). Call-only remains disabled.
- 1.7.0 (2026-03-03): 8 new Telegram commands (/status, /hermes, /apollo, /week, /entry, /stops, /config, /help)
- 1.6.2 (2026-03-03): MKT-029 graduated credit fallback thresholds (calls $1.00→$0.95→$0.90, puts $1.75→$1.70→$1.65 — prevents skipping entries barely below minimum)
- 1.6.1 (2026-03-03): Telegram /lastday and /account commands (historical data lookups from Google Sheets)
- 1.6.0 (2026-03-02): MKT-028 asymmetric spread widths (put floor 75pt, call floor 60pt — put longs cost 7x more due to skew, wider = cheaper). MKT-024 upgraded to 3.5x/4.0x starting OTM (batch API = zero extra cost, catches extra cushion on high-credit days). Drop Entry #6 (5 entries, frees margin for wider spreads: 5 x 75pt x $100 = $37,500 <= $39,000). max_spread_width 75pt margin cap.
- 1.5.1 (2026-03-02): Telegram /snapshot command (on-demand position snapshot)
- 1.5.0 (2026-02-28): Renamed from MEIC-TF to HYDRA
- 1.4.5 (2026-02-28): MKT-026 min spread width raised from 25pt to 60pt (longs 10pt further OTM on low-VIX days = cheaper)
- 1.4.4 (2026-02-28): Add 6th entry at 12:35 PM (matching base MEIC schedule — MKT-011 credit gate ensures zero-cost skip when non-viable)
- 1.4.3 (2026-02-28): MKT-025 short-only stop loss close (configurable since v1.9.4; default: close both legs)
- 1.4.2 (2026-02-27): MEIC+ reduction raised from $0.10 to $0.15 to cover commission on one-side-stop (true breakeven)
- 1.4.1 (2026-02-27): MKT-024 wider starting OTM (2× multiplier both sides), separate put minimum $1.75 (Tammy's $1.00-$1.75 range), enhanced MKT-020/022 scan logging
- 1.4.0 (2026-02-27): Remove MKT-019 (revert to total_credit stop), disable all one-sided entries (EMA signal informational only, always full IC or skip)
- 1.3.11 (2026-02-25): MKT-018 early close threshold raised from 2% to 3% ROC (config change, 11-day analysis showed 2% left $1,025 on table)
- 1.3.10 (2026-02-25): Daily Summary: avg capital deployed, cumulative ROC, avg daily ROC, annualized return columns
- 1.3.9 (2026-02-25): MKT-021 ROC gate lowered from 5 to 3 entries, gate now counts actual placed entries not time slots (skipped/failed entries don't count)
- 1.3.8 (2026-02-24): Fix #83 - FIX-71 idempotency guard poisoned by midnight settlement (stored clock time, not trading date)
- 1.3.7 (2026-02-24): MKT-023 smart hold check (compare close-now vs worst-case-hold before early close)
- 1.3.6 (2026-02-24): MKT-011 one-sided entries only for clear trends (NEUTRAL always full IC or skip)
- 1.3.5 (2026-02-24): MKT-022 progressive put OTM tightening (mirror of MKT-020 for calls)
- 1.3.4 (2026-02-23): Fix #82 - Settlement gate lock bug (midnight reset locked gate for entire day, preventing post-market settlement)
- 1.3.3 (2026-02-23): Remove MKT-016 (stop cascade) + MKT-017 (daily loss limit) + base MEIC loss limit — bot always places all entries
- 1.3.2 (2026-02-20): MKT-021 pre-entry ROC gate (min 3 entries), Fix #81 skip $0 long legs during early close
- 1.3.1 (2026-02-20): MKT-020 progressive call OTM tightening, raise min credit to $1.00/side
- 1.3.0 (2026-02-19): MKT-019 virtual equal credit stop, MKT-018 early close based on ROC, batch quote API (7x rate limit reduction), Fix #80 Sheets resize
- 1.2.9 (2026-02-18): MKT-017 daily loss limit, Fix #77/#78/#79 (settlement, summary accuracy, counters)
- 1.2.8 (2026-02-17): EMA threshold 0.2%, MKT-016 stop cascade breaker
- 1.2.7 (2026-02-16): Daily Summary column redesign, Fix #76 fill price field names
- 1.2.6 (2026-02-13): Fix #75 - Async deferred stop fill lookup (non-blocking P&L correction)
- 1.2.5 (2026-02-13): Fix #74 - Stop loss fill price accuracy (deferred lookup was bypassed by quote fallback)
- 1.2.4 (2026-02-13): Code audit hardening - error handling, timeout protection, documentation
- 1.2.3 (2026-02-12): Fix #70 - Accurate fill price tracking (verify vs PositionBase.OpenPrice)
- 1.2.2 (2026-02-12): Fix #65-#68 - Recovery classification, long overlap, timeout protection
- 1.2.1 (2026-02-12): Fix #71-#73 - Duplicate summary prevention, net P&L, active entries fix
- 1.2.0 (2026-02-12): Accurate P&L tracking and daily summary fixes
- 1.1.8 (2026-02-11): Fix #64 - Google Sheets API timeout protection (prevents bot freeze)
- 1.1.7 (2026-02-11): Fix #63 - EUR conversion in Trades tab (pass saxo_client to log_trade)
- 1.1.6 (2026-02-11): Fix #62 - EMA values now logged to Account Summary tab
- 1.1.5 (2026-02-11): MKT-014 liquidity re-check, counter tracking, position merge detection
- 1.1.4 (2026-02-10): MKT-013 same-strike overlap prevention
- 1.1.3 (2026-02-10): Logging accuracy (Fix #49), correct MKT-011/MKT-010/trend labels
- 1.1.2 (2026-02-10): P&L tracking fixes (Fix #46/#47), expired vs skipped distinction
- 1.1.1 (2026-02-09): Hybrid credit gate - respects trend filter in non-NEUTRAL markets
- 1.1.0 (2026-02-08): MKT-011 credit gate, MKT-010 illiquidity fallback
- 1.0.0 (2026-02-04): Initial implementation with EMA trend detection
"""

from bots.hydra.strategy import HydraStrategy, TrendSignal, HydraIronCondorEntry

__all__ = [
    "HydraStrategy",
    "TrendSignal",
    "HydraIronCondorEntry",
]
