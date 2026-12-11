#!/usr/bin/env bash
# One-shot manual SWAP of the live PAPER seat from variant bl -> variant G.
#
#   bl (hydra_variant_bl): dry_run false->true, alerts true->false
#   G  (hydra_variant_g) : dry_run true->false, alerts false->true,
#                          + the undefined-risk acknowledgement,
#                          + fomc_announcement_skip -> true   (blocker G-1)
#   Everything else      : NOT touched.
#
# ── WHY THIS IS A SWAP AND NOT AN ADDITION ────────────────────────────────────
# G and bl both anchor to 8 delta on the SAME shared paper account, and on 42%
# of shared sessions they picked the SAME short strike (measured 2026-12-07;
# e.g. both chose P 7175 on 12-07). IBKR merges positions at the same
# (conid, side) and bl reconciles on (conid, quantity), so two live seats
# sharing a strike would show inflated quantity and misdirect stop closes.
# There can be exactly ONE live paper seat. bl MUST be demoted first.
#
# ── WHAT MAKES G DIFFERENT FROM EVERY PRIOR FLIP ──────────────────────────────
# G is the fleet's only UNDEFINED-RISK strategy: two naked shorts, no protective
# wings, NO LOSS CAP. `dry_run=false` alone cannot arm it (StrangleStrategy's
# two-key gate); sizing is capped at 1 contract in code, because sizing is the
# only real control on an uncapped structure (G_HALT_CRITERIA.md §7).
#
# OPERATOR-RUN (manual), as root, AFTER the close + after-hours settlement, on a
# day that is neither an FOMC announcement day nor T+1. There is intentionally
# NO auto-flip timer. Idempotent.
#
# Halt criteria: docs/migration/G_HALT_CRITERIA.md  (GH1-GH11)
# Rollback:      scripts/flip_g_rollback.sh         (flatten G first)
#
# ── REHEARSAL: flip_g_live.sh --check ─────────────────────────────────────────
# Runs every guard READ-ONLY and returns BEFORE the first mutation, printing a
# per-guard verdict. Added 2026-12-08 because there was no way to learn that a
# guard would abort except by running the real flip at 22:45 on flip night --
# and two guards had already had to be corrected for exactly that (Guard 2's
# RTH sequencing trap, Guard 6's missing taxonomy row). Needs root, like the
# flip itself, because the guards probe through `runuser`.
#
# --check differs from the real run in ONE way, deliberately: a failing guard is
# RECORDED and the remaining guards still run, so one rehearsal names every
# blocker instead of only the first. Nothing downstream of a guard depends on an
# earlier guard having passed -- all eight are read-only probes.
#
#   exit 0 = every guard clear, the flip would proceed
#   exit 1 = at least one guard would ABORT (the summary names which)
set -uo pipefail

VENV=/opt/calypso/.venv/bin/python
CFG_G=/opt/calypso/bots/hydra/config/config_variant_g.json
CFG_BL=/opt/calypso/bots/hydra/config/config_variant_bl.json
AGENTS=/opt/calypso/services/agents_config.json
log() { echo "flip_g_live: $*"; }

# ── Mode ──────────────────────────────────────────────────────────────────────
# An UNRECOGNISED argument must never fall through to a real flip: before this
# existed, `flip_g_live.sh --dry-run` (a flag that does not exist) ignored the
# typo and armed an undefined-risk strategy.
CHECK=0
case "${1:-}" in
    "")            ;;
    --check|-n)    CHECK=1 ;;
    --help|-h)
        log "usage: flip_g_live.sh [--check]"
        log "  (no args)  perform the swap: bl -> dry-run, G -> live paper seat"
        log "  --check    run every guard READ-ONLY, report, change nothing"
        exit 0
        ;;
    *)
        log "ABORT: unknown argument '${1}'. Use --check to rehearse, or no"
        log "       arguments to perform the swap. Refusing to guess."
        exit 2
        ;;
