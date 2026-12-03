/** Per-entry P&L maths for an iron-condor / strangle entry card.
 *
 * Split out of EntryCard.tsx (2026-12-03) so it can be unit-tested: a module
 * exporting BOTH a component and a plain function breaks react-refresh, which
 * is the same reason icEntryModel.ts exists. The function is otherwise the one
 * that lived in EntryCard, with the `earlyClosed` predicate corrected --
 * see THE 2026-12-03 FIX below.
 *
 * ─── THE 2026-12-03 FIX: close_reason='EXPIRED' IS NOT AN EARLY CLOSE ──────
 * `earlyClosed` was `!!e.early_closed || !!e.close_reason`. At the 16:00 close
 * the bot stamps `close_reason = "EXPIRED"` on the ORDINARY expiry
 * (strategy.py:16163/16201) -- which is truthy, so EVERY settled entry was
 * treated as early-closed. Early-closed sides only book a realized amount when
 * a closing debit was actually confirmed (the deliberate 2026-08-19 guard
 * against asserting a phantom profit from `actual_*_stop_debit == 0`), and a
 * side that EXPIRED WORTHLESS has no debit by definition -- so its credit was
 * dropped to $0.
 *
 * Measured on variant G, 2026-12-03 E#1 (one side stopped, one expired):
 *   call: credit $117.50, stop debit $320.00  -> -$202.50
 *   put : credit $405.00, EXPIRED worthless   -> +$405.00  (was counted as $0)
 *   commission $4.60
 *   card showed -$207.10; the bot's own realized_pnl was +$202.50.
 * A $409.60 error on one card, and it reversed the SIGN. The day total was
 * right throughout (it reads the bot's `total_realized_pnl`), so the card
 * contradicted the total sitting directly above it.
 *
 * The guard is still needed for a real early close: a Brandon TP / GEX-breach
 * flips BOTH `*_side_expired` AND `*_side_stopped` on a side, and running the
 * expired (+credit) and stopped (-loss) branches together double-counts. So
 * the predicate now excludes only 'EXPIRED', and -- belt and braces -- a side
 * carrying BOTH flags is treated as early-closed whatever the reason string
 * says, because that double-flag IS the hazard the guard exists for. Encoding
 * the hazard rather than a list of reason strings means a future close path
 * cannot reintroduce the double-count by inventing a new `close_reason`.
 */

import type { HydraEntry } from "../../store/hydraStore";

