"""An emergency-stop command must name the LIVE SEAT, derived — never a literal.

On 2026-11-22 `docs/migration/RUNBOOKS.md` named `hydra_variant_b` as "the live
seat" in EIGHT separate "stop the bot" instructions, including the top-level
*"Stop ALL trading, paper and real money, right now."* The live paper seat moved
to `bl` on 2026-10-09, so every one of those commands stopped the DRY-RUN control
and left the live seat trading — in the document you reach for precisely when you
are unsure what is wrong.

**That was the FOURTH recurrence of one defect**: a fleet list or a stop command
written against the seat that was live when the line was authored.

  1. 2026-09-19  `systemctl stop hydra` — `hydra` is variant A, a dry-run shadow
  2. `ab63407`   the GCS DB backup covered a shadow and not the live seat
  3. 2026-11-16  the GATING nightly audit omitted the live seat entirely
  4. 2026-11-22  these eight runbook stop commands

Fixing the fourth without a gate buys a fifth, so this file is the gate. It
asserts the property that actually matters — *the command stops what trades* —
and it derives the seat from `shared.strategy_taxonomy`, the single source of
truth, rather than hard-coding `"bl"`. A test pinned to the literal would itself
go stale at the next swap and is exactly the bug it is meant to catch.

Scope note: this checks **documentation**, because that is where the defect was
and where nothing else could catch it. The code paths already follow the seat
dynamically via `live_seat_id()`.
"""

from __future__ import annotations

import os
import re
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

RUNBOOKS = "docs/migration/RUNBOOKS.md"
CLAUDE_MD = "CLAUDE.md"

# A `systemctl stop ...` invocation and everything it stops, up to the closing quote.
_STOP_RE = re.compile(r"systemctl stop ([a-z0-9_ \-]+)")


def _live_seat() -> str:
    """The live PAPER seat id, derived from the taxonomy."""
    from shared.strategy_taxonomy import STRATEGIES

    live = [k for k, v in STRATEGIES.items() if getattr(v, "status", "") == "live"]
    assert len(live) == 1, f"expected exactly one live-status strategy, got {live}"
    return live[0]


def _read(rel: str) -> str:
    with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
        return fh.read()


def _stop_commands(text: str) -> list[str]:
    """Every `systemctl stop` unit-list in the document."""
    return [m.group(1).strip() for m in _STOP_RE.finditer(text)]


def _units(cmd: str) -> set[str]:
    return {u for u in cmd.split() if u.startswith("hydra") or u.startswith("calypso")}


def _stop_commands_with_heading(text: str) -> list[tuple[str, str]]:
    """Every `systemctl stop` unit-list paired with its nearest preceding `## ` heading.

    The heading is what lets a PROMOTION runbook legitimately say "stop the
    variant this runbook is about" without re-opening the 2026-11-22 defect.
    That defect's eight commands sat under headings describing GENERAL faults
    ("All orders timing out", "Session stolen by another client") and named a
    stale seat, so heading-scoping would not have excused a single one of them —
    which is the property ``test_mutation_control_...`` below pins.
    """
    out: list[tuple[str, str]] = []
    heading = ""
    for line in text.splitlines():
        if line.startswith("## "):
            heading = line
        for m in _STOP_RE.finditer(line):
            out.append((m.group(1).strip(), heading))
    return out


def _heading_scopes_unit(heading: str, unit: str) -> bool:
    """True when the section is explicitly ABOUT that variant.

    Requires the variant id as a standalone token in the heading (e.g. "variant G"
    or "(B↔C)"), so a heading merely mentioning "variants" cannot match.
    """
    vid = unit.replace("hydra_variant_", "")
    return re.search(rf"(?<![A-Za-z0-9]){re.escape(vid)}(?![A-Za-z0-9])",
                     heading, re.IGNORECASE) is not None


class TestTheLiveSeatIsDerivedNotAssumed:
    def test_the_taxonomy_names_exactly_one_live_seat(self):
        """Everything here rests on this being unambiguous."""
        assert _live_seat()

    def test_the_live_seat_is_a_paper_strategy(self):
        """A `status="live"` that was real money would make every assertion below
        dangerous rather than merely wrong."""
        from shared.strategy_taxonomy import PAPER, STRATEGIES

        assert getattr(STRATEGIES[_live_seat()], "account_kind", None) == PAPER


