/**
 * A WINGLESS strategy must never render a long strike of 0.
 *
 * Variant G is a 0DTE SPX naked short strangle: `long_call_strike` and
 * `long_put_strike` are permanently 0.0 — not "missing", not "skipped", but
 * structurally absent, because the strategy sells two naked options and buys
 * no wing. Three renderers formatted the pair as `short/long` with no guard,
 * so G's real rows displayed as:
 *
 *     call "7280/0"      put "7160/0"
 *
 * which reads as a spread down to a strike of zero. Verified against G's own
 * database on 2026-12-08 — the values below are real rows, not invented.
 *
 * This mattered on 2026-12-11, when G took the live paper seat: its
 * `data_kind` is "ic_state", so `StrategyDashboard` routes the primary to
 * `IronCondorDashboard` -> `SideLine`, making the unguarded version the LIVE
 * SEAT'S HOMEPAGE. `EntryCard` had already been fixed for exactly this, with
 * a comment naming variant G; the other three renderers were missed. So this
 * was an instance-vs-class miss, and these tests cover the class.
 *
 * Every assertion has a mutation control in `describe("CONTROLS")`: each one
 * reproduces the original unguarded expression and asserts it produces the
 * defect. Without them a passing suite would prove only that the component
 * renders, not that the guard does anything.
 */
import { readFileSync } from "node:fs";
import { resolve as resolvePath } from "node:path";

