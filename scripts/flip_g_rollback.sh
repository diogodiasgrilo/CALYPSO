#!/usr/bin/env bash
# ROLLBACK of scripts/flip_g_live.sh — hands the live PAPER seat back to bl.
#
#   G  (hydra_variant_g) : dry_run false->true, alerts true->false,
#                          + the undefined-risk acknowledgement REMOVED
#   bl (hydra_variant_bl): dry_run true->false, alerts false->true
#
# The acknowledgement is removed, not left behind: a stale ack means a later
# `dry_run=false` — from a bad merge, a copy-paste, or a hurried operator —
# arms naked shorts with only ONE key. Removing it restores the two-key
# property the gate exists to provide.
#
# ── HARD-ABORTS UNLESS THE ACCOUNT IS FLAT ────────────────────────────────────
# G's positions are NAKED. "Stop the unit and let it expire" is a bounded choice
# for a defined-risk IC and is NOT one here. If G holds anything, FLATTEN IT
# FIRST — stopping the unit does not close positions, and handing the seat to bl
# while a G short is open invites the same-strike merge this swap exists to
# avoid (42% collision rate, measured 2026-12-07).
#
# OPERATOR-RUN (manual), as root. Idempotent.
set -uo pipefail

VENV=/opt/calypso/.venv/bin/python
CFG_G=/opt/calypso/bots/hydra/config/config_variant_g.json
CFG_BL=/opt/calypso/bots/hydra/config/config_variant_bl.json
AGENTS=/opt/calypso/services/agents_config.json
log() { echo "flip_g_rollback: $*"; }

# ── Guard 1 — broker session ──────────────────────────────────────────────────
h=$(curl -s --max-time 6 http://127.0.0.1:8788/health 2>/dev/null || true)
if ! echo "$h" | grep -qE '"connected": ?true'; then
    log "ABORT: broker /health not connected ($h)."
    log "       If this is an EMERGENCY, stop trading directly instead:"
    log "         systemctl stop hydra_variant_g"
    log "       then flatten through the broker before rolling the seat back."
    exit 0
fi

# ── Guard 2 — the account MUST be flat (naked shorts) ─────────────────────────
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
    log "ABORT: could not read broker positions ($openpos) — refusing to roll back blind"
    log "       with possible NAKED shorts open."
    exit 0
elif [ "$openpos" != "0" ]; then
    log "ABORT: broker shows $openpos open position(s) — G may be holding NAKED shorts."
    log "       Stop G, flatten through the broker, THEN re-run this script:"
    log "         systemctl stop hydra_variant_g"
    exit 0
else
    log "account flat (0 open positions) — safe to roll back."
fi

# ── Config edit helper (set, or DELETE when val is the literal __DELETE__) ────
set_key() {
    local label="$1" cfg="$2" key="$3" val="$4"
    runuser -u calypso -- "$VENV" - "$cfg" "$key" "$val" <<'PY'
import json, os, sys
fn, key, val = sys.argv[1], sys.argv[2], sys.argv[3]
d = json.load(open(fn))
parts = key.split(".")
node = d
for p in parts[:-1]:
    node = node.setdefault(p, {})
if val == "__DELETE__":
    removed = node.pop(parts[-1], None)
    print("%s removed (was %r)" % (key, removed))
else:
    node[parts[-1]] = json.loads(val)
    print("%s <- %s" % (key, val))
out = json.dumps(d, indent=2) + "\n"
json.loads(out)
tmp = fn + ".tmp"
open(tmp, "w").write(out)
os.replace(tmp, fn)
PY
    [ $? -ne 0 ] && { log "ABORT: $label edit of $key failed"; exit 1; }
}

# ── STEP 1 — G OFF the live seat FIRST ────────────────────────────────────────
log "STEP 1: G -> dry_run:true, alerts:false, ack REMOVED"
set_key "G" "$CFG_G" "dry_run" "true"
set_key "G" "$CFG_G" "alerts.enabled" "false"
set_key "G" "$CFG_G" "strategy.undefined_risk_live_ack" "__DELETE__"
systemctl restart hydra_variant_g
sleep 10

# ── STEP 2 — bl BACK onto the live seat ───────────────────────────────────────
log "STEP 2: bl -> dry_run:false, alerts:true"
set_key "bl" "$CFG_BL" "dry_run" "false"
set_key "bl" "$CFG_BL" "alerts.enabled" "true"
systemctl restart hydra_variant_bl
sleep 15

if ! systemctl is-active --quiet hydra_variant_bl; then
    log "ERROR: hydra_variant_bl is NOT active after rollback — NO live seat is running."
    journalctl -u hydra_variant_bl -n 20 --no-pager | sed 's/^/    /'
    log "Fix bl and restart it. G is already dry-run, so nothing is trading."
    exit 1
fi

# ── STEP 3 — agents back to bl's DB ───────────────────────────────────────────
log "STEP 3: repoint agents_config.json read_db -> data/variant_bl/backtesting.db"
runuser -u calypso -- "$VENV" - "$AGENTS" <<'PY' || log "  WARN: agent repoint failed — do it by hand"
import json, os, shutil, sys
fn = sys.argv[1]
shutil.copy2(fn, fn + ".bak-rollback-g")
d = json.load(open(fn))
n = 0
def walk(node):
    global n
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "read_db" and isinstance(v, str) and "variant_" in v:
                node[k] = "data/variant_bl/backtesting.db"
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
print("repointed %d read_db path(s); backup at %s.bak-rollback-g" % (n, fn))
PY

# ── STEP 4 — dashboard ────────────────────────────────────────────────────────
log "STEP 4: restart dashboard"
systemctl restart dashboard 2>/dev/null || log "  (dashboard restart skipped — unit not present)"

# ── Verify ────────────────────────────────────────────────────────────────────
report=""
for pair in "bl:hydra_variant_bl:false" "g:hydra_variant_g:true"; do
    label="${pair%%:*}"; rest="${pair#*:}"; unit="${rest%%:*}"; want="${rest##*:}"
    act=$(systemctl is-active "$unit" 2>/dev/null)
    cfg="/opt/calypso/bots/hydra/config/config_variant_${label}.json"
    dr=$(runuser -u calypso -- "$VENV" -c \
        "import json;print(str(json.load(open('$cfg')).get('dry_run')).lower())" 2>/dev/null || echo ERR)
    ok="OK"; [ "$dr" != "$want" ] && ok="MISMATCH(want=$want got=$dr)"
    log "$label: $unit active=$act dry_run=$dr $ok"
    report="${report}${label}(active=${act},dry=${dr}) "
done

log "NOTE: shared/strategy_taxonomy.py still declares g=live. That is cosmetic while"
log "      dry_run wins in live_seat_id(), but swap the statuses back when convenient."

runuser -u calypso -- env CALYPSO_BROKER_URL=http://127.0.0.1:8788 "$VENV" - "$report" <<'PY' || true
import sys
sys.path.insert(0, "/opt/calypso")
report = sys.argv[1] if len(sys.argv) > 1 else ""
try:
    from shared.alert_service import AlertService, AlertType, AlertPriority
    AlertService({"alerts": {"enabled": True}}, "HYDRA").send_alert(
        alert_type=AlertType.API_ERROR,
        title="HYDRA live paper seat rolled back G -> bl ✅",
        message=(f"Variant bl is live paper again; G is dry-run with its "
                 f"undefined-risk acknowledgement removed. State: {report.strip()}."),
        priority=AlertPriority.HIGH,
    )
except Exception as e:
    print("rollback alert failed:", e)
PY

log "done — bl is LIVE paper trading, G is dry-run and un-armed."