class TestTheEmergencyStopStopsWhatTrades:
    def test_the_fleetwide_stop_includes_the_live_seat(self):
        """THE REGRESSION. The top-level "stop ALL trading" command must contain
        the live seat's unit, whichever variant currently holds it."""
        seat_unit = f"hydra_variant_{_live_seat()}"
        text = _read(RUNBOOKS)
        # A fleet-wide stop is one that takes down MORE THAN the real-money seat.
        # `systemctl stop hydra_variant_bm` alone is a deliberate narrow action
        # ("stop real money, leave paper as the control") and must not be caught
        # here — selecting on the bm substring alone flagged it, which is how this
        # test first failed.
        fleetwide = [c for c in _stop_commands(text)
                     if "hydra_variant_bm" in _units(c) and len(_units(c)) >= 2]
        assert fleetwide, "no fleet-wide stop command found in RUNBOOKS"
        for cmd in fleetwide:
            assert seat_unit in _units(cmd), (
                f"a 'stop ALL trading' command omits the live seat {seat_unit!r}: "
                f"{cmd!r} — it would stop a shadow and leave the live seat trading"
            )

    @staticmethod
    def _retired_seat_offenders(text: str, seat_unit: str) -> list[str]:
        """Stop commands that name a non-live variant OUT OF SCOPE of their section."""
        offenders = []
        for cmd, heading in _stop_commands_with_heading(text):
            units = _units(cmd)
            variant_units = {u for u in units if u.startswith("hydra_variant_")}
            if not variant_units:
                continue                      # e.g. `systemctl stop hydra` in a quoted warning
            if seat_unit in units:
                continue                      # stops the live seat — fine
            # bm is the real-money seat; a bm-only stop is a legitimate narrow action
            if variant_units <= {"hydra_variant_bm"}:
                continue
            # A runbook ABOUT a variant may stop that variant. Added 2026-12-07 for
            # RB-11 (promote G): a promotion/rollback procedure must be able to stop
            # its own subject, which is not yet the live seat by definition.
            if all(_heading_scopes_unit(heading, u) for u in variant_units):
                continue
            offenders.append(cmd)
        return offenders

    def test_no_stop_command_names_a_retired_seat_as_the_only_target(self):
        """A single-unit stop that names a NON-live variant is the defect: it
        reads as 'stop trading' and stops nothing that trades.

        Exempt: a stop inside a section explicitly ABOUT that variant (a
        promotion or rollback runbook). See ``_stop_commands_with_heading``.
        """
        seat_unit = f"hydra_variant_{_live_seat()}"
        offenders = self._retired_seat_offenders(_read(RUNBOOKS), seat_unit)
        assert not offenders, (
            f"stop command(s) target a non-live variant and not {seat_unit!r}: {offenders}"
        )

    def test_mutation_control_the_2026_11_22_defect_still_fails(self):
        """THE CONTROL for the heading-scope exemption added 2026-12-07.

        Reproduces the original defect — a stale seat named under a GENERAL fault
        heading — and asserts the exemption does not excuse it. Without this, the
        exemption could be widened until the gate is decorative.
        """
        seat_unit = f"hydra_variant_{_live_seat()}"
        stale = "b" if _live_seat() != "b" else "c"
        defect = (
            "## RB-2 — All orders timing out\n"
            "```bash\n"
            f"sudo systemctl stop hydra_variant_{stale}\n"
            "```\n"
        )
        offenders = self._retired_seat_offenders(defect, seat_unit)
        assert offenders, (
            "the heading-scope exemption excused the 2026-11-22 defect — a stale "
            "seat stopped under a general-fault heading must still be an offender"
        )

    def test_a_mixed_stop_is_not_exempted_by_one_scoped_unit(self):
        """`all`, not `any`. A command that stops the section's own variant AND
        some other non-live variant is NOT in scope — the second unit is exactly
        the stale-seat defect, riding along on a legitimate one.

        Pinned directly because RUNBOOKS.md currently contains no such command,
        so the document alone cannot distinguish `all` from `any`: a mutation to
        `any` passed the whole file (verified 2026-12-07). An assertion the
        corpus cannot exercise has to be tested on the predicate.
        """
        seat_unit = f"hydra_variant_{_live_seat()}"
        # Both ids must be NON-live, and DERIVED — the original hardcoded
        # "variant G" as the scoped section and `b` as the stale rider, which
        # silently stopped representing the defect on 2026-12-11 when `g` became
        # the live seat: a stop naming the live seat is legitimately in scope, so
        # the synthetic produced zero offenders and this control failed. Picking
        # the ids from the taxonomy keeps it meaningful across any future swap.
        others = [v for v in ("c", "b", "f", "d", "e", "h")
                  if v != _live_seat()][:2]
        assert len(others) == 2, f"need two non-live variants, got {others}"
        scoped, stale = others
        mixed = (
            f"## RB-99 — Something specific to variant {scoped.upper()}\n"
            f"sudo systemctl stop hydra_variant_{scoped} hydra_variant_{stale}\n"
        )
        # Sanity: the heading really does scope the first unit, or this would
        # pass for the wrong reason (nothing exempted, rather than `all` working).
        assert _heading_scopes_unit(
            f"## RB-99 — Something specific to variant {scoped.upper()}",
            f"hydra_variant_{scoped}",
        ), "the synthetic heading does not scope its own variant — control is void"
        assert self._retired_seat_offenders(mixed, seat_unit), (
            "a stop naming the section's variant AND an unrelated non-live variant "
            "was exempted — the exemption must require EVERY named variant to be "
            "in scope"
        )

    def test_the_exemption_requires_a_standalone_id_in_the_heading(self):
        """A heading that merely says "variants" must not scope anything, or the
        exemption would cover every fleet-wide section in the file."""
        assert not _heading_scopes_unit(
            "## RB-5 — VM deploy broken — rollback", "hydra_variant_g")
        assert not _heading_scopes_unit(
            "## Stop HYDRA + variants", "hydra_variant_g")
        assert _heading_scopes_unit(
            "## RB-11 — Promote variant G (UNDEFINED RISK) to the live paper seat",
            "hydra_variant_g")

    def test_claude_md_emergency_stop_includes_the_live_seat(self):
        """CLAUDE.md carries its own emergency stop; it drifted the same way in
        2026-09-19 (D/E/F/G missing) and 2026-09-28 (H missing)."""
        seat_unit = f"hydra_variant_{_live_seat()}"
        text = _read(CLAUDE_MD)
        wide = [c for c in _stop_commands(text) if len(_units(c)) >= 4]
        assert wide, "no fleet-wide stop command found in CLAUDE.md"
        for cmd in wide:
            assert seat_unit in _units(cmd), (
                f"CLAUDE.md's fleet-wide stop omits the live seat {seat_unit!r}: {cmd!r}"
            )

    def test_every_paper_variant_appears_in_the_claude_md_emergency_stop(self):
        """The 2026-09-19 and 2026-09-28 defects exactly: a command labelled
        'stop everything' that silently left variants running. Derived from the
        taxonomy so a NEW variant fails this until it is added.

        ⚠️ Targets the EMERGENCY stop specifically — identified as the stop
        command that also drops `calypso-broker`, which is what makes it the
        "everything" one. An earlier version of this test took the WIDEST stop
        command in the file instead, and a mutation that removed variant H from
        the emergency stop passed, because the ordinary "stop HYDRA + variants"
        command elsewhere still listed H and covered for it. Checking "some
        command is complete" is not the property; "THE command you reach for in
        an emergency is complete" is.
        """
        from shared.strategy_taxonomy import PAPER, STRATEGIES

        paper = {k for k, v in STRATEGIES.items()
                 if getattr(v, "account_kind", None) == PAPER}
        # variant 'a' is the `hydra` unit, not `hydra_variant_a`
        expected = {("hydra" if v == "a" else f"hydra_variant_{v}") for v in paper}
        emergency = [c for c in _stop_commands(_read(CLAUDE_MD))
                     if "calypso-broker" in _units(c)]
        assert emergency, (
            "no emergency stop found in CLAUDE.md — it is the command that also "
            "stops calypso-broker"
        )
        for cmd in emergency:
            missing = expected - _units(cmd)
            assert not missing, (
                f"CLAUDE.md's emergency stop omits paper variant unit(s) "
                f"{sorted(missing)} — a command labelled 'stop everything' that "
                f"leaves variants running: {cmd!r}"
            )


