/**
 * close_reason='EXPIRED' was being read as an EARLY close, which deleted the
 * credit of any side that expired worthless.
 *
 * Variant G, 2026-12-03 E#1: the call side stopped at a $320.00 debit against
 * $117.50 of credit (-$202.50) and the put side EXPIRED WORTHLESS keeping its
 * full $405.00. The entry made +$202.50 before commission, which is exactly
 * what the bot recorded. The card showed **-$207.10** -- the stopped side's
 * loss and nothing else -- because `earlyClosed` was
 * `!!e.early_closed || !!e.close_reason`, and the ordinary 16:00 settlement
 * stamps `close_reason = "EXPIRED"`.
 *
 * Every value below is the real record from
 * data/variant_g/hydra_state.json, not an invention, so these tests fail if
 * the predicate regresses AND describe a state the fleet actually produced.
 *
 * The group `TestTheOldPredicateWasTheDefect` reproduces the old behaviour
 * directly: without it the rest could pass vacuously.
 */
import { describe, it, expect } from "vitest";
import { computeEntryPnl } from "../components/entries/entryPnlModel";
import type { HydraEntry } from "../store/hydraStore";

/** The real G E#1: call stopped, put expired worthless. */
function gEntry1(over: Partial<HydraEntry> = {}): HydraEntry {
  return {
    entry_number: 1,
    entry_time: "2026-12-03T10:45:43.162430-05:00",
    close_reason: "EXPIRED",
    early_closed: false,
    call_side_stopped: true,
    call_side_expired: false,
    call_side_skipped: false,
    put_side_stopped: false,
    put_side_expired: true,
    put_side_skipped: false,
    call_spread_credit: 117.5,
    put_spread_credit: 405.0,
    actual_call_stop_debit: 320.0,
    actual_put_stop_debit: 0.0,
    call_side_stop: 267.5,
    put_side_stop: 655.0,
    open_commission: 2.3,
    close_commission: 2.3,
    ...over,
  } as unknown as HydraEntry;
}

/** The real G E#2: both sides expired worthless, nothing stopped. */
function gEntry2(over: Partial<HydraEntry> = {}): HydraEntry {
  return {
    entry_number: 2,
    entry_time: "2026-12-03T11:15:52-05:00",
    close_reason: "EXPIRED",
    early_closed: false,
    call_side_stopped: false,
    call_side_expired: true,
    call_side_skipped: false,
    put_side_stopped: false,
    put_side_expired: true,
    put_side_skipped: false,
    call_spread_credit: 125.0,
    put_spread_credit: 257.5,
    actual_call_stop_debit: 0.0,
    actual_put_stop_debit: 0.0,
    open_commission: 2.3,
    close_commission: 0.0,
    ...over,
  } as unknown as HydraEntry;
}

/** The predicate exactly as it stood before 2026-12-03. */
function oldEarlyClosed(e: HydraEntry): boolean {
  return !!e.early_closed || !!(e as unknown as { close_reason?: string }).close_reason;
}

describe("an expired side keeps its credit", () => {
  it("G E#1 nets +197.90, not -207.10", () => {
    // -202.50 (call stop) + 405.00 (put expired) - 4.60 commission
    expect(computeEntryPnl(gEntry1()).currentPnl).toBeCloseTo(197.9, 2);
  });

  it("agrees with the bot's own realized_pnl once commission is added back", () => {
    const { currentPnl } = computeEntryPnl(gEntry1());
    const BOT_REALIZED = 202.5; // state: entries[0].realized_pnl
    expect(currentPnl + 2.3 + 2.3).toBeCloseTo(BOT_REALIZED, 2);
  });

  it("G E#2 (both sides expired) keeps both credits", () => {
    // 125.00 + 257.50 - 2.30
    expect(computeEntryPnl(gEntry2()).currentPnl).toBeCloseTo(380.2, 2);
  });

  it("the day total is the sum of the two entries, as the bot reports it", () => {
    const sum =
      computeEntryPnl(gEntry1()).currentPnl + computeEntryPnl(gEntry2()).currentPnl;
    const BOT_DAY_TOTAL = 585.0; // state: total_realized_pnl (gross of commission)
    // commission: E#1 2.30+2.30, E#2 2.30+0.00 = 6.90 (E#2 had no close leg)
    expect(sum + 6.9).toBeCloseTo(BOT_DAY_TOTAL, 2);
  });

  it("is sign-correct: a profitable entry must not render as a loss", () => {
    expect(computeEntryPnl(gEntry1()).currentPnl).toBeGreaterThan(0);
  });
});

