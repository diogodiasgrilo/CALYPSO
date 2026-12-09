#!/usr/bin/env bash
#
# ARGUS — HYDRA-on-IBKR Health Monitor (Polish Item 2, 2026-05-24)
# ================================================================
#
# Runs every 15 minutes via systemd timer. Checks infrastructure
# health, appends result to health_log.jsonl, and calls notify.py
# on failure.
#
# IBKR-era checks (replaced Saxo-era token_keeper + saxo_token_cache):
#   1. HYDRA process is running
#   2. HYDRA state-file heartbeat — `last_heartbeat_at` < 5 min old
#      during regular market hours
#   3. Circuit-breaker state, across BOTH brokers (paper :8788 + real-money :8789):
#      on the PAPER broker `orders` OPEN in last 15 min = FAIL, any other family = WARN;
#      on the REAL-MONEY broker ANY family OPEN = FAIL. Each finding names its broker.
#   4. Disk usage <= 85%
#   5. Memory usage <= 90%
#   6. Log staleness (market hours only) — last journal entry < 30 min
#   7. State file JSON integrity
#   8. GCS backup freshness (db_backup runs 23:45 ET; from 00:15 ET
#      yesterday's ET-dated backup must be visible in
#      gs://calypso-backups/)
#
# Auth-degradation (mid-session session loss) detection lives in
# bots/hydra/main.py's ensure_connected() gate + the Polish Item 1
# Telegram alerts. ARGUS detects HYDRA-process-alive, NOT
# broker-session-alive.
#
# Usage: /opt/calypso/services/argus/health_check.sh
# Requires: bash, systemctl, python3 (the venv at /opt/calypso/.venv —
#           used for JSON parsing in Check 2 + Check 7 and broker-log
#           timestamp windowing in Check 3), gsutil (Check 8 only;
#           gracefully degrades if absent).
# AUD2-L3: prior comment listed `jq (preferred) or python3 (fallback)`
# but the script always uses Python (no jq calls anywhere).

set -uo pipefail

# --- Configuration ---
# Overridable ONLY so the breaker scan can be exercised against a fixture tree
# (tests/test_argus_watches_both_brokers_2026_09_18.py). argus.service sets no
# CALYPSO_DIR, so production resolves to the same literal it always did.
CALYPSO_DIR="${CALYPSO_DIR:-/opt/calypso}"
VENV_PYTHON="${CALYPSO_DIR}/.venv/bin/python"
HEALTH_LOG="${CALYPSO_DIR}/intel/argus/health_log.jsonl"
INCIDENT_DIR="${CALYPSO_DIR}/intel/argus/incidents"
NOTIFY_SCRIPT="${CALYPSO_DIR}/services/argus/notify.py"
# Marker written at the start of every run and removed on normal completion.
# Its PURPOSE is to survive being killed: see the run-completion check below.
RUN_MARKER="${CALYPSO_DIR}/intel/argus/run_in_progress"
# Memo of the ET date whose GCS backup object has already been seen (Check 8).
BACKUP_PROBE_MEMO="${CALYPSO_DIR}/intel/argus/backup_verified_date"
# Hard ceiling on the one NETWORK call this script makes (Check 8's gsutil).
BACKUP_PROBE_TIMEOUT_S=20
# argus.service's TimeoutStartSec, mirrored so the script can say how much of
# its budget it used. A test fails if these two drift apart
# (tests/test_argus_run_budget_2026_12_09.py) -- the same coupling discipline
# as db_backup.timer <-> Check 8's expected date.
ARGUS_TIMEOUT_BUDGET_S=180
# Warn when a run gets within half the budget. This is the EARLY signal the
# 2026-12-09 investigation found missing: a run that is merely slow is
# invisible until the day it crosses the budget and is killed, at which point
# it reports nothing at all.
ARGUS_SLOW_RUN_WARN_S=90
# Previous /proc/vmstat swap counters, so a RATE can be computed between runs.
SWAP_PREV_FILE="${CALYPSO_DIR}/intel/argus/vmstat_swap_prev"
# Pages/s of swap-IN, averaged over the gap between runs, that counts as real
# thrash. DELIBERATELY NOT a threshold on swap USAGE: measured 2026-12-09 the
# VM held ~1.1 GB of 2 GB swap with pswpin/pswpout rates of ~0 -- cold pages
# parked by the kernel, costing nothing. Warning on that would be an alert
# that says the system is working, which is the noise class this file keeps
# recording. 100 pages/s ~= 400 KB/s sustained for 15 minutes.
#
# CALIBRATED, not guessed. Note this rate is a ~15-MINUTE average (the gap
# between ARGUS runs), which smooths bursts heavily. Measured on the VM
# 2026-12-09:
#   long-run average over 274 days of uptime .... 1 page/s in, 1 out
#   60-second averages, mid-RTH ................. 4, 0, 0 pages/s
#   15-SECOND sample, mid-RTH ................... 136 pages/s  <- a burst
# So 100 pages/s is ~100x the long-run average, and a 15-minute average that
# high means sustained ~400 KB/s of paging. The 136 reading is exactly why the
# averaging window matters: threshold a 15s sample at 100 and this warns on
# ordinary bursts, which is the noise failure the paragraph above rejects.
# The health log records the rate on every run, so this can be refined from
# our own series rather than re-argued.
SWAP_THRASH_PAGES_PER_S=100
# Overridable ONLY so the rate arithmetic can be exercised against a fixture
# (tests/test_argus_run_budget_2026_12_09.py) -- same reason CALYPSO_DIR is.
# argus.service sets neither, so production reads the real kernel files. The
# arithmetic below has a division and a reboot guard in it; neither is
# testable at all if the input path is a literal, and macOS has no /proc.
VMSTAT_FILE="${VMSTAT_FILE:-/proc/vmstat}"
# `free` is shimmable on PATH, so the usage figure needs no override.
STATE_FILE="${CALYPSO_DIR}/data/hydra_state.json"
# I-H1: per-variant state files. Whichever variant holds the live paper seat
# previously had ZERO ARGUS coverage — a crash/freeze/stale-state there
# reported PASS. CHECK 9 below watches every listed variant regardless of
# which one is currently live.
# 2026-08-31: extended to D-G too — the 6-hour STATE-004 halt incident hit
# A/C/D/E/F, and D/E/F/G had ZERO coverage before this (only A inline + B/C
# via CHECK 9). D and G are "dry-run-locked" (no real orders) but still make
# the real broker overnight-position check, so they're just as exposed to
# this exact bug — covering them is correct, not scope creep. All follow the
# identical data/variant_<id>/hydra_state.json convention.
#
# 🔴 2026-12-07: THIS LIST WAS MISSING THE LIVE PAPER SEAT FOR ~2 MONTHS.
# It read ("b" "c" "d" "e" "f" "g") — no "bl" (the live seat since 2026-10-09)
# and no "h" (created 2026-09-23). So the HEALTH MONITOR was watching a
# dry-run shadow and not the bot placing real paper orders, which is the one
# variant whose freeze actually costs money. The old comment claimed "all six
# are watched regardless so a future live-seat swap needs no code change
# here" — that promise failed on the very next swap, because `bl` was a NEW
# id rather than one of the six.
#
# This is the FIFTH recorded instance of one defect — a fleet list written
# against the variants that existed when the line was authored (2026-09-19
# the emergency stop; `ab63407` the GCS DB backup; 2026-11-16 the GATING
# nightly audit; 2026-11-22 eight runbook stop commands; now this). So the
# list is no longer trusted to be maintained by hand:
# tests/test_variant_gf_shadow_2026_12_07.py derives the requirement from
# shared/strategy_taxonomy.py, and a NEW variant fails that test until it is
# added here. Variant A is deliberately absent — it is covered by the inline
# CHECKs 1/2/6/7, not by check_variant_health().
VARIANT_IDS=("bl" "b" "c" "d" "e" "f" "g" "gf" "h")
declare -A VARIANT_STATE_FILE
for _vid in "${VARIANT_IDS[@]}"; do
    VARIANT_STATE_FILE["${_vid}"]="${CALYPSO_DIR}/data/variant_${_vid}/hydra_state.json"