export function computeEntryPnl(e: HydraEntry) {
  // A Brandon TP / GEX-breach early-close flips BOTH *_side_expired AND
  // *_side_stopped (a generic "side closed" marker). Running both the expired
  // (+credit) and stopped (-loss) branches double-counts — for E#1's
  // negative-credit call this produced a wrong +$128.10 (true +$390.60). An
  // early-closed side has a SINGLE realized P&L = credit - close_cost; we use
  // actual_*_stop_debit as the close-cost mark (the exact fill-based cost lives
  // in the backend/DB trade_stops). The stopped/expired branches below are
  // gated per side (!callEarly / !putEarly) so a TP runs ONLY the single
  // early-closed term.
  // `close_reason` ALONE is not evidence of an early close -- 'EXPIRED' is the
  // ordinary 16:00 settlement stamp. See THE 2026-12-03 FIX in the file header.
  const earlyClosed =
    !!e.early_closed || (!!e.close_reason && e.close_reason !== "EXPIRED");
  // The actual hazard the guard exists for: ONE side carrying both flags.
  const callBothFlags = !!e.call_side_stopped && !!e.call_side_expired;
  const putBothFlags = !!e.put_side_stopped && !!e.put_side_expired;
  const callEarly = earlyClosed || callBothFlags;
  const putEarly = earlyClosed || putBothFlags;

  const callActive = !e.call_side_stopped && !e.call_side_skipped && !e.call_side_expired;
  const putActive = !e.put_side_stopped && !e.put_side_skipped && !e.put_side_expired;
  const callStopped = e.call_side_stopped && !callEarly;
  const putStopped = e.put_side_stopped && !putEarly;
  const callExpired = e.call_side_expired && !callEarly;
  const putExpired = e.put_side_expired && !putEarly;
  const callClosed = callEarly && (e.call_side_stopped || e.call_side_expired);
  const putClosed = putEarly && (e.put_side_stopped || e.put_side_expired);
  // Realized for an early-closed side: credit kept minus the cost to close.
  // 2026-08-19 (review finding): `actual_*_stop_debit` defaults to 0.0 both
  // when a close was genuinely free AND when the real fill price simply
  // wasn't captured (IBKR has no deferred-correction retry for this path,
  // unlike the old Saxo-era fill-lookup) — the two cases are indistinguishable
  // from this field alone. Assuming "0 debit = free close" in that second case
  // silently shows a phantom profit on a side that may have closed at a real
  // loss. Mirror icEntryView.tsx's resolveSide() guard (`debit != null &&
  // debit > 0`): only credit the realized amount when a real debit was
  // actually confirmed; otherwise contribute $0 rather than assert a number
  // that can't be backed up. This can UNDER-state a genuine win (self-evident
  // as an odd $0 on an otherwise-favorable close) but can never OVER-state
  // one — the safer direction for a dollar figure a trader relies on.
  const callDebitConfirmed = (e.actual_call_stop_debit ?? 0) > 0;
  const putDebitConfirmed = (e.actual_put_stop_debit ?? 0) > 0;
  const callRealized = callDebitConfirmed ? e.call_spread_credit - e.actual_call_stop_debit! : 0;
  const putRealized = putDebitConfirmed ? e.put_spread_credit - e.actual_put_stop_debit! : 0;

  // Max profit = credit from sides that can still expire worthless
  let maxProfit = 0;
  if (callActive) maxProfit += e.call_spread_credit;
  if (putActive) maxProfit += e.put_spread_credit;
  // Expired sides already earned their credit
  if (callExpired) maxProfit += e.call_spread_credit;
  if (putExpired) maxProfit += e.put_spread_credit;
  // Early-closed (TP/breach) sides: single realized term.
  if (callClosed) maxProfit += callRealized;
  if (putClosed) maxProfit += putRealized;

  // Stopped sides: actual loss (or theoretical fallback) + surviving long value + salvage revenue
  if (callStopped) {
    const actualDebit = e.actual_call_stop_debit ?? 0;
    const loss = actualDebit > 0
      ? Math.max(0, actualDebit - e.call_spread_credit)
      : Math.max(0, e.call_side_stop - e.call_spread_credit);
    maxProfit -= loss;
    maxProfit += (e.call_long_value ?? 0) + (e.call_long_sold_revenue ?? 0);
  }
  if (putStopped) {
    const actualDebit = e.actual_put_stop_debit ?? 0;
    const loss = actualDebit > 0
      ? Math.max(0, actualDebit - e.put_spread_credit)
      : Math.max(0, e.put_side_stop - e.put_spread_credit);
    maxProfit -= loss;
    maxProfit += (e.put_long_value ?? 0) + (e.put_long_sold_revenue ?? 0);
  }

  // Current P&L = credit earned so far minus cost-to-close active sides
  let currentPnl = 0;
  // Active sides: credit minus current spread value
  if (callActive) currentPnl += e.call_spread_credit - (e.call_spread_value ?? 0);
  if (putActive) currentPnl += e.put_spread_credit - (e.put_spread_value ?? 0);
  // Expired sides: full credit kept
  if (callExpired) currentPnl += e.call_spread_credit;
  if (putExpired) currentPnl += e.put_spread_credit;
  // Early-closed (TP/breach) sides: single realized term (no double-count).
  if (callClosed) currentPnl += callRealized;
  if (putClosed) currentPnl += putRealized;
  // Stopped sides: actual loss (or theoretical fallback) + long leg recovery
  if (callStopped) {
    const actualDebit = e.actual_call_stop_debit ?? 0;
    currentPnl -= actualDebit > 0
      ? Math.max(0, actualDebit - e.call_spread_credit)
      : Math.max(0, e.call_side_stop - e.call_spread_credit);
    currentPnl += (e.call_long_value ?? 0);
    currentPnl += (e.call_long_sold_revenue ?? 0);
  }
  if (putStopped) {
    const actualDebit = e.actual_put_stop_debit ?? 0;
    currentPnl -= actualDebit > 0
      ? Math.max(0, actualDebit - e.put_spread_credit)
      : Math.max(0, e.put_side_stop - e.put_spread_credit);
    currentPnl += (e.put_long_value ?? 0);
    currentPnl += (e.put_long_sold_revenue ?? 0);
  }

  // Subtract commission for NET P&L (consistent with TODAY card)
  const commission = (e.open_commission ?? 0) + (e.close_commission ?? 0);
  currentPnl -= commission;
  maxProfit -= commission;

  return { currentPnl, maxProfit };
}