describe("TestTheOldPredicateWasTheDefect", () => {
  it("the old predicate called the ordinary expiry an early close", () => {
    expect(oldEarlyClosed(gEntry1())).toBe(true);
    // ...which is what deleted the put credit. Without this the fix is untested.
  });

  it("reproducing the old branch selection yields the reported -207.10", () => {
    const e = gEntry1();
    const early = oldEarlyClosed(e); // true
    const callClosed = early && (e.call_side_stopped || e.call_side_expired);
    const putClosed = early && (e.put_side_stopped || e.put_side_expired);
    const callRealized =
      (e.actual_call_stop_debit ?? 0) > 0
        ? e.call_spread_credit - (e.actual_call_stop_debit as number)
        : 0;
    const putRealized =
      (e.actual_put_stop_debit ?? 0) > 0
        ? e.put_spread_credit - (e.actual_put_stop_debit as number)
        : 0;
    let pnl = 0;
    if (callClosed) pnl += callRealized;
    if (putClosed) pnl += putRealized;
    pnl -= (e.open_commission ?? 0) + (e.close_commission ?? 0);
    expect(pnl).toBeCloseTo(-207.1, 2);
    // and the fixed code must NOT agree with it
    expect(computeEntryPnl(e).currentPnl).not.toBeCloseTo(-207.1, 2);
  });

  it("the error was 409.60 and reversed the sign", () => {
    expect(computeEntryPnl(gEntry1()).currentPnl - -207.1).toBeCloseTo(405.0, 2);
  });
});

describe("a REAL early close still uses the single realized term", () => {
  it("a TP (early_closed) does not double-count a both-flags side", () => {
    // A Brandon TP flips BOTH flags on a side; credit 300, closed for 60.
    const e = gEntry1({
      close_reason: "TP",
      early_closed: true,
      call_side_stopped: true,
      call_side_expired: true,
      call_spread_credit: 300,
      actual_call_stop_debit: 60,
      put_side_stopped: false,
      put_side_expired: false,
      put_side_skipped: true,
      put_spread_credit: 0,
      actual_put_stop_debit: 0,
      close_commission: 0,
      open_commission: 0,
    });
    // single term only: 300 - 60 = 240 (NOT 240 + 300 = 540)
    expect(computeEntryPnl(e).currentPnl).toBeCloseTo(240, 2);
  });

  it("BREACH and EOD_FLATTEN are still treated as early closes", () => {
    for (const reason of ["BREACH", "EOD_FLATTEN", "EXTERNAL"]) {
      const e = gEntry1({ close_reason: reason, actual_put_stop_debit: 0 });
      // put has no confirmed debit -> contributes 0 on the early-closed path,
      // so the result is the stopped call side only. Unchanged from before.
      expect(computeEntryPnl(e).currentPnl).toBeCloseTo(-207.1, 2);
    }
  });

  it("a both-flags side is early-closed even when the reason says EXPIRED", () => {
    // Belt and braces: the double-count hazard is the flag pair, not the string.
    const e = gEntry1({
      close_reason: "EXPIRED",
      early_closed: false,
      put_side_stopped: true,
      put_side_expired: true,
      actual_put_stop_debit: 100,
    });
    // put: single term 405 - 100 = 305; call: stopped, 117.50 - 320 => -202.50
    expect(computeEntryPnl(e).currentPnl).toBeCloseTo(305 - 202.5 - 4.6, 2);
  });
});

describe("untouched behaviour", () => {
  it("a live entry still marks to the spread value", () => {
    const e = gEntry1({
      close_reason: "",
      call_side_stopped: false,
      call_side_expired: false,
      put_side_expired: false,
      call_spread_value: 40,
      put_spread_value: 100,
    });
    // (117.50-40) + (405-100) - 4.60 = 77.50 + 305.00 - 4.60
    expect(computeEntryPnl(e).currentPnl).toBeCloseTo(377.9, 2);
  });

  it("an unconfirmed debit still contributes 0 rather than a phantom profit", () => {
    const e = gEntry1({
      close_reason: "TP",
      early_closed: true,
      actual_call_stop_debit: 0,
      actual_put_stop_debit: 0,
      open_commission: 0,
      close_commission: 0,
    });
    expect(computeEntryPnl(e).currentPnl).toBeCloseTo(0, 2);
  });
});