done
GCS_BACKUPS="gs://calypso-backups"
# Circuit breakers live in the calypso-broker process (P5a/commit 13776d6), not
# in hydra, and the broker logs to a rotating FILE (not journald). Check 3 scans
# this file for the breaker-OPEN line. Path matches services/broker/main.py:54
# (CALYPSO_BROKER_LOG default) + entry_window_watch.py:48.
BROKER_LOG="${CALYPSO_DIR}/logs/broker/broker.log"
# The REAL-MONEY broker (calypso-broker-live, :8789) writes here — see
# deploy/calypso-broker-live.service's CALYPSO_BROKER_LOG. Added 2026-09-18: until then
# ARGUS scanned ONE hardcoded path, so a circuit breaker opening on the funded account's
# session would have been seen by NOBODY — the one session where an unnoticed outage
# costs real money. Absent until that broker runs; a missing file is skipped silently, so
# this is inert today.
BROKER_LIVE_LOG="${CALYPSO_DIR}/logs/broker-live/broker.log"

# Thresholds
STATE_HEARTBEAT_MAX_AGE_MIN=5   # State-file `last_heartbeat_at` older than this during market = FAIL
DISK_WARN_PCT=85
MEMORY_WARN_PCT=90
LOG_STALE_MIN=30
BREAKER_OPEN_FAIL_FAMILIES=("orders")  # OPEN on these = FAIL; any other family OPEN = WARN
# ON THE REAL-MONEY BROKER, EVERY FAMILY IS A FAIL (2026-09-18).
#
# The paper split is right for paper: a `market` breaker there means degraded quotes, the
# bot skips entries, and nothing is harmed. The SAME breaker on the funded account means
# real positions are being managed blind — and `session`/`portfolio` OPEN means the bot
# cannot read its own positions on an account holding real money. "Warning" is the wrong
# word for that. Costs no noise today: the live broker is not running, and a missing log
# is skipped silently.
BREAKER_LIVE_MONEY_ALL_FAMILIES_FAIL=true

# --- Ensure output directories exist ---
mkdir -p "$(dirname "${HEALTH_LOG}")" "${INCIDENT_DIR}"

# --- Timestamp ---
TIMESTAMP=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
FAILURES=()
WARNINGS=()

# --- Was the PREVIOUS run killed before it could finish? -------------------
# A health check that is killed reports nothing: no health_log line, no
# incident file, no alert. Until 2026-12-09 the only trace was
# `argus.service: Failed with result 'timeout'` in the journal, and
# `systemctl --failed` goes clean again the moment the next tick succeeds --
# so the monitor could be blind and look perfectly healthy.
#
# MEASURED 2026-12-09: 33 kills in 10 days (1-2/day rising to 11 on 12-08),
# and 20 of the 33 landed in the UTC-14 hour -- the market open, i.e. the
# monitor was blind precisely when the fleet is busiest. Baseline run time was
# 24s against a 60s TimeoutStartSec, which RTH contention (1.9 GB / 2 vCPU,
# ~1.1 GB in swap, 30-51% iowait) pushed past the limit.
#
# This marker is deliberately NOT removed by a trap. A trap would run on
# SIGTERM and erase the evidence of the exact event it exists to record, so
# the file is removed only on the two NORMAL exit paths.
RUN_STARTED_EPOCH=$(date +%s)
if [[ -f "${RUN_MARKER}" ]]; then
    _prev_start=$(cat "${RUN_MARKER}" 2>/dev/null || echo "")
    if [[ "${_prev_start}" =~ ^[0-9]+$ ]]; then
        _prev_age_min=$(( (RUN_STARTED_EPOCH - _prev_start) / 60 ))
        WARNINGS+=("previous ARGUS run never completed (started ${_prev_age_min} min ago) — it was killed mid-check (TimeoutStartSec, OOM or reboot), so that cycle's fleet health is UNKNOWN, not healthy")
    else
        WARNINGS+=("previous ARGUS run never completed (start time unreadable) — that cycle's fleet health is UNKNOWN, not healthy")
    fi