class TestNoDocCallsARetiredVariantTheLiveSeat:
    DOCS = [RUNBOOKS, CLAUDE_MD, "docs/GO_LIVE_MASTER.md"]

    def test_no_doc_asserts_a_non_live_variant_is_the_live_seat(self):
        """Prose, not commands. "today that is hydra_variant_b (the live paper
        seat)" is how the runbook defect read — a confident, wrong claim.

        Only unqualified present-tense claims count: a line that also carries a
        correction marker is describing the history deliberately.
        """
        seat = _live_seat()
        retired = {k for k in __import__(
            "shared.strategy_taxonomy", fromlist=["STRATEGIES"]
        ).STRATEGIES if k != seat}
        offenders = []
        for rel in self.DOCS:
            for n, line in enumerate(_read(rel).splitlines(), 1):
                low = line.lower()
                if "the live paper seat" not in low and "the live seat" not in low:
                    continue
                # a line that corrects itself is documenting the past on purpose
                if any(w in line for w in ("until 2026-", "CORRECTED", "SUPERSEDED",
                                           "was the live", "said ", "~~", "historical")):
                    continue
                for r in retired:
                    for form in (f"hydra_variant_{r} (the live",
                                 f"variant {r.upper()} is the live",
                                 f"`{r}` is the live"):
                        if form.lower() in low:
                            offenders.append(f"{rel}:{n}: {line.strip()[:110]}")
        assert not offenders, "doc(s) claim a retired variant is the live seat:\n" + "\n".join(offenders)
