# Variant G — Halt Criteria for an UNDEFINED-RISK Seat (blocker G-3)

**Status: ADOPTED 2026-12-07 by the operator (`diogodiasgrilo`).** Thresholds derived by Claude; the
adoption decision and the risk acceptance are the operator's. The approval commit required by §8
follows this one — `flip_g_live.sh` Guard 4 refuses to arm G until it exists.
Closes **G-3** in [`../GO_LIVE_MASTER.md`](../GO_LIVE_MASTER.md) §2-ter, by the same approval-commit
rule as [`LIVE_HALT_CRITERIA.md`](LIVE_HALT_CRITERIA.md) §7.

> ℹ️ **Adopted as drafted — no threshold was changed at adoption.** Recorded because the thresholds
> below are *proposals* the operator accepted verbatim, not numbers they negotiated: if one proves
> badly calibrated in week 1, the fault is in the derivation (§2–§3), which is where to look first.

> **Scope:** variant **G** (`undefined_risk_0dte`, 0DTE SPX naked short strangle) taking the **live
> paper seat** at **1 contract**. Every number below is derived from G's own measured record —
> **73 sessions, 67 traded, 131 entries, 113 stops**, read from `data/variant_g/backtesting.db` on
> 2026-12-07. G has **no `metrics_epoch_date`**, so its full history is valid and needs no epoch
> scoping.

---

## 1. Why B's thresholds cannot be reused — measured, not asserted

`LIVE_HALT_CRITERIA.md` is explicit that its numbers come from **B, a defined-risk IC**. The reason
they do not transfer is one sentence long and it is structural:

> **B's per-side loss is capped by the long wing. G has no wing, so G's per-side loss has no cap.**