esac
[ "$CHECK" = 1 ] && log "=== --check: READ-ONLY rehearsal, nothing will be changed ==="

# Records a guard that would ABORT. In a real run it exits immediately, exactly
# as the bare `exit` it replaced did ($2 preserves that guard's own code). In
# --check it records and returns, so the rest of the guards still report.
FAILED=""
check_or_exit() {   # $1 = guard label, $2 = exit code for a REAL run (default 0)
    FAILED="${FAILED}${FAILED:+, }$1"
    [ "$CHECK" = 1 ] && return 0
    exit "${2:-0}"
}

# ── Guard 1 — broker session must be live RIGHT NOW ───────────────────────────
h=$(curl -s --max-time 6 http://127.0.0.1:8788/health 2>/dev/null || true)
if ! echo "$h" | grep -qE '"connected": ?true'; then
    log "ABORT: broker /health not connected ($h) — leaving bl/G unchanged"
    check_or_exit "Guard 1 (broker session)"
fi

# ── Guard 2 — require a FRESH (today ET) paper-smoke PASS sentinel ────────────
SENT=/opt/calypso/data/smoke/last_pass.txt
today=$(TZ=America/New_York date +%F)
if ! grep -q "^${today} PASS" "$SENT" 2>/dev/null; then
    log "ABORT: no fresh ($today ET) paper-smoke PASS at $SENT — not swapping."
    log "       Run one TODAY first: sudo systemctl start broker-paper-smoke"
    check_or_exit "Guard 2 (fresh paper-smoke PASS)"
fi

# ── Guard 3 — the two-key arming gate MUST be deployed ────────────────────────
# Without it, StrangleStrategy raises ConfigError on dry_run=false and the unit
# crash-loops every 30s under Restart=always. Flipping the config onto the old
# hard lock takes G off the air rather than live.
GSTRAT=/opt/calypso/bots/hydra/strangle_strategy.py
if ! grep -q "_assert_live_arming_allowed" "$GSTRAT"; then
    log "ABORT: the G live-arming gate is NOT deployed (no _assert_live_arming_allowed"
    log "       in $GSTRAT). G is still hard-locked: flipping dry_run would crash-loop"
    log "       the unit. git pull + clear __pycache__ first."
    check_or_exit "Guard 3 (two-key arming gate deployed)"
fi

# ── Guard 4 — the halt criteria must be ADOPTED, not merely written ───────────
# G-3. A draft document is not a control. Require the operator's approval commit.
if ! runuser -u calypso -- git -C /opt/calypso log --oneline --all \
        --grep="approved: variant G halt criteria" 2>/dev/null | grep -q .; then
    log "ABORT: no approval commit for the G halt criteria (blocker G-3)."
    log "       Read docs/migration/G_HALT_CRITERIA.md, then from a clone run:"
    log "         git commit --allow-empty -m 'approved: variant G halt criteria ...'"
    log "       G is UNDEFINED RISK — do not arm it against an unadopted draft."
    check_or_exit "Guard 4 (halt criteria approval commit)"
fi

# ── Guard 5 — never arm an uncapped structure into a Fed announcement (G-1) ───
ev=$(runuser -u calypso -- "$VENV" - <<'PY' 2>/dev/null || echo ERR
import sys
sys.path.insert(0, "/opt/calypso")
from datetime import timedelta
from shared.event_calendar import (
    has_fomc_data, is_fomc_announcement_day, is_fomc_t_plus_one,
)
from shared.market_hours import get_us_market_time
today = get_us_market_time().date()
# The flip runs after the close, so the FIRST live session is a LATER day.
nxt = today + timedelta(days=1)
while nxt.weekday() >= 5:
    nxt += timedelta(days=1)
bad = []
# A False from is_fomc_announcement_day means EITHER "not an FOMC day" OR
# "the calendar has no data for that year" — and before 2026-12-07 the second
# case was silent. Check coverage explicitly, or this guard waves through every
# day of an uncovered year. T+1 reads the PREVIOUS day, which can fall in the
# prior year, so both years must be covered.
for y in {nxt.year, (nxt - timedelta(days=1)).year}:
    if not has_fomc_data(y):
        bad.append(
            "the FOMC calendar has NO DATA for %d, so the event check cannot "
            "answer and every FOMC skip in the fleet is inert — add "
            "FOMC_DATES_%d to shared/event_calendar.py" % (y, y)
        )
if not bad:
    if is_fomc_announcement_day(nxt):
        bad.append("first live session %s is an FOMC ANNOUNCEMENT day" % nxt)
    if is_fomc_t_plus_one(nxt):
        bad.append("first live session %s is FOMC T+1" % nxt)
print("BAD:" + "; ".join(bad) if bad else "OK %s" % nxt)
PY
)
if echo "$ev" | grep -q "^BAD:"; then
    log "ABORT: ${ev#BAD:}"
    log "       G is the only undefined-risk variant. Do not let its FIRST live"
    log "       session be a Fed event. Flip after the event window instead."
    check_or_exit "Guard 5 (FOMC window)"
elif echo "$ev" | grep -q "ERR"; then
    log "ABORT: could not evaluate the FOMC window ($ev) — refusing to guess for"
    log "       an undefined-risk seat. Fix the check, then re-run."
    check_or_exit "Guard 5 (FOMC window unreadable)"
else
    log "event window clear: $ev"
fi

# ── Guard 6 — the taxonomy must already declare the new seat ──────────────────
# shared/strategy_taxonomy.py is CODE (git), not config, so it cannot be flipped
# by this script. dry_run wins in live_seat_id(), so deploying it early is safe.
tax=$(runuser -u calypso -- "$VENV" - <<'PY' 2>/dev/null || echo ERR
import sys
sys.path.insert(0, "/opt/calypso")
import shared.strategy_taxonomy as t
g = t.STRATEGIES["g"].status
bl = t.STRATEGIES["bl"].status
print("OK" if (g == "live" and bl != "live") else "STALE g=%s bl=%s" % (g, bl))
PY
)
if echo "$tax" | grep -q "STALE"; then
    log "ABORT: taxonomy still declares the old seat — $tax"
    log "       Deploy the strategy_taxonomy.py status swap (g->live, bl->"
    log "       dry_run_shadow) and clear __pycache__ first."
    check_or_exit "Guard 6 (taxonomy declares new seat)"
elif echo "$tax" | grep -q "ERR"; then
    log "ABORT: could not read the taxonomy ($tax) — not swapping blind."
    check_or_exit "Guard 6 (taxonomy unreadable)"
fi

# ── Guard 7 — the shared paper account must be FLAT ───────────────────────────
openpos=$(runuser -u calypso -- env CALYPSO_BROKER_URL=http://127.0.0.1:8788 "$VENV" - <<'PY' 2>/dev/null || echo ERR
import sys
sys.path.insert(0, "/opt/calypso")
try:
    from shared.broker_client import BrokerClient
    pos = BrokerClient("http://127.0.0.1:8788").get_positions() or []
    print(sum(1 for p in pos
              if abs(float(p.get("position", p.get("quantity", 0)) or 0)) > 0))
except Exception as e:
    print("ERR:%s" % e)
PY
)
if [ "$openpos" = "ERR" ] || echo "$openpos" | grep -q "ERR:"; then
    log "ABORT: could not read broker positions ($openpos)."
    log "       A same-strike merge is THE failure mode of this swap (42% collision"
    log "       rate) — do not proceed without confirming the account is flat."
    check_or_exit "Guard 7 (positions unreadable)"
elif [ "$openpos" != "0" ]; then
    log "ABORT: broker shows $openpos open position(s) — the account is not flat."
    log "       Run AFTER the close + settlement, or flatten first."
    check_or_exit "Guard 7 (account not flat)"
else
    log "account flat (0 open positions) — safe to swap."
fi

# ── Guard 8 — every variant this script RESTARTS must have SETTLED today ──────
# Guard 7 proves the account is FLAT, which it is from ~16:00 ET once 0DTE
# positions expire. That is NOT the same as settled. Settlement books hours
# later (~21:45-22:37 ET), and restarting a strategy with settlement pending is
# a KNOWN, EXPENSIVE bug: a post-close restart left a stale SPX price in state
# and booked a phantom -$6,036.92 (memory settlement_stale_spx_bug; CLAUDE.md
# "Stale-SPX settlement bug"). So a 16:30 flip passes Guards 1-7 with every
# check green and walks straight into it.
#
# The observable signal is the variant's own daily_summaries row for today ET:
# it is written at settlement, and it is written even on a day with no entries
# (verified: bl 2026-12-03 -> entries_placed=0, net_pnl=0.0), so "no row" means
# "not settled yet", never "quiet day".
#
# SETTLE_IDS must list every unit the script restarts. Kept explicit, because
# bash cannot read its own call graph — and pinned by
# tests/test_flip_g_settlement_guard_2026_12_08.py, which parses the
# `systemctl restart hydra_variant_*` lines below and FAILS if one is missing.
# This repo has shipped the "fleet list written against what existed then"
# defect five times; a test is the only thing that has ever stopped it.
SETTLE_IDS="bl g"
_today_et=$(TZ=America/New_York date +%F)
for vid in $SETTLE_IDS; do
    res=$(runuser -u calypso -- "$VENV" - "$vid" "$_today_et" <<'SETTLEPY' 2>/dev/null || echo "ERR:python"
import os
import sqlite3
import sys

vid, today = sys.argv[1], sys.argv[2]
db = "/opt/calypso/data/variant_%s/backtesting.db" % vid
if not os.path.exists(db):
    print("ERR:no such db %s" % db)
    raise SystemExit(0)
try:
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    # sqlite3.connect is LAZY: a WAL database whose -shm sidecar cannot be
    # created fails on the first EXECUTE, not at open. Probe, do not assume
    # (the 2026-11-16 gating-audit finding).
    con.execute("SELECT 1").fetchone()
    n = con.execute(
        "SELECT COUNT(*) FROM daily_summaries WHERE date = ?", (today,)
    ).fetchone()[0]
    con.close()
    print("OK" if n else "PENDING")
except Exception as e:
    print("ERR:%s: %s" % (type(e).__name__, e))
SETTLEPY
)
    case "$res" in
        OK)
            log "settlement confirmed for $vid (daily_summaries row for $_today_et ET)"
            ;;
        PENDING)
            log "ABORT: $vid has NOT settled today yet — no daily_summaries row for"
            log "       $_today_et ET. Guard 7 saw a FLAT account, but flat happens at"
            log "       ~16:00 ET and settlement books ~21:45-22:37 ET. Restarting now"
            log "       risks the stale-SPX phantom-P&L bug (-\$6,036.92 once)."
            log "       Wait for settlement, then re-run — nothing has been changed."
            check_or_exit "Guard 8 (settlement pending)"
            ;;
        *)
            log "ABORT: could not confirm settlement for $vid ($res)."
            log "       Refusing to restart a strategy blind — see the stale-SPX bug."
            check_or_exit "Guard 8 (settlement unconfirmable)"
            ;;
    esac