fi
echo "${RUN_STARTED_EPOCH}" > "${RUN_MARKER}" 2>/dev/null || true

# ─── Helper: regular session window (broad) ──────────────────────────────
# Returns 0 (true) on weekdays between 9 AM and 5 PM ET. The state-file
# heartbeat check + log-staleness check rely on this. Generous window
# accounts for pre-market data fetching + post-market settlement work.
is_market_hours() {
    local hour_et
    # 2026-08-31 fix: `date +"%H"` is zero-padded ("09"), and bash `[[ ]]`
    # arithmetic parses a leading-zero operand as octal — "08"/"09" aren't
    # valid octal digits, so this silently threw `value too great for base`
    # every 8:00-8:59 and 9:00-9:59 ET hour (no `set -e`, so it just fails
    # false-y instead of crashing) — exactly the hour of the 2026-08-31
    # STATE-004 incident, so ARGUS's log-staleness checks were blind for
    # that whole hour. `10#` forces base-10 parsing. Mirrors the identical,
    # already-correct fix in is_trading_session() below.
    hour_et=$((10#$(TZ="America/New_York" date +"%H")))
    local dow
    dow=$(date +"%u")
    if [[ "$dow" -le 5 ]] && [[ "$hour_et" -ge 9 ]] && [[ "$hour_et" -lt 17 ]]; then
        return 0
    fi
    return 1
}

# ─── Helper: core trading session (tight) ────────────────────────────────
# Returns 0 (true) weekdays 9:30 AM–4:00 PM ET — the window during which HYDRA
# writes `last_heartbeat_at` every ~10s. The heartbeat-freshness FAIL (Check 2)
# gates on THIS, not is_market_hours(): after the 4 PM close HYDRA sleeps in
# 15-min cycles and stops updating the heartbeat BY DESIGN, so the broad 9–5
# is_market_hours window produced a daily FALSE FAIL in the 4–5 PM ET hour
# (state-file froze at 16:00, ARGUS still demanded a <5m heartbeat until 17:00).
is_trading_session() {
    local dow hhmm
    dow=$(date +"%u")
    # %H%M as a base-10 int (10# avoids octal parse of the leading zero).
    hhmm=$((10#$(TZ="America/New_York" date +"%H%M")))
    # Start at 9:40, not 9:30: HYDRA detects the open via a 60s pre-market
    # recheck loop and doesn't write its first market-hours heartbeat until
    # ~9:31; an ARGUS tick landing in that 9:30–9:31 ramp-up read the stale
    # OVERNIGHT heartbeat and false-FAILed (observed 2026-06-02 09:31). A 10-min
    # post-open grace clears the ramp-up; Check 1 (process) + Check 6 (log
    # staleness) still cover liveness in that window. End at 16:00 (the close,
    # after which HYDRA stops the tight heartbeat by design).
    if [[ "$dow" -le 5 ]] && [[ "$hhmm" -ge 940 ]] && [[ "$hhmm" -lt 1600 ]]; then
        return 0
    fi
    return 1
}

# ─── Helper: US market holiday (suppress log-staleness on holidays) ─────
# Calls into shared.event_calendar for an authoritative answer. If the
# Python module is missing or the call fails, defaults to "not a
# holiday" — which is the conservative answer (we'd rather have ARGUS
# fire a recoverable false positive on a holiday than suppress a real
# stale-log incident on a regular day).
is_market_holiday() {
    if [[ ! -x "${VENV_PYTHON}" ]]; then
        return 1
    fi
    "${VENV_PYTHON}" -c "
import sys
sys.path.insert(0, '${CALYPSO_DIR}')
try:
    # 2026-06-19 fix: shared.event_calendar NEVER exported is_market_holiday, so
    # this import always raised -> except -> exit 1 ('not a holiday'). ARGUS thus
    # treated EVERY market holiday (e.g. Juneteenth, a Friday) as a trading day and
    # spammed stale-heartbeat FAILs every 15 min (the bots are idle on a closed
    # market and stop writing last_heartbeat_at). Use the AUTHORITATIVE holiday
    # calendar in shared.market_hours (get_holiday_name — the same source the bots
    # use to decide the market is closed). Defaults to now-ET.
    from shared.market_hours import get_holiday_name
    sys.exit(0 if get_holiday_name() else 1)
except Exception:
    sys.exit(1)
" 2>/dev/null
}

# ─── Helper: per-variant health (process + heartbeat + state + log) ──────
# I-H1: ARGUS originally watched ONLY variant A (the inline CHECKs 1/2/6/7
# below). Whichever of B/C holds the live paper seat had NO watchdog, so a
# crash/freeze/stale-state there went unobserved (compounded by the alerts
# gap on that variant). This function adds process + heartbeat-freshness + state JSON
# integrity + log-staleness for an arbitrary variant unit, appending to the
# global FAILURES/WARNINGS arrays prefixed with the unit name. A's proven
# inline checks are left untouched (this is purely additive). The
# heartbeat-missing case is intentionally SILENT (no WARN) to avoid a recurring
# false positive if a variant doesn't populate the field — log-staleness +
# process liveness still catch a frozen variant either way.
check_variant_health() {
    local unit="$1"
    local vstate="$2"

    # Process liveness. If the variant is down, skip the downstream state/log
    # checks (they'd be redundant noise) — the process FAIL is the signal.
    if ! systemctl is-active --quiet "${unit}" 2>/dev/null; then
        FAILURES+=("${unit} service is not running")
        return
    fi

    # Heartbeat freshness — only during the tight trading session + non-holiday,
    # mirroring CHECK 2's gating. FAIL only if the field exists and is stale.
    if is_trading_session && ! is_market_holiday; then
        if [[ -f "${vstate}" ]]; then
            local v_hb
            v_hb=$("${VENV_PYTHON}" -c "
import json, sys
try:
    with open('${vstate}') as f:
        s = json.load(f)
    v = s.get('last_heartbeat_at') or s.get('daily_state', {}).get('last_heartbeat_at')
    print(v or '')
except Exception:
    print('')
" 2>/dev/null)
            if [[ -n "${v_hb}" ]]; then
                local v_hb_epoch
                v_hb_epoch=$("${VENV_PYTHON}" -c "
from datetime import datetime
try:
    s = '${v_hb}'.replace('Z', '+00:00')
    print(int(datetime.fromisoformat(s).timestamp()))
except Exception:
    print(0)
" 2>/dev/null)
                if [[ "${v_hb_epoch}" -gt 0 ]]; then
                    local v_age_min=$(( ( $(date +%s) - v_hb_epoch ) / 60 ))
                    if [[ "${v_age_min}" -gt "${STATE_HEARTBEAT_MAX_AGE_MIN}" ]]; then
                        FAILURES+=("${unit} state-file heartbeat is ${v_age_min}m old (max ${STATE_HEARTBEAT_MAX_AGE_MIN}m)")
                    fi
                fi
            fi
        else
            WARNINGS+=("${unit} state file not found: ${vstate}")
        fi
    fi

    # State-file JSON integrity (any time the file exists).
    if [[ -f "${vstate}" ]]; then
        if ! "${VENV_PYTHON}" -c "import json; json.load(open('${vstate}'))" 2>/dev/null; then
            FAILURES+=("${unit} state file is not valid JSON: ${vstate}")
        fi
    fi

    # 2026-08-31: critical_intervention halt detection. A process can be
    # ALIVE, HEARTBEATING NORMALLY (state-saves keep firing even fully
    # halted), and have VALID state JSON while internally dead-halted via
    # self._critical_intervention_required — that's exactly what happened
    # for ~6 hours today and ARGUS reported PASS the entire time, because
    # nothing here ever looked at this field. Unconditional (not gated on
    # trading-session/market-hours) — a halt matters at any hour.
    if [[ -f "${vstate}" ]]; then
        local v_ci
        v_ci=$("${VENV_PYTHON}" -c "
import json
try:
    with open('${vstate}') as f:
        s = json.load(f)
    if s.get('critical_intervention'):
        print(s.get('critical_intervention_reason') or '(no reason recorded)')
except Exception:
    pass
" 2>/dev/null)
        if [[ -n "${v_ci}" ]]; then
            FAILURES+=("CRITICAL_INTERVENTION: ${unit} HALTED — ${v_ci}")
        fi
    fi

    # Log staleness — broad market-hours window + non-holiday, mirroring CHECK 6.
    if is_market_hours && ! is_market_holiday; then
        local v_log_epoch
        v_log_epoch=$(journalctl -u "${unit}" -n 1 --no-pager -o short-unix 2>/dev/null | awk '{print int($1)}' || echo "0")
        if [[ "${v_log_epoch}" -gt 0 ]]; then
            local v_log_age_min=$(( ( $(date +%s) - v_log_epoch ) / 60 ))
            if [[ "${v_log_age_min}" -gt "${LOG_STALE_MIN}" ]]; then
                FAILURES+=("${unit} log stale: last entry ${v_log_age_min}m ago (max ${LOG_STALE_MIN}m)")
            fi
        fi
    fi
}

# =========================================================================
# CHECK 1: HYDRA process is running
# =========================================================================
hydra_status="ok"
if ! systemctl is-active --quiet hydra 2>/dev/null; then
    hydra_status="down"
    FAILURES+=("hydra service is not running")
fi

# =========================================================================
# CHECK 2: HYDRA state-file heartbeat freshness (REPLACES Saxo token_keeper).
# Polish Item 2: HYDRA writes `last_heartbeat_at` into hydra_state.json
# every status-interval (~10s) tick during market hours. ARGUS reads
# the field; >= STATE_HEARTBEAT_MAX_AGE_MIN minutes during regular
# market hours = FAIL.
#
# NOTE: Auth-degradation (mid-session session loss) is NOT detected
# here; it's the responsibility of bots/hydra/main.py's
# ensure_connected() gate + the API_ERROR Telegram alert. ARGUS only
# detects HYDRA-process-alive, not broker-session-alive.
# =========================================================================
heartbeat_status="ok"
heartbeat_age_min="N/A"
# Gate on the TIGHT 9:30–16:00 session: HYDRA only writes the ~10s heartbeat
# during the open session; post-close it sleeps 15m and stops (by design), so
# enforcing the <5m heartbeat in the 16:00–17:00 hour is a guaranteed false FAIL.
if is_trading_session && ! is_market_holiday; then
    if [[ -f "${STATE_FILE}" ]]; then
        # Pull last_heartbeat_at via Python (atomic state-file reader)
        last_hb=$("${VENV_PYTHON}" -c "
import json, sys
try:
    with open('${STATE_FILE}') as f:
        s = json.load(f)
    v = s.get('last_heartbeat_at') or s.get('daily_state', {}).get('last_heartbeat_at')
    print(v or '')
except Exception:
    print('')
" 2>/dev/null)
        if [[ -n "${last_hb}" ]]; then
            # last_hb is an ISO 8601 string (UTC). Convert to epoch.
            last_hb_epoch=$("${VENV_PYTHON}" -c "
from datetime import datetime
try:
    s = '${last_hb}'.replace('Z', '+00:00')
    print(int(datetime.fromisoformat(s).timestamp()))
except Exception:
    print(0)
" 2>/dev/null)
            if [[ "${last_hb_epoch}" -gt 0 ]]; then
                now_epoch=$(date +%s)
                age_sec=$(( now_epoch - last_hb_epoch ))
                heartbeat_age_min=$(( age_sec / 60 ))
                if [[ "${heartbeat_age_min}" -gt "${STATE_HEARTBEAT_MAX_AGE_MIN}" ]]; then
                    heartbeat_status="stale"
                    FAILURES+=("HYDRA state-file heartbeat is ${heartbeat_age_min}m old (max ${STATE_HEARTBEAT_MAX_AGE_MIN}m)")
                fi
            else
                heartbeat_status="unparseable"
                WARNINGS+=("HYDRA state-file last_heartbeat_at could not be parsed")
            fi
        else
            heartbeat_status="missing"
            # Field not in state file — likely the bot hasn't ticked
            # since the field was added in Polish Item 2. WARN, don't FAIL.
            WARNINGS+=("HYDRA state-file has no last_heartbeat_at field")
        fi
    else
        heartbeat_status="no_state"
        WARNINGS+=("HYDRA state file not found (may be normal pre-9:30)")
    fi
fi

# =========================================================================
# CHECK 3: Circuit-breaker OPEN events in last 15 minutes (NEW IBKR-era)
# Polish Item 2: scan the broker logs for the canonical breaker-OPEN log line
# from shared/ib_retry.py:137 — "CircuitBreaker[ib.<family>] <state> → OPEN — <reason>".
# PAPER broker: a match on a BREAKER_OPEN_FAIL_FAMILIES family = FAIL, any other = WARN.
# REAL-MONEY broker: ANY family = FAIL (BREAKER_LIVE_MONEY_ALL_FAMILIES_FAIL).
#
# 2026-09-18: this scanned ONE hardcoded path. With a second broker that meant a breaker
# opening on the FUNDED account would have been seen by nobody. Both logs are scanned now
# and every matched line is labelled with its broker, because "a breaker opened" without
# saying which account is close to useless when the two have different consequences.
#
# SOURCE: the five ib.* breakers live in the calypso-broker process's
# IBClient (shared/ib_client.py:560), NOT in hydra — the strategies use a
# BrokerClient with circuit_breakers={}. The broker writes to a rotating
# FILE (BROKER_LOG), not journald, so we scan that file (+ its most recent
# rotation) and window by the ET timestamp the broker stamps on each line
# ("YYYY-MM-DD HH:MM:SS,mmm | LEVEL | calypso-broker | ..."). Fails CLOSED:
# any parse/read error yields NO suppression of a real OPEN — we simply emit
# whatever lines we can positively match within the window.
# =========================================================================
breaker_status="ok"
breaker_opens_today="0"
# Extract breaker-OPEN lines from the last 15 minutes out of the broker's
# ET-stamped rotating log. Done in Python so we can parse the timestamp prefix
# (journalctl's --since is unavailable for a flat file).
breaker_log=$("${VENV_PYTHON}" -c "
import os, re, sys
from datetime import datetime, timedelta
try:
    from zoneinfo import ZoneInfo
    et = ZoneInfo('America/New_York')
except Exception:
    et = None
now = datetime.now(et) if et else datetime.now()
cutoff = now - timedelta(minutes=15)
line_re = re.compile(r'^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})')
# ib_retry logs the prior state as the LOWERCASE enum value (CircuitState.value
# = "closed"/"half_open"); match case-insensitively so the orders-breaker trip
# is actually detected (the safety-critical FAIL path).
open_re = re.compile(r'CircuitBreaker\[ib\.[a-z_]+\] (?:closed|half_open) . OPEN', re.IGNORECASE)
out = []
# (label, path) — every matched line is PREFIXED with 'BROKER=<label> ' so the bash side
# can say WHICH broker degraded. With two sessions running, an unlabelled 'a breaker
# opened' is close to useless: the two accounts have completely different consequences.
sources = (
    ('paper', '${BROKER_LOG}'),
    ('paper', '${BROKER_LOG}.1'),
    ('live-money', '${BROKER_LIVE_LOG}'),
    ('live-money', '${BROKER_LIVE_LOG}.1'),
)
for label, path in sources:
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as fh:
            for ln in fh:
                if not open_re.search(ln):
                    continue
                m = line_re.match(ln)
                if not m:
                    # No parseable timestamp — keep it (fail closed: don't drop a real OPEN)
                    out.append('BROKER=' + label + ' ' + ln.rstrip('\n'))
                    continue
                ts = datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S')
                if et:
                    ts = ts.replace(tzinfo=et)
                if ts >= cutoff:
                    out.append('BROKER=' + label + ' ' + ln.rstrip('\n'))
    except FileNotFoundError:
        continue
    except Exception:
        continue
print('\n'.join(out))
" 2>/dev/null)
if [[ -n "${breaker_log}" ]]; then
    breaker_opens_today=$(echo "${breaker_log}" | wc -l | tr -d ' ')

    # REAL MONEY FIRST. Any family OPEN on the live-money broker is a FAIL — see
    # BREAKER_LIVE_MONEY_ALL_FAMILIES_FAIL above for why the paper split does not
    # transfer. Checked before the paper families so the message names the account that
    # can actually lose money.
    live_hits=$(echo "${breaker_log}" | grep "^BROKER=live-money " || true)
    if [[ "${BREAKER_LIVE_MONEY_ALL_FAMILIES_FAIL}" == "true" && -n "${live_hits}" ]]; then
        live_family=$(echo "${live_hits}" | grep -o "CircuitBreaker\[ib\.[a-z_]*\]" | head -1)
        breaker_status="fail_live_money_open"
        FAILURES+=("REAL-MONEY broker: circuit breaker ${live_family:-(family unparsed)} tripped OPEN in last 15min — the funded account's session is degraded (see RUNBOOKS.md RB-2)")
    else
        # Paper broker: only the safety-critical families fail.
        fail_match=""
        for family in "${BREAKER_OPEN_FAIL_FAMILIES[@]}"; do
            if echo "${breaker_log}" | grep -q "CircuitBreaker\[ib\.${family}\]"; then
                fail_match="${family}"
                break
            fi
        done
        if [[ -n "${fail_match}" ]]; then
            breaker_status="fail_family_open"
            FAILURES+=("Circuit breaker '${fail_match}' tripped OPEN in last 15min on the PAPER broker (see RUNBOOKS.md RB-2)")
        else
            breaker_status="non_fail_family_open"
            WARNINGS+=("Circuit breaker OPEN events in last 15min: ${breaker_opens_today} (non-fail families, PAPER broker)")
        fi
    fi
fi

# =========================================================================
# CHECK 4: Disk space
# =========================================================================
disk_status="ok"
disk_pct=$(df --output=pcent / 2>/dev/null | tail -1 | tr -d '% ' || echo "0")
if [[ "${disk_pct}" -gt "${DISK_WARN_PCT}" ]]; then
    disk_status="warning"
    WARNINGS+=("Disk usage at ${disk_pct}% (threshold ${DISK_WARN_PCT}%)")
fi

# =========================================================================
# CHECK 5: Memory usage
# =========================================================================
memory_status="ok"
memory_pct=$(free | awk '/Mem:/ {printf "%.0f", $3/$2*100}' 2>/dev/null || echo "0")
if [[ "${memory_pct}" -gt "${MEMORY_WARN_PCT}" ]]; then
    memory_status="warning"
    WARNINGS+=("Memory usage at ${memory_pct}% (threshold ${MEMORY_WARN_PCT}%)")
fi

# --- Swap (added 2026-12-09) -----------------------------------------------
# The check above reads RAM ONLY -- `free`'s Mem: row -- so swap was invisible
# to the health monitor. That is not a cosmetic gap: the kernel pushes cold
# pages OUT in order to keep RAM available, so the RAM figure stays healthy
# BECAUSE swap is filling. Measured 2026-12-09: 1,128 MB of 2,047 MB swap in
# use, 94 MB of it belonging to the live paper seat, while memory_pct looked
# unremarkable and this script reported ok.
#
# What the measurement ALSO showed, and why there is no usage threshold here:
# the live seat was NOT stalling. RTH heartbeat cadence on 2026-12-08 was
# mean 27.3s against an expected 25s, with 2 gaps over 120s in a full session
# -- and variant G, the incoming live seat, ran mean 12.9s with ZERO gaps over
# 60s. Parked swap pages were costing nothing. So this records a time series
# and warns only on ACTIVE paging.
swap_pct="N/A"
swap_in_pps="N/A"
swap_out_pps="N/A"
if [[ -r "${VMSTAT_FILE}" ]]; then
    swap_pct=$(free | awk '/Swap:/ {if ($2 > 0) printf "%.0f", $3/$2*100; else printf "0"}' 2>/dev/null || echo "N/A")
    _now_epoch=$(date +%s)
    _pswpin=$(awk '/^pswpin /{print $2}' "${VMSTAT_FILE}" 2>/dev/null || echo "")
    _pswpout=$(awk '/^pswpout /{print $2}' "${VMSTAT_FILE}" 2>/dev/null || echo "")
    if [[ "${_pswpin}" =~ ^[0-9]+$ ]] && [[ "${_pswpout}" =~ ^[0-9]+$ ]]; then
        if [[ -r "${SWAP_PREV_FILE}" ]]; then
            read -r _p_epoch _p_in _p_out < "${SWAP_PREV_FILE}" 2>/dev/null || true
            if [[ "${_p_epoch}" =~ ^[0-9]+$ ]] && (( _now_epoch > _p_epoch )); then
                _dt=$(( _now_epoch - _p_epoch ))
                # A counter that went BACKWARDS means the host rebooted; the
                # rate across a reboot is meaningless, so skip rather than
                # report a negative or a huge number.
                if (( _pswpin >= _p_in )) && (( _pswpout >= _p_out )); then
                    swap_in_pps=$(( (_pswpin - _p_in) / _dt ))
                    swap_out_pps=$(( (_pswpout - _p_out) / _dt ))
                    if (( swap_in_pps > SWAP_THRASH_PAGES_PER_S )); then
                        memory_status="warning"
                        WARNINGS+=("ACTIVE swap thrash: ${swap_in_pps} pages/s paged IN over the last ${_dt}s (threshold ${SWAP_THRASH_PAGES_PER_S}) — processes are waiting on disk for memory, which adds latency to the stop monitor")
                    fi
                fi
            fi
        fi
        echo "${_now_epoch} ${_pswpin} ${_pswpout}" > "${SWAP_PREV_FILE}" 2>/dev/null || true
    fi
fi

# =========================================================================
# CHECK 6: Log staleness — market hours only, suppressed on holidays
# =========================================================================
log_status="ok"
log_age_min="N/A"
if is_market_hours && ! is_market_holiday; then
    last_log_epoch=$(journalctl -u hydra -n 1 --no-pager -o short-unix 2>/dev/null | awk '{print int($1)}' || echo "0")
    if [[ "${last_log_epoch}" -gt 0 ]]; then
        now_epoch=$(date +%s)
        log_age_sec=$(( now_epoch - last_log_epoch ))
        log_age_min=$(( log_age_sec / 60 ))
        if [[ "${log_age_min}" -gt "${LOG_STALE_MIN}" ]]; then
            log_status="stale"
            FAILURES+=("HYDRA log stale: last entry ${log_age_min}m ago (max ${LOG_STALE_MIN}m)")
        fi
    else
        log_status="no_logs"
        WARNINGS+=("No HYDRA journal logs found")
    fi
fi

# =========================================================================
# CHECK 7: State file JSON integrity
# =========================================================================
state_status="ok"
if [[ -f "${STATE_FILE}" ]]; then
    if ! "${VENV_PYTHON}" -c "import json; json.load(open('${STATE_FILE}'))" 2>/dev/null; then
        state_status="corrupt"
        FAILURES+=("State file is not valid JSON: ${STATE_FILE}")
    fi
    # 2026-08-31: critical_intervention halt detection for variant A — mirrors
    # the same check added to check_variant_health() for B-G (A uses its own
    # separate inline checks, not that shared function, so this is duplicated
    # here rather than routing A through it). Unconditional — not gated on
    # trading-session/market-hours.
    hydra_ci=$("${VENV_PYTHON}" -c "
import json
try:
    with open('${STATE_FILE}') as f:
        s = json.load(f)
    if s.get('critical_intervention'):
        print(s.get('critical_intervention_reason') or '(no reason recorded)')
except Exception:
    pass
" 2>/dev/null)
    if [[ -n "${hydra_ci}" ]]; then
        FAILURES+=("CRITICAL_INTERVENTION: hydra HALTED — ${hydra_ci}")
    fi
else
    state_status="missing"
    WARNINGS+=("State file not found (may be normal outside trading)")
fi

# =========================================================================
# CHECK 8: GCS backup freshness (Polish Item 4)
# db_backup.timer fires 23:45 ET and names its objects for the ET trading
# day. From 00:15 ET (23:45 + 30 min slack) yesterday's object must exist.
# =========================================================================
backup_status="ok"
# 2026-12-03: db_backup.timer moved from 23:00 UTC to 23:45 America/New_York
# (it used to run BEFORE the day it was backing up had settled — see that
# file). This check is COUPLED to that time: it decides which dated object
# must already exist. Both are now expressed in ET, and the backup's own
# object name is the ET trading day, so all three agree. If the timer moves
# again, move BACKUP_SLACK_MIN/the hour here with it —
# tests/test_db_backup_timing_2026_12_03.py fails if they drift apart.
#
# The backup for ET day D is written at 23:45 ET on day D. So from 00:15 ET
# onwards (30 min of slack for the gsutil copies, which run to ~200 MB) the
# most recent REQUIRED object is yesterday's ET date; in the first 15 minutes
# after midnight we have not yet given last night's run its slack, so we only
# require the day before. Asking for "today" at 14:00 ET would demand an
# object that is not due until 23:45 — the old UTC logic's failure mode.
current_et_hour=$(TZ=America/New_York date +%H)
current_et_minute=$(TZ=America/New_York date +%M)
# 10# so a leading zero is not read as octal (08/09 would be a syntax error).
current_et_min_of_day=$(( 10#${current_et_hour} * 60 + 10#${current_et_minute} ))
BACKUP_SLACK_MIN=30
# Minutes past midnight ET at which last night's 23:45 run is overdue.
BACKUP_DUE_MIN=$(( (23 * 60 + 45 + BACKUP_SLACK_MIN) - 24 * 60 ))   # = 15
expected_date=""
if [[ "${current_et_min_of_day}" -ge "${BACKUP_DUE_MIN}" ]]; then
    # Last night's run has had its slack — yesterday's object must be there.
    expected_date=$(TZ=America/New_York date -d "yesterday" +%Y%m%d 2>/dev/null || \
                    TZ=America/New_York date -v-1d +%Y%m%d 2>/dev/null || \
                    echo "")
else
    # 00:00-00:15 ET — last night's copy may still be in flight. Require the
    # night before, which is unambiguously complete.
    expected_date=$(TZ=America/New_York date -d "2 days ago" +%Y%m%d 2>/dev/null || \
                    TZ=America/New_York date -v-2d +%Y%m%d 2>/dev/null || \
                    echo "")
fi
# 2026-12-09: this probe is the only NETWORK call in the script and it was
# being made every 15 minutes -- ~96 times a day, measured at 2.1-2.5s each --
# to answer a question that changes ONCE a day. Worse, it is unbounded: a hung
# gsutil could consume the whole run budget and get the check killed.
#
# So: memoize the SUCCESS only. "Object X existed for past ET date D" cannot
# later become false, so one confirmation per ET day is sufficient and the memo
# self-invalidates when expected_date rolls over. A MISSING backup is NOT
# memoized -- that is the alarm condition and must be re-probed every tick so
# it keeps warning and so it clears by itself once the object appears.
if [[ -z "${expected_date}" ]]; then
    :   # could not compute a date (both `date` forms failed) — leave "ok"
elif [[ "$(cat "${BACKUP_PROBE_MEMO}" 2>/dev/null)" == "${expected_date}" ]]; then
    backup_status="ok"
elif ! command -v gsutil >/dev/null 2>&1; then
    backup_status="no_gsutil"
    # Not a failure — gsutil may not be available on dev machines
else
    # `timeout` is coreutils: present on the VM, absent on stock macOS (where
    # it is `gtimeout`). Found by the test suite 2026-12-09 -- with no
    # `timeout` on PATH the whole probe exited 127 and the backup was reported
    # MISSING, i.e. a missing TOOL produced a phantom backup incident. If
    # neither binary exists we still probe, just unbounded: an unbounded call
    # is a performance problem, a false "missing" is a false alarm.
    _probe_bound=()
    if command -v timeout >/dev/null 2>&1; then
        _probe_bound=(timeout "${BACKUP_PROBE_TIMEOUT_S}")
    elif command -v gtimeout >/dev/null 2>&1; then
        _probe_bound=(gtimeout "${BACKUP_PROBE_TIMEOUT_S}")
    fi
    # ${a[@]+"${a[@]}"} so an EMPTY array is not an unbound-variable error
    # under `set -u` on bash 3.2.
    ${_probe_bound[@]+"${_probe_bound[@]}"} gsutil -q stat \
        "${GCS_BACKUPS}/hydra_state_${expected_date}.json" >/dev/null 2>&1
    _probe_rc=$?
    if (( _probe_rc == 0 )); then
        backup_status="ok"
        echo "${expected_date}" > "${BACKUP_PROBE_MEMO}" 2>/dev/null || true
    elif (( _probe_rc == 124 )); then
        # `timeout` exits 124 when IT killed the command. A killed probe has
        # learned NOTHING, so reporting "missing" would invent an incident and
        # reporting "ok" would invent an all-clear. It is UNCHECKED -- the same
        # rule the feed-freshness audit runs on: a zero that nobody measured is
        # not a healthy zero.
        backup_status="unchecked"
        WARNINGS+=("GCS backup probe TIMED OUT after ${BACKUP_PROBE_TIMEOUT_S}s for hydra_state_${expected_date}.json — NOT known missing and NOT known present")
    else
        backup_status="missing"
        WARNINGS+=("GCS backup missing: hydra_state_${expected_date}.json (run db_backup.service?)")
    fi
fi

# =========================================================================
# CHECK 9: Variant coverage (I-H1, extended 2026-08-31 to all of B-G) —
# whichever variant holds the LIVE real-paper-order seat MUST be watched; all
# listed variants are watched regardless, so a live-seat swap between EXISTING
# ids needs no change here. ⚠️ It does NOT cover a swap to a NEW id — that is
# exactly how `bl` went unwatched for two months (see the VARIANT_IDS note). Uses check_variant_health() (process + heartbeat + state
# integrity + critical_intervention halt + log staleness). Only runs if the
# unit is installed on this host (a single-bot host without the variant
# units shouldn't false-FAIL).
# =========================================================================
declare -A VARIANT_STATUS
for _vid in "${VARIANT_IDS[@]}"; do
    _unit="hydra_variant_${_vid}"
    if systemctl list-unit-files "${_unit}.service" >/dev/null 2>&1; then
        _pre=${#FAILURES[@]}
        check_variant_health "${_unit}" "${VARIANT_STATE_FILE[${_vid}]}"
        if [[ ${#FAILURES[@]} -gt ${_pre} ]]; then
            VARIANT_STATUS["${_vid}"]="fail"
        else
            VARIANT_STATUS["${_vid}"]="ok"
        fi
    else
        VARIANT_STATUS["${_vid}"]="not_installed"
    fi
done

# =========================================================================
# BUILD RESULT
# =========================================================================
# --- How much of the run budget did this take? -----------------------------
# Appended here, BEFORE `overall` and the JSON line, so a slow run is counted
# in the warnings total rather than discovered after the record is written.
ARGUS_RUN_ELAPSED_S=$(( $(date +%s) - RUN_STARTED_EPOCH ))
if (( ARGUS_RUN_ELAPSED_S >= ARGUS_SLOW_RUN_WARN_S )); then
    WARNINGS+=("ARGUS run took ${ARGUS_RUN_ELAPSED_S}s of its ${ARGUS_TIMEOUT_BUDGET_S}s budget — a run that crosses the budget is KILLED and reports nothing, so treat this as the warning before blindness")
fi

overall="PASS"
if [[ ${#FAILURES[@]} -gt 0 ]]; then
    overall="FAIL"
fi

# Build JSON log entry — replaced Saxo-era keys (token_keeper,
# token_cache, token_age_min) with IBKR-era keys (heartbeat,
# heartbeat_age_min, breaker, breaker_opens_today, backup).
# 2026-08-31: variant_* keys extended from {b,c} to all of b-g.
variants_json=""
for _vid in "${VARIANT_IDS[@]}"; do
    variants_json="${variants_json}\"variant_${_vid}\":\"${VARIANT_STATUS[${_vid}]}\","
done
log_entry=$(cat <<JSONEOF
{"timestamp":"${TIMESTAMP}","status":"${overall}","hydra":"${hydra_status}","heartbeat":"${heartbeat_status}","heartbeat_age_min":"${heartbeat_age_min}","breaker":"${breaker_status}","breaker_opens_today":"${breaker_opens_today}","disk_pct":"${disk_pct}","disk":"${disk_status}","memory_pct":"${memory_pct}","memory":"${memory_status}","swap_pct":"${swap_pct}","swap_in_pps":"${swap_in_pps}","swap_out_pps":"${swap_out_pps}","log":"${log_status}","log_age_min":"${log_age_min}","state_file":"${state_status}","backup":"${backup_status}","run_elapsed_s":${ARGUS_RUN_ELAPSED_S},"run_budget_s":${ARGUS_TIMEOUT_BUDGET_S},${variants_json}"failures":${#FAILURES[@]},"warnings":${#WARNINGS[@]}}
JSONEOF
)

# Append to health log
echo "${log_entry}" >> "${HEALTH_LOG}"

# =========================================================================
# ON FAILURE: write incident report + send alert
# =========================================================================
if [[ "${overall}" == "FAIL" ]]; then
    failure_msg="ARGUS Health Check FAILED at ${TIMESTAMP}"
    for f in "${FAILURES[@]}"; do
        failure_msg="${failure_msg}\n- ${f}"
    done
    for w in "${WARNINGS[@]}"; do
        failure_msg="${failure_msg}\n- [warn] ${w}"
    done
    incident_file="${INCIDENT_DIR}/incident_$(date -u +%Y%m%d_%H%M%S).txt"
    echo -e "${failure_msg}" > "${incident_file}"
    if [[ -x "${VENV_PYTHON}" ]] && [[ -f "${NOTIFY_SCRIPT}" ]]; then
        echo -e "${failure_msg}" | "${VENV_PYTHON}" "${NOTIFY_SCRIPT}" 2>&1 || true
    else
        echo "WARNING: Cannot send alert — notify.py or venv python not found" >&2
    fi
    echo "ARGUS: FAIL (${#FAILURES[@]} failures, ${#WARNINGS[@]} warnings)"
    rm -f "${RUN_MARKER}"
    exit 1
fi

rm -f "${RUN_MARKER}"
# Emit the warning TEXT, not just a count (added 2026-12-09).
#
# Until now `WARNINGS[@]` was iterated ONLY in the FAIL branch, so on a passing
# run every warning collapsed to a number: `ARGUS: PASS (3 warnings)` and
# nothing else, in the journal or anywhere. An operator could not learn what
# they were. That silently covered pre-existing warnings too, including
# "GCS backup missing" — a warning, not a failure, so a night with no backup
# reported as PASS with a count.
#
# Found by CI: the new "previous run never completed" warning was asserted on
# stdout and was not there. Fixing the test alone would have shipped a report
# nobody could read, which is the defect class this whole change is about.
if [[ ${#WARNINGS[@]} -gt 0 ]]; then
    for w in "${WARNINGS[@]}"; do
        echo "ARGUS WARN: ${w}"
    done
fi
echo "ARGUS: PASS (${#WARNINGS[@]} warnings, ${ARGUS_RUN_ELAPSED_S}s of ${ARGUS_TIMEOUT_BUDGET_S}s budget)"
exit 0