B's H1 rests on `pct_of_width × width × 100` = **$200/contract/side** — a true ceiling that holds
even if the stop never fires, because the long leg pays. **That expression is undefined for G**
(`requires_protective_wings = False`; there is no width). G's stop is `max(side_credit, $50) +
buffer` per side (`strangle_strategy.py:_calculate_stop_levels_hydra`) — a **trigger, not a cap**.
Nothing bounds the outcome if it fires late, fills badly, or the market gaps through it.

Applying B's table to G unchanged is not merely imprecise — three of its ten rows are **actively
wrong**, and two would have halted G on day one:

| B rule | What it would do on G | Verdict |
|---|---|---|
| **H3** — halt at ≥3 stops/session | G's cap is `max_entries × 2` = **4 naked sides**. **4-of-4 stopped occurred in 7 of 73 sessions (9.6%)**, and ≥3 in 15 (20.5%) | **Does not transfer** — this is a normal bad day for G, not an anomaly |
| **H4** — halt at ≥4 consecutive stop-days | G's **longest stop streak is 14 sessions** (2026-11-06 → 11-25); B's paper max was 3 | **Does not transfer** — would halt G permanently and immediately |
| **H6** — "naked short detected → halt" | G is naked **by design**, every entry, every day | **Meaningless as written** — must be restated (GH7) |
| **H2** — week-1 cumulative ≤ −$600 | G's worst 5-session window is **−$2,437.30**; max drawdown **−$2,902.70** | Right shape, wrong magnitude |

**The operative finding: G gets no count-based hard halt.** B's H3/H4 count stops because B has 14
sides a day and stopping 3 is unusual. G has 4 and routinely stops all of them — the count carries
almost no information. G's hard halts must be **dollar-** and **integrity-**based.

---

## 2. What IS structural for G

Only two quantities are known before entry and do not move as the sample grows:

**(a) The per-side stop trigger.** `max(side_credit, $50) + buffer`, so the loss *at the trigger* is
≈ the **buffer** whenever the side's credit clears the $50 `MIN_STOP_LEVEL` floor. From
`config_variant_g.json` `vix_regime`, per contract:

| VIX zone | call buffer | put buffer | max entries | max naked sides |
|---|---|---|---|---|
| 0 — < 18 | $75 | $175 | 2 | 4 |
| 1 — 18–22 | $150 | **$250** | 2 | 4 |
| 2 — 22–28 | $100 | $150 | 2 | 4 |
| 3 — ≥ 28 | $75 | $175 | 1 | 2 |

**Worst-case loss at trigger = $250/contract/side** (zone-1 put).

ℹ️ **Where the $50 floor DOES bind, and why it does not change that number.** The floor bites when a
side's credit is under $50/contract, which the configured minimums allow in **zone 2 calls
(`min_call_credit` $0.30 = $30)** and **zone 3 (calls $30, puts $40)** — and MKT-029's fallback can
admit $0.05 less still. There the loss at trigger is `$50 + buffer − credit`, i.e. *more* than the
buffer: a zone-2 call at $30 credit stops at $150 for a **$120** loss against a $100 buffer. But every
floor-bound case sits in a low-buffer zone, so all of them come in **below** the zone-1 put's $250,
which remains the worst case and the basis for GH2. Stated because an earlier draft of this section
claimed the floor "in practice does not" bind, which is wrong for two of the four zones.

**(b) The side count ceiling.** 4 naked sides below VIX 28, 2 above.

Everything else — above all **how much worse than the trigger the exit actually prints** — is
execution, and must be measured.

---

## 3. The measured record (n = 113 stops, 73 sessions)

### 3.1 Every single stop cost more than its trigger

| side | n | mean loss | worst loss | mean overshoot | worst overshoot | stops over trigger |
|---|---|---|---|---|---|---|
| call | 63 | −$144.73 | **−$487.50** | $41.64 | $412.50 | **63 / 63** |
| put | 50 | −$239.67 | −$415.00 | $51.17 | $183.50 | **50 / 50** |

**113 of 113 stops filled worse than the level that triggered them.** Mean ratio **1.156×**; 5 over
1.5×; 3 over 2×; one at **3.2×** (2026-09-24, call, trigger $187.50 → debit $600.00). **All four of
the worst overshoot ratios are call-side** — the upside is where a naked short runs.

This is the quantity with no analogue in B's document, and it is the one that matters: for B the
overshoot is absorbed by the wing, for G it is absorbed by the account.

### 3.2 Session loss tracks sides stopped, monotonically

| naked sides stopped | sessions | worst session |
|---|---|---|
| 1 | 15 | −$71.90 |
| 2 | 23 | −$366.70 |
| 3 | 8 | −$801.50 |
| **4 (saturated)** | **7** | **−$1,191.30** |

The marginal cost of a stopped side at the worst observed is ≈ **−$300**. This ladder is the basis
for GH2 below.

### 3.3 GH3 is a stop-FAILURE backstop, and its expected firing rate is ZERO

Measured over **all 131 entries / 261 sides**, peak unrealized loss per side
(`MAX(spread_value) − side_credit`, from `spread_snapshots` joined to `trade_entries`):

| | peak unrealized LOSS per side |
|---|---|
| worst ever | **$302.50** (2026-11-10 E#1 put) |
| at the $1,000 threshold | **0 of 131 entries fire** |
| at $600 | 0 |

**Zero is the correct answer, and it is structural rather than lucky.** The per-side stop triggers at
`credit + buffer`, so the loss *at the trigger* is ≈ the buffer — **$75–$250**. A side physically
cannot accumulate $1,000 of unrealized loss unless the stop **failed to execute**: broker down, order
rejected, `orders` breaker open. GH3 is therefore **not** an adverse-move trigger (the stop is that);
it is the backstop for the stop itself, and the measured $302.50 peak is just buffer plus sampling
jitter.

🔴 **The trap, and why this section exists: `entry_mae_mfe.mae_value` is NOT a loss.** "Max Adverse
Excursion" reads like "worst loss", but the column holds `MAX(spread_value)` — the worst
**cost-to-close** — and `mfe_value` holds `MIN(spread_value)`. On a *credit* structure the two differ
by the whole credit. Worked example, 2026-11-19 E#1 put:

| | |
|---|---|
| `put_credit` | $1,555.00 |
| `mae_value` = `MAX(put_spread_value)` | $1,625.00 |
| **actual worst unrealized loss** | **$70.00** |
| stop `trigger_level` / `actual_debit` / `net_pnl` | $1,705 / $1,750 / **−$195** |

Reading `mae_value` as a loss would say that side was $1,625 under water when it was $70 under water
on a day it collected $1,555 of premium. **A GH3 written on cost-to-close instead of loss would have
fired on 6 put sides** (`mae_value ≥ $1,000`), every one of them a *healthy high-credit day* — a pure
false-alarm generator — while still missing the real hazard. That is the defect this project has
recorded repeatedly in other guises (GEX printing strikes into a contracts slot; "SPX DELAYED" about
a SPY quote): **the number was right, the unit was wrong.** An earlier draft of GH3 said
"cost-to-close"; it is corrected above.

⚠️ **Consequence for monitoring:** a detector that has never fired is indistinguishable from a broken
one. GH3's alert-only implementation therefore logs its armed threshold at startup and is pinned by
tests that make it fire, rather than resting on production silence as evidence it works.

### 3.4 Session and run statistics

```
73 sessions · 67 traded · 1 contract · no metrics epoch
  net                     +$3,922.55        mean/traded day   +$58.55     median  +$111.00
  losing sessions          28 / 73          p5  -$784.19      p10  -$669.58
  WORST session           -$1,191.30        2026-11-04 (4 sides, both puts)
  max drawdown            -$2,902.70        peak 2026-11-13 -> trough 2026-11-19
  worst 5-session window  -$2,437.30        2026-11-16 .. 2026-11-20
  max consecutive losing sessions      4    2026-09-29 .. 2026-10-02
  max consecutive sessions with a stop 14   2026-11-06 .. 2026-11-25
  peak margin utilisation             1.05%