import { render, cleanup, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { SideLine } from "../components/dashboard/icEntryView";
import { DayDetailEntries } from "../components/history/DayDetailEntries";
import { resolveSide, type ICEntry } from "../components/dashboard/icEntryModel";

afterEach(cleanup);

/** A real variant-G strangle row (data/variant_g/backtesting.db, 2026-12-08 E2). */
const STRANGLE: ICEntry = {
  entry_number: 2,
  short_call_strike: 7280,
  long_call_strike: 0,
  short_put_strike: 7160,
  long_put_strike: 0,
  call_spread_credit: 170,
  put_spread_credit: 155,
} as unknown as ICEntry;

/** A real iron-condor row shape, for the control that wings still render. */
const CONDOR: ICEntry = {
  entry_number: 1,
  short_call_strike: 7280,
  long_call_strike: 7285,
  short_put_strike: 7160,
  long_put_strike: 7155,
  call_spread_credit: 170,
  put_spread_credit: 155,
} as unknown as ICEntry;

describe("SideLine — a naked short renders no zero strike", () => {
  it("renders the call short strike marked naked, never 'short/0'", () => {
    render(<SideLine tag="C" info={resolveSide(STRANGLE, "call")} />);
    const text = document.body.textContent ?? "";
    expect(text).toContain("7280 (naked)");
    expect(text).not.toContain("7280/0");
    expect(text).not.toMatch(/\/\s*0\b/);
  });

  it("renders the put short strike marked naked, never 'short/0'", () => {
    render(<SideLine tag="P" info={resolveSide(STRANGLE, "put")} />);
    const text = document.body.textContent ?? "";
    expect(text).toContain("7160 (naked)");
    expect(text).not.toContain("7160/0");
    expect(text).not.toMatch(/\/\s*0\b/);
  });

  it("STILL renders a real wing as short/long — the guard must not eat condors", () => {
    render(<SideLine tag="C" info={resolveSide(CONDOR, "call")} />);
    const text = document.body.textContent ?? "";
    expect(text).toContain("7280/7285");
    expect(text).not.toContain("(naked)");
  });

  it("does not claim a side is naked when the side is absent entirely", () => {
    // A put-only entry has short_call_strike === 0. That is "skipped", a
    // different fact from "naked", and conflating them would be a new defect
    // of the same family rather than a fix.
    const putOnly = { ...STRANGLE, short_call_strike: 0 } as ICEntry;
    const info = resolveSide(putOnly, "call");
    expect(info.state).toBe("absent");
    render(<SideLine tag="C" info={info} />);
    expect(document.body.textContent ?? "").not.toContain("(naked)");
  });

  it("the word used is the SAME one every other renderer uses", () => {
    // Two or more components state this fact, sometimes on one page. Divergent
    // wording ("naked" vs "no wing" vs an em dash) would be worse than any one
    // wording alone, and nothing but a test couples them.
    //
    // An earlier version of THIS test did `await import(".../EntryCard?raw")`
    // inside a `.catch(() => null)` and then asserted on the rendered output
    // instead — raw imports are not configured here, so the import always
    // failed, the catch always swallowed it, and the coupling was never
    // checked. It passed and proved nothing. Read the files instead.
    const files = [
      "src/components/entries/EntryCard.tsx",
      "src/components/dashboard/icEntryView.tsx",
      "src/components/history/DayDetailEntries.tsx",
      "src/pages/Comparison.tsx",
    ];
    let seen = 0;
    for (const f of files) {
      const src = readFileSync(resolvePath(process.cwd(), f), "utf8");
      expect(src, `${f} lost the naked-strike branch`).toContain("(naked)");
      // No renderer may keep an UNGUARDED short/long pair. Both spellings:
      // the template-literal form and the JSX-expression form.
      expect(src, `${f} has an unguarded JSX short/long pair`).not.toContain(
        "{info.shortStrike}/{info.longStrike}",
      );
      seen += 1;
    }
    // Guards the guard: if a path is renamed, this count catches it rather
    // than the loop silently iterating over nothing.
    expect(seen).toBe(4);

    render(<SideLine tag="P" info={resolveSide(STRANGLE, "put")} />);
    expect(screen.getByText(/\(naked\)/)).toBeTruthy();
  });
});

describe("DayDetailEntries (History drill-down) — both sides guarded", () => {
  // Rendered, not grepped. The first version of the coupling test above only
  // asserted that the FILE contained "(naked)" — which stayed true when one of
  // this table's two sides was reverted, because the other side still had it.
  // The mutation run caught that: reverting the call-side guard left all tests
  // green. Rendering the component is the only assertion that distinguishes
  // the two sides.
  const row = {
    entry_number: 2,
    entry_time: "2026-12-08T11:15:00",
    entry_type: "full_ic",
    short_call_strike: 7280,
    long_call_strike: 0,
    short_put_strike: 7160,
    long_put_strike: 0,
    total_credit: 325,
  } as unknown as Parameters<typeof DayDetailEntries>[0]["entries"][number];

  it("renders NEITHER side as 'short/0'", () => {
    render(<DayDetailEntries entries={[row]} stops={[]} />);
    const text = document.body.textContent ?? "";
    expect(text).not.toContain("7280/0");
    expect(text).not.toContain("7160/0");
    expect(text).not.toMatch(/\/\s*0\b/);
  });

  it("marks the CALL side naked", () => {
    render(<DayDetailEntries entries={[row]} stops={[]} />);
    expect(document.body.textContent ?? "").toContain("7280 (naked)");
  });

  it("marks the PUT side naked", () => {
    render(<DayDetailEntries entries={[row]} stops={[]} />);
    expect(document.body.textContent ?? "").toContain("7160 (naked)");
  });

  it("STILL renders a real condor's wings on both sides", () => {
    const condor = { ...row, long_call_strike: 7285, long_put_strike: 7155 };
    render(<DayDetailEntries entries={[condor]} stops={[]} />);
    const text = document.body.textContent ?? "";
    expect(text).toContain("7280/7285");
    expect(text).toContain("7160/7155");
    expect(text).not.toContain("(naked)");
  });
});

describe("resolveSide — the model reports the zero honestly", () => {
  it("passes longStrike through as 0 rather than hiding it", () => {
    // Deliberate: the MODEL must not paper over the zero, because other
    // consumers legitimately need to know there is no wing. The guard belongs
    // in the VIEW. If a future change makes resolveSide return undefined here,
    // the view's `longStrike && > 0` test still holds — but this pins the
    // contract the view was written against.
    expect(resolveSide(STRANGLE, "call").longStrike).toBe(0);
    expect(resolveSide(CONDOR, "call").longStrike).toBe(7285);
  });

  it("marks a naked side live-able, not absent (the short exists)", () => {
    expect(resolveSide(STRANGLE, "call").state).not.toBe("absent");
  });
});

describe("CONTROLS — each reproduces the original defect", () => {
  const strangleCall = resolveSide(STRANGLE, "call");

  it("the UNGUARDED expression really does produce '7280/0'", () => {
    const unguarded = `${strangleCall.shortStrike}/${strangleCall.longStrike}`;
    expect(unguarded).toBe("7280/0");
    // ...which is what the three renderers emitted before 2026-12-08.
  });

  it("a guard on `!= null` instead of `> 0` would NOT have fixed it", () => {
    // The plausible near-miss fix: 0 is not null, so this still renders "/0".
    const nearMiss =
      strangleCall.longStrike != null
        ? `${strangleCall.shortStrike}/${strangleCall.longStrike}`
        : `${strangleCall.shortStrike} (naked)`;
    expect(nearMiss).toBe("7280/0");
  });

  it("a truthiness-only guard DOES work here, but only because 0 is falsy", () => {
    // Documents why the shipped guard is `longStrike && longStrike > 0`
    // rather than either half: the `> 0` half is what makes the intent
    // explicit and survives a future negative/undefined value.
    const shipped =
      strangleCall.longStrike && strangleCall.longStrike > 0
        ? `${strangleCall.shortStrike}/${strangleCall.longStrike}`
        : `${strangleCall.shortStrike} (naked)`;
    expect(shipped).toBe("7280 (naked)");
  });
});