done

# ── Config edit helper ────────────────────────────────────────────────────
set_key() {
    local label="$1" cfg="$2" key="$3" val="$4"
    runuser -u calypso -- "$VENV" - "$cfg" "$key" "$val" <<'PY'
import json, os, sys
fn, key, val = sys.argv[1], sys.argv[2], sys.argv[3]
d = json.load(open(fn))
node = d
parts = key.split(".")
for p in parts[:-1]:
    node = node.setdefault(p, {})
node[parts[-1]] = json.loads(val)
out = json.dumps(d, indent=2) + "\n"
json.loads(out)  # validate before write
tmp = fn + ".tmp"
open(tmp, "w").write(out)
os.replace(tmp, fn)
print("%s <- %s" % (key, val))
PY
    [ $? -ne 0 ] && { log "ABORT: $label edit of $key failed"; exit 1; }
}

# The sentinel MUST match StrangleStrategy.LIVE_ACK_SENTINEL exactly. Read it
# from the code rather than duplicating the string, so the two cannot drift.
ACK=$(runuser -u calypso -- "$VENV" -c "
import sys; sys.path.insert(0,'/opt/calypso')
from bots.hydra.strangle_strategy import StrangleStrategy
print(StrangleStrategy.LIVE_ACK_SENTINEL)" 2>/dev/null)
if [ -z "$ACK" ]; then
    log "ABORT: could not read LIVE_ACK_SENTINEL from the deployed code."
    check_or_exit "ACK sentinel readable" 1
fi

# ── --check STOPS HERE: everything above is read-only, everything below MUTATES
# This must sit immediately before STEP 1. A test asserts no mutating command
# (set_key / systemctl / git commit) appears above it.
if [ "$CHECK" = 1 ]; then
    if [ -n "$FAILED" ]; then
        log "=== CHECK RESULT: WOULD ABORT ==="
        log "    blocking: $FAILED"
        log "    Nothing was changed. Fix the above, then re-run --check."
        exit 1
    fi
    log "=== CHECK RESULT: ALL GUARDS CLEAR — the flip would proceed ==="
    log "    Nothing was changed. Re-run without --check to perform the swap."
    exit 0
fi

# ── STEP 1 — bl OFF the live seat FIRST (stop real orders + alerts) ───────────
log "STEP 1: bl -> dry_run:true, alerts:false"
set_key "bl" "$CFG_BL" "dry_run" "true"
set_key "bl" "$CFG_BL" "alerts.enabled" "false"
systemctl restart hydra_variant_bl
sleep 10

# ── STEP 2 — G ONTO the live seat ─────────────────────────────────────────────
# fomc_announcement_skip:true resolves G-1 for the LIVE seat. It costs ~8 event
# days a year of data; a dry-run shadow with it false can recover that later
# without putting an uncapped position into a Fed announcement.
log "STEP 2: G -> dry_run:false, alerts:true, ack set, FOMC skip ON"
set_key "G" "$CFG_G" "strategy.undefined_risk_live_ack" "$(printf '%s' "$ACK" | "$VENV" -c 'import json,sys;print(json.dumps(sys.stdin.read()))')"
set_key "G" "$CFG_G" "strategy.fomc_announcement_skip" "true"
set_key "G" "$CFG_G" "alerts.enabled" "true"
set_key "G" "$CFG_G" "dry_run" "false"
systemctl restart hydra_variant_g
sleep 15

# Fail FAST if G did not come up — a crash-looping live seat trades nothing.
if ! systemctl is-active --quiet hydra_variant_g; then
    log "ERROR: hydra_variant_g is NOT active after the flip. Rolling bl back live."
    journalctl -u hydra_variant_g -n 20 --no-pager | sed 's/^/    /'
    set_key "G" "$CFG_G" "dry_run" "true"
    set_key "G" "$CFG_G" "alerts.enabled" "false"
    systemctl restart hydra_variant_g
    set_key "bl" "$CFG_BL" "dry_run" "false"
    set_key "bl" "$CFG_BL" "alerts.enabled" "true"
    systemctl restart hydra_variant_bl
    log "rolled back: bl is live again, G is dry-run. Investigate before retrying."
    exit 1
fi

# ── STEP 3 — repoint the agents at the new live seat's DB ─────────────────────
# HERMES/CLIO/HOMER read `read_db` and do NOT follow live_seat_id(). This is the
# one manual step every seat swap has needed (CLAUDE.md § Agent Suite).
log "STEP 3: repoint agents_config.json read_db -> data/variant_g/backtesting.db"
runuser -u calypso -- "$VENV" - "$AGENTS" <<'PY' || log "  WARN: agent repoint failed — do it by hand"
import json, os, shutil, sys
fn = sys.argv[1]
shutil.copy2(fn, fn + ".bak-flip-g")
d = json.load(open(fn))
n = 0
def walk(node):
    global n
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "read_db" and isinstance(v, str) and "variant_" in v:
                node[k] = "data/variant_g/backtesting.db"
                n += 1
            else:
                walk(v)
    elif isinstance(node, list):
        for v in node:
            walk(v)
walk(d)
out = json.dumps(d, indent=2) + "\n"
json.loads(out)
tmp = fn + ".tmp"
open(tmp, "w").write(out)
os.replace(tmp, fn)
print("repointed %d read_db path(s); backup at %s.bak-flip-g" % (n, fn))
PY

# ── STEP 4 — dashboard restart so the WS/widget canonical view follows G ──────
log "STEP 4: restart dashboard"
systemctl restart dashboard 2>/dev/null || log "  (dashboard restart skipped — unit not present)"

# ── Verify ────────────────────────────────────────────────────────────────────
report=""
for pair in "g:hydra_variant_g:false" "bl:hydra_variant_bl:true"; do
    label="${pair%%:*}"; rest="${pair#*:}"; unit="${rest%%:*}"; want="${rest##*:}"
    act=$(systemctl is-active "$unit" 2>/dev/null)
    cfg="/opt/calypso/bots/hydra/config/config_variant_${label}.json"
    dr=$(runuser -u calypso -- "$VENV" -c \
        "import json;print(str(json.load(open('$cfg')).get('dry_run')).lower())" 2>/dev/null || echo ERR)
    ok="OK"; [ "$dr" != "$want" ] && ok="MISMATCH(want=$want got=$dr)"
    log "$label: $unit active=$act dry_run=$dr $ok"
    report="${report}${label}(active=${act},dry=${dr}) "
done
seat=$(runuser -u calypso -- "$VENV" -c "
import sys; sys.path.insert(0,'/opt/calypso')
from dashboard.backend.services.variant_readers import live_seat_id
print(live_seat_id())" 2>/dev/null || echo ERR)
log "live_seat_id() now resolves to: $seat"

# ── Telegram (best-effort) ────────────────────────────────────────────────────
runuser -u calypso -- env CALYPSO_BROKER_URL=http://127.0.0.1:8788 "$VENV" - "$report" "$seat" <<'PY' || true
import sys
sys.path.insert(0, "/opt/calypso")
report = sys.argv[1] if len(sys.argv) > 1 else ""
seat = sys.argv[2] if len(sys.argv) > 2 else "?"
try:
    from shared.alert_service import AlertService, AlertType, AlertPriority
    AlertService({"alerts": {"enabled": True}}, "STRANGLE").send_alert(
        alert_type=AlertType.API_ERROR,
        title="HYDRA live paper seat swapped bl -> G (UNDEFINED RISK) ⚠️",
        message=(f"Variant G (0DTE SPX NAKED short strangle) now holds the live "
                 f"paper seat at 1 contract; bl is dry-run. live_seat_id()={seat}. "
                 f"State: {report.strip()}. G has NO protective wings and NO loss "
                 f"cap — sizing is the only control. Halt criteria GH1-GH11: "
                 f"docs/migration/G_HALT_CRITERIA.md. Rollback: "
                 f"scripts/flip_g_rollback.sh (flatten G first)."),
        priority=AlertPriority.CRITICAL,
    )
except Exception as e:
    print("flip alert failed:", e)
PY

log "done — G is LIVE paper trading at 1 contract, bl is dry-run."
log "REMINDER: week 1 is 1 contract every day. Read G_HALT_CRITERIA.md §4 before the open."