```

⚠️ **73 sessions of a naked strangle have not sampled a gap.** The worst day is −$1,191 at 1
contract on a 0DTE position that is flat by the close every day. These thresholds bound *operational*
damage; **nothing here has measured G's tail**, and unlike B there is no structural ceiling standing
behind them. §7 says what that means.

---

## 4. HARD HALT — stop trading immediately (GH-series)

Any one. Halting is `systemctl stop hydra_variant_g` — **never `kill`** (§6).

| # | Trigger | Threshold (1 contract) | Derivation |
|---|---|---|---|
| **GH1** | A stopped side's debit exceeds **2× its own trigger level** | ratio, any side | **Self-normalising and structural** — a ratio to a number the bot committed to *before* entry, so it is independent of zone, credit and side, and **does not move as the sample grows**. It asks the only question that matters for a naked short: did the exit contain the position? Measured: **3 of 113 (2.7%)** — 3.2×, 2.88×, 2.16×, all call-side. |
| **GH2** | Realized loss in one session | **≤ −$900** | **Structural, from §2:** 3 tolerated sides × $250 worst-zone buffer = $750, plus the **measured** mean overshoot ($46 × 3 = $138) = $888 → −$900. Deliberately **not** "k × worst observed", the definition `LIVE_HALT_CRITERIA.md` §2 records as *guaranteed* to break. Measured: breached by **2 of 73** sessions — −$1,191.30 (2026-11-04) and −$923.80 (2026-11-16), both inside the same mid-November drawdown. |
| **GH3** | An **open** naked side's unrealized **LOSS** — `cost_to_close − credit_received_for_that_side` — exceeds | **−$1,000** | The manual override for when the stop is **not working**. ≈ 4× the worst-zone buffer and ≈ 2× the worst realized side (−$487.50). Do not wait for the stop; flatten that side through the broker. **No B analogue** — B's wing makes it unnecessary. ⚠️ **Read the quantity exactly: LOSS, not cost-to-close.** See §3.4. |
| **GH4** | Cumulative realized loss, week 1 | **≤ −$1,800** | 2 × GH2: two GH2-class sessions in one week is a week unlike anything in the record. Measured: **2 of 69** rolling 5-session windows would have breached — −$2,437.30 (11-16..11-20) and −$2,164.40 (11-13..11-19) — which are **overlapping views of one episode**, not two independent bad weeks. |
| **GH5** | Margin utilisation during RTH | **> 25%** | ≈ 24× the measured peak (**1.05%**). A naked short's requirement expands as it goes against you; crossing this means the broker is repricing the risk far beyond anything observed. Read `margin_utilization_pct` on `trade_entries`, or broker `/health`. |
| **GH6** | SPX moves beyond the short strike on **both** sides in one session | any | **Measured: ALL SIX of G's worst sessions stopped both a call AND a put side** (11-04, 11-16, 10-08, 09-24, 11-17, 09-16), and five of the six stopped all four sides. A two-sided breach means the day whipsawed through both naked legs, which is G's characteristic bad day — and there is no wing on either side to bound it. This is a *descriptive* trigger, not a dollar one: it can fire before the loss reaches GH2. |
| **GH7** | Open naked quantity **disagrees with the broker**, or a side is short a quantity we did not place | any unreconciled | **Replaces B's H6** ("naked short detected"), which is vacuous here. For G the hazard is not *that* it is naked but that it is naked **by an amount we did not intend** — the 2026-10-08 class of defect (`naked_short_from_failed_stop_close`). ⚠️ IBKR position reads lag a fill ~20s; confirm before acting. |
| **GH8** | `CRITICAL_INTERVENTION` alert | any | by definition operator-required |
| **GH9** | `orders` circuit breaker OPEN | **> 2 min during RTH** | **Tighter than B's H7 (5 min) on purpose.** You cannot exit a position you cannot send orders for, and for G that position has no cap. |
| **GH10** | Broker session down during RTH | **> 5 min** | **Tighter than B's H8 (15 min).** Same reason as GH9. Restart `calypso-broker`; if it will not hold a session, **flatten** — do not leave naked shorts unmanaged. |
| **GH11** | ARGUS `FAIL` | 3 consecutive cycles (~45 min) | unchanged from B's H9 |

**Deliberately absent: a stop-COUNT halt.** See §1 — it is not a transferable trigger for a
structure that saturates at 4 sides and routinely does.

### Enforcement: MANUAL, same as B — but the reasoning is different

`LIVE_HALT_CRITERIA.md` §2-bis measured that a same-day halt is near-inert for **B** because B
places every entry by 12:45, leaving nothing for the halt to block. **That argument does not carry
over**, and the reason is in G's favour: G's entries are also early (10:45 / 11:15 effective), so a
same-day *entry* halt is equally inert — but G's exposure is **not** bounded after the last entry,
so the criterion that matters for G is **GH3, which is a flatten instruction, not an entry block**.

Automating GH3 is the one item here with a real case for being in code rather than in a runbook.
**It is deliberately NOT automated in this draft** — un-stubbing a risk control as part of a
promotion is two changes at once, and the hook (`_is_daily_loss_limit_reached()`) has a measured
history of being wrong to automate. Proposed as a follow-up with its own counterfactual, per the
same rule §2-bis applied to B.

---

## 5. SOFT REVIEW — do not halt, read the day carefully

- Any session worse than **−$670** (G's measured p10)
- **4-of-4 sides stopped** — normal-but-bad (9.6% of sessions); read it, don't halt on it
- Three or more consecutive losing sessions (measured max: 4)
- Any stopped side overshooting its trigger by **> 1.5×** (measured: 5 of 113)
- Any `BROKER-RECONCILE` drift not explained by 0DTE settlement timing — ⚠️ and note that a day
  with `entries_failed > 0` downgrades `LEG-FATE` to `UNRELIABLE` (see CLAUDE.md)
- Realized P&L diverging from `verify_pnl_vs_account.py` by **> $50** cumulative

---

## 6. Halt procedure

```bash
# STOP TRADING
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot \
  --command="sudo systemctl stop hydra_variant_g"
```

- **Never `kill`/`pkill`** — `Restart=always` brings it back in 30s.
- **Stopping the unit does NOT close open positions**, and for G those positions are naked. If the
  halt is for risk (GH1/GH2/GH3/GH6/GH7), **flatten explicitly through the broker**. For a
  defined-risk IC "leave it to expiry" is a bounded choice; for G it is not.
- Target: **< 30 seconds from decision to stopped, from any location.**

---

## 7. What this does NOT protect against

- **The tail — and for G this is not a formality.** B's wing means B's worst case is knowable
  arithmetic. G's worst case is a gap, and **73 sessions have not contained one.** Every number in
  §4 is calibrated against a record whose worst day is −$1,191; a 1987- or Feb-2018-class move on a
  naked 0DTE strangle is a multiple of that, and no threshold in this document would prevent it —
  they would merely be breached on the way past.
- **Sizing is the only real control on an uncapped structure.** Hold **1 contract**. The scaling
  rule from `LIVE_HALT_CRITERIA.md` applies (every dollar threshold is per contract) but should be
  applied *more* conservatively here, not less.
- **Simulated fills.** G's +$3,922.55 was earned on dry-run fills. Given 113/113 stops already
  overshoot in simulation, real fills are likely **worse**, and the overshoot is exactly where G's
  undefined risk is realised.
- **Event days.** See blocker **G-1** — resolved separately in `GO_LIVE_MASTER.md` §2-ter.

---

## 8. Approval record (operator action — NOT Claude's)

```bash
git commit --allow-empty -m "approved: variant G halt criteria for the live paper seat $(date +%Y-%m-%d)

Approver: <name>
G halt criteria: docs/migration/G_HALT_CRITERIA.md @ <sha>
Acknowledged: G is UNDEFINED RISK. No threshold here caps a gap; sizing does."
```

**This document was a draft until that commit existed.** Claude derived the thresholds; only the
operator can adopt them.

✅ **Adopted 2026-12-07.** The operator instructed Claude, in session, to make the approval commit on
their behalf. The commit therefore records `diogodiasgrilo` as **approver of record** and states that
Claude authored it on instruction. That distinction is deliberate: the git author is Claude, the
approver is the operator, and an auditor should see both rather than a commit that implies the
operator typed it themselves.
