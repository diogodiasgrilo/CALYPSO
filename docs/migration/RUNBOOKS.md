# Incident Runbooks — HYDRA on IBKR

**Purpose:** Diagnostic + resolution steps for every IBKR-specific failure mode the operator might encounter at 3 AM. Each runbook follows: **Symptom → Triage → Root cause → Resolution → Verification → Post-mortem trigger**.

**Audience:** Operator on duty. Assumes basic familiarity with `gcloud compute ssh` + `systemctl` + reading `journalctl -u hydra`.

**Telegram alert names** are quoted exactly so an operator who sees an alert can grep this file for the matching runbook.

**Branch:** `hydra-ibkr-standalone` (or `main` post-merge). Commands assume `/opt/calypso` on the GCP VM.

**Failure-recovery first principle:** if you're unsure, **stop what is trading** and **investigate without time pressure**. The bot stopped is safer than the bot wrong.

> ⚠️ **`systemctl stop hydra` does NOT stop trading.** `hydra` is variant **A**, a dry-run
> shadow (`dry_run: true`) that places no orders. Stopping it halts nothing while the live seat
> keeps trading, which is the worst possible outcome for a command you reach for when unsure.
> This line said `systemctl stop hydra` until 2026-09-19.
>
> 🔴 **And it then said `hydra_variant_b` until 2026-11-22, which was wrong the same way.** The
> live paper seat moved to **`bl`** on **2026-10-09**; `hydra_variant_b` has been the DRY-RUN
> control (`B-A`) ever since, so the emergency-stop command in this runbook stopped a shadow and
> left the live seat trading for six weeks. **Fourth recurrence of this exact defect** — after
> ⚠️ **And the seat moved AGAIN on 2026-12-14: it is now `g`, an UNDEFINED-RISK naked strangle.**
> The stop commands in this file name `hydra_variant_g` and are correct as written. Because G has
> no loss cap, stopping it is **not** by itself safe: `systemctl stop` halts new entries but leaves
> any open naked short in the market. To actually be flat, stop the unit **and** close the position
> (or roll back with `scripts/flip_g_rollback.sh`, which refuses while anything is open).
>
> (continuing the recurrence list) after
> `systemctl stop hydra` (09-19), the GCS DB backup (`ab63407`), and the nightly gating audit
> (2026-11-16). When the seat moves, grep every doc for the OLD unit name.
>
> 🔴 **And it said `hydra_variant_bl` until 2026-12-11 — the SIXTH recurrence, caught this time
> by a test rather than by a human reading the file.** The seat moved to **`g`** on 2026-12-11
> (RB-11). `hydra_variant_bl` is now the dry-run control, so the old command would have stopped
> a shadow and left a **naked, undefined-risk** seat trading — the worst version of this defect
> yet, because `g` has no protective wing behind its stop. It was found when
> `shared/strategy_taxonomy.py` swapped the declared seat and
> `tests/test_runbook_names_the_live_seat_2026_11_22.py` failed on **every** stop command in
> this file. **That is now the maintained path: the test derives the live seat from the taxonomy,
> so the next seat move breaks the build until these commands follow.** Do not re-hardcode a
> seat name anywhere the test cannot see it.
>
> ```bash
> # Stop ALL trading, paper and real money, right now:
> gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra_variant_g hydra_variant_bm"
> # hydra_variant_bm may not exist yet — systemctl will say so and stop the rest. That is fine.
> # The dry-run variants (hydra, bl, b, c, d, e, f, gf, h) can be left running; they cannot
> # place an order. NOTE bl is in that list now and g is NOT — reversed on 2026-12-11.
> ```
>
> Confirm it worked by the account, not by the unit state — `systemctl` says the process is gone,
> it does not say the book is flat:
> ```bash
> gcloud compute ssh calypso-bot --zone=us-east1-b --command='curl -s -X POST http://127.0.0.1:8788/rpc -H "Content-Type: application/json" -d "{\"method\":\"get_positions\",\"args\":[],\"kwargs\":{}}"'
> ```

---

## 🚦 STEP 0 — WHICH BROKER ARE YOU FIXING?

> **Today there is one broker and this step is a no-op. After the real-money cutover there
> are two, and every runbook below becomes ambiguous.** Read this before acting on any of
> them.

Every unqualified `calypso-broker` in this file means the **PAPER** broker. That was
unambiguous when it was written — [`LIVE_MONEY_ARCHITECTURE.md`](LIVE_MONEY_ARCHITECTURE.md)
(2026-09-18) adds a second one, and the sessions are completely independent:

| | paper | real money |
|---|---|---|
| unit | `calypso-broker` | `calypso-broker-live` |
| port | `127.0.0.1:8788` | `127.0.0.1:8789` |
| credentials | `/etc/calypso/ibkr/` | `/etc/calypso/ibkr-live/` |
| IBKR username | paper | **different username** |
| strategies behind it | `hydra`, `hydra_variant_{b,c,d,e,f,g}` | `hydra_variant_bm` |
| log | `logs/broker/broker.log` | `logs/broker-live/broker.log` |

**Identify the broker from the symptom, not from habit:**

```bash
# WHICH strategy is unhealthy? Its unit name is the answer.
#   hydra / hydra_variant_{b..g}  -> paper  -> :8788 -> calypso-broker
#   hydra_variant_bm              -> MONEY  -> :8789 -> calypso-broker-live
curl -s http://127.0.0.1:8788/health   # expect environment=paper, account DUR…
curl -s http://127.0.0.1:8789/health   # expect environment=live,  account NOT starting with D
```

**Two rules that are easy to get backwards at 3 AM:**

1. **Restarting the paper broker does nothing for a real-money fault, and vice versa.** They
   hold separate OAuth sessions on separate usernames. A restart aimed at the wrong one costs
   minutes while real money sits exposed, and it *looks* like you acted.
2. **They cannot evict each other** — the one-session-per-username limit is per USERNAME, and
   these are two usernames. That is the whole reason the design is safe. It also means a
   `competing=true` on one says nothing about the other.

**When a runbook says "stop the bot", stop the AFFECTED one.** `systemctl stop hydra` does not
stop real-money trading; `systemctl stop hydra_variant_bm` does, and it stops nothing else.
Paper is the control the real-money seat is measured against — do not take it down as
collateral.

*(Added 2026-09-19. Before this, the file had 26 references to `calypso-broker` and zero to
the live one, so the correct action after cutover was nowhere written down.)*

---

## RB-1 — Bot says "authenticated but not connected"

> **DEPLOYED (broker mode).** The IBKR session is owned by `calypso-broker`,
> NOT the `hydra*` units. A session-lost / authenticated-but-not-connected /
> competing-session fault is resolved by `sudo systemctl restart calypso-broker`
> and inspected via `journalctl -u calypso-broker`. In broker mode HYDRA's
> `ensure_connected()` (`shared/broker_client.py`) is only a `GET /health`
> probe — it reports the broker's session health and **cannot reconnect**; the
> real `disconnect()` + `connect()` re-auth loop runs inside `calypso-broker`
> (`services/broker/main.py:_maintain()`, the only process that owns the IBKR
> session). Restarting a `hydra*` unit just re-probes the broker's `/health` and
> will NOT re-establish the session. The legacy direct-`IBClient` steps below
> apply ONLY when `CALYPSO_BROKER_URL` is unset (standalone, non-broker mode).

### Symptom
- Telegram alert: `API_ERROR` — "IBKR session lost mid-day"
- `curl -s http://127.0.0.1:8788/health` returns `"connected": false` / `"competing": true`
- `journalctl -u calypso-broker` shows `authenticated=true connected=false`, or repeated
  `ensure_connected: session stale … reconnecting`
- The `hydra*` units log `calypso-broker not holding a session yet … waiting 15s + retrying`

---

## ⚠️ DO NOT RUN A MANUAL `IBClient.connect()` WHILE THE BROKER IS UP

This runbook used to open with "run the auth flow manually to surface the real error", and that
snippet constructs its own `IBClient` and calls `connect()`. **IBKR OAuth 1.0a permits ONE brokerage
session per username**, so on the deployed topology that opens a SECOND session, evicts
`calypso-broker`, and makes the incident you are diagnosing worse — while looking like a diagnostic.
It is preserved in §Legacy below, fenced, for non-broker mode only.

**In an incident: touch `calypso-broker`, not `hydra`.** Restarting a `hydra*` unit cannot repair a
session it does not own — `BrokerClient.ensure_connected()` is only a `GET /health` probe.

---

### Triage (broker mode — the deployed path)

1. **Ask the broker, not the bot:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="curl -s http://127.0.0.1:8788/health"
   ```
   - `"connected": true` → the session is fine; the problem is elsewhere (RB-2 orders, RB-3 data).
   - `"competing": true` → another client holds the session → §Competing session below.
   - `"connected": false` → continue.

2. **Read the broker's own re-auth loop** (it retries every `CALYPSO_BROKER_SESSION_CHECK_S`, default 900s):
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u calypso-broker -n 60 --no-pager | grep -iE 'stage [0-9]/3|session stale|re-auth|competing|410|Gone'"
   ```
   - `stage 1/3 ok … stage 3/3 authenticated=True` then stale again within seconds, plus **410 Gone**
     on `ssodh/init` → **IBKR-side outage or weekend maintenance, not our fault.** The breakers and
     the wait-loop are behaving correctly; wait it out. Confirmed benign on 2026-09-12.
   - Never reaching `stage 1/3` → credentials/activation → step 4.

3. **Restart the broker** (the only action that re-establishes a session):
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl restart calypso-broker && sleep 20 && curl -s http://127.0.0.1:8788/health"
   ```
   The `hydra*` units degrade gracefully through this and pick the session back up on their own —
   **do not restart them to "help"**; that only re-probes `/health`.

4. **If it still will not authenticate:** credentials issue → `LIVE_READINESS_CHECKLIST.md` Gate 5 /
   `deploy/IBKR_CREDENTIALS_SETUP.md`. If IBKR is rejecting the connection outright
   (`IBConnectionError`), check IBKR's status page and wait; record the wait in the journal.

5. **If positions are open and the session cannot be restored during RTH** → this is halt criterion
   **H8** in [`LIVE_HALT_CRITERIA.md`](LIVE_HALT_CRITERIA.md): positions are unmanaged. Stop the
   strategy units and decide explicitly whether to flatten.

### Root cause: competing session

Another client (TWS, the IBKR mobile app, an orphaned `IBClient` python process, or a runbook step
like the legacy one above) holds the one allowed session.

1. Find an orphan process on the VM:
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="ps aux | grep -i ibind | grep -v grep"
   ```
2. Sign the other client out — for the IBKR portal: log in → your name (top right) → Sign Out.
   There is no API for this; it is a browser action.
3. Restart the broker (step 3 above) and watch for `competing=false`.

### Verification
```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="curl -s http://127.0.0.1:8788/health; echo; sudo journalctl -u calypso-broker --since '5 minutes ago' --no-pager | grep -E 'stage 3/3|connected successfully'"
# Expected: {"environment":"paper","account":"DUR049068","status":"ok","connected":true,
#            "authenticated":true,"competing":false}
# `environment` + `account` were added 2026-09-18 (S1). If they are ABSENT, this broker is
# running pre-09-18 code — restart it, because a strategy cannot verify which account it
# reached without them, and hydra_variant_bm REFUSES to start against a broker that
# cannot say.
```
Then confirm the strategies came back:
```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra_variant_bl --since '5 minutes ago' --no-pager | grep -c 'not holding a session'"
# Expected: 0 (they stop waiting once /health reports connected)
```

### Post-mortem trigger
More than once a week → `calypso-broker`'s `_maintain()` re-auth loop is not recovering as designed.
File as P0. (Repeated **410 Gone** during a weekend maintenance window is NOT this.)

---

### §Legacy — non-broker mode ONLY (`CALYPSO_BROKER_URL` unset)

> 🔴 **These steps OPEN AN IBKR SESSION.** Run them only if no `calypso-broker` is running — verify
> with `systemctl is-active calypso-broker` first. On the deployed topology they will evict the
> broker and take all strategy processes offline.

1. Stop the bot to interrupt the restart loop:
   ```bash
   # `hydra` is variant A — a DRY-RUN shadow. Stopping it alone halts no trading.
   # Stop the unit(s) that actually place orders: today that is hydra_variant_bl (the live
   # paper seat since 2026-10-09, dry_run=false), plus hydra_variant_bm once real money runs
   # (see STEP 0). NOTE: hydra_variant_b is `B-A`, a DRY-RUN control since the seat moved —
   # stopping it halts nothing. This said hydra_variant_b until 2026-11-22.
   # If this runbook concerns one specific variant, substitute that unit instead.
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra_variant_g"
   ```
2. Run the auth flow manually to surface the real error:
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -c \"
   from shared.ib_client import IBClient, IBConfig
   from shared.ib_oauth import load_credentials, resolve_environment
   c = IBClient(IBConfig(credentials=load_credentials(resolve_environment())))
   try: c.connect(); print(\\\"OK\\\", c.account_id)
   finally: c.disconnect()
   \"'"
   ```
3. `IBAuthError` → credentials. `IBConnectionError` → IBKR-side; wait and retry.
4. Restart: `sudo systemctl start hydra`.

---

## RB-2 — All orders timing out

> **BROKER MODE (deployed): the `orders` circuit breaker lives in `calypso-broker`, not in the
> strategy.** `BrokerClient.circuit_breakers` is an empty dict on the strategy side, so
> `journalctl -u hydra*` will NOT show the breaker transition that caused this — look at
> `calypso-broker`. Restarting a `hydra*` unit does not reset it; the breaker's own 30s half-open
> probe does, or a broker restart.
> ```bash
> gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u calypso-broker --since '15 minutes ago' --no-pager | grep -E 'CircuitBreaker\[ib.orders\]|HALF_OPEN|OPEN'"
> ```
> ⚠️ **If positions are open and the breaker stays OPEN >5 min during RTH, that is halt criterion
> H7** ([`LIVE_HALT_CRITERIA.md`](LIVE_HALT_CRITERIA.md)) — you cannot exit a position you cannot
> send orders for. Stop the strategy units and decide whether to flatten by other means.

### Symptom
- Telegram alert: `CIRCUIT_BREAKER` — "Cannot place orders — orders breaker tripped — manual intervention required" (Polish Item 1)
- OR every `place_and_wait_for_fill` is returning `status="timed_out"`
- OR journal shows: `CircuitBreaker[ib.orders] CLOSED → OPEN` followed by `Circuit breaker 'ib.orders' is OPEN — refusing call`
- OR positions can't be placed AND can't be cancelled

### Triage
1. **Read the trigger:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra --since '15 minutes ago' --no-pager | grep -E 'CircuitBreaker.*OPEN|orders breaker'"
   ```
2. **Determine if IBKR is up:**
   - Web: https://www.interactivebrokers.com/en/index.php?f=2225 (System Status)
   - Or run the Step-2 probe (which uses the `market` family, not `orders`):
     ```bash
     gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python scripts/probe_ibkr_market_data.py 2>&1 | tail -20'"
     ```
     If probe returns DATA OK → IBKR is up; the issue is specific to the `orders` namespace. Probably an order-validation rejection cycle (e.g., bad strike, repeated tick-size error).
3. **Check current open positions:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -c \"
   from shared.ib_client import IBClient, IBConfig
   from shared.ib_oauth import load_credentials
   c = IBClient(IBConfig(credentials=load_credentials(\\\"paper\\\")))
   c.connect()
   try: print(c.get_positions())
   finally: c.disconnect()
   \"' 2>&1 | tail -20"
   ```

### Root cause
Possibilities (in descending likelihood):
1. **Validation cycle** — bot is repeatedly placing an order IBKR rejects (e.g., strike not in the chain, contract not qualified). Each rejection is a "retryable" exception per `is_retryable` semantics, so the breaker counts it. 5 consecutive → OPEN.
2. **Real IBKR orders-namespace outage** — rare but possible. Status page confirms.
3. **Spurious breaker trip from a 5xx-misuse pattern** that `is_retryable` should have short-circuited but didn't. File as a bug.

### Resolution

**Wait 30 seconds + the next order attempt** for HALF_OPEN probe:
- `half_open_after_seconds: float = 30.0` is the timer.
- BUT the probe only fires on the next request after the timer elapses. If the bot is in a wait state (no new entries until next slot), no probe fires.
- The bot's next entry attempt (10:45 or 11:15) will trigger the probe.

**If the probe fails too** (breaker re-OPENs):
1. Stop the bot:
   ```bash
   # `hydra` is variant A — a DRY-RUN shadow. Stopping it alone halts no trading.
   # Stop the unit(s) that actually place orders: today that is hydra_variant_bl (the live
   # paper seat since 2026-10-09, dry_run=false), plus hydra_variant_bm once real money runs
   # (see STEP 0). NOTE: hydra_variant_b is `B-A`, a DRY-RUN control since the seat moved —
   # stopping it halts nothing. This said hydra_variant_b until 2026-11-22.
   # If this runbook concerns one specific variant, substitute that unit instead.
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra_variant_g"
   ```
2. **Verify no working orders** before any force_reset (orders left in the book would be reactivated on bot restart):
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -c \"
   from shared.ib_client import IBClient, IBConfig
   from shared.ib_oauth import load_credentials
   c = IBClient(IBConfig(credentials=load_credentials(\\\"paper\\\")))
   c.connect()
   try: print(c.get_open_orders())
   finally: c.disconnect()
   \"'"
   ```
3. If there are working orders: cancel them via the IBKR portal manually (the bot's cancel_order would also hit the breaker).
4. Inspect the journal for the validation-cycle pattern (same error N times in a row → known IBKR-rejection issue). File the underlying cause as a bug; don't just reset.
5. Once the root cause is understood, restart:
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl start hydra"
   ```
   The new process gets a fresh breaker state (CircuitBreaker is in-process, not persisted).

**Do NOT** `force_reset()` the breaker without understanding the trigger. The breaker exists to prevent retry storms; bypassing it can pile real money onto a real problem.

### Verification
```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra --since '5 minutes ago' --no-pager | grep -E 'CircuitBreaker.*CLOSED|connected successfully'"
# Expected: probe success OR fresh connect
```

### Post-mortem trigger
ANY orders-breaker trip is a P1. Document in journal + investigate root cause.

---

## RB-3 — SPX/VIX returns None mid-session

> **BROKER MODE (deployed): quotes come from `calypso-broker`, so a data fault is usually the
> broker's, not the strategy's.** Check the broker's `market` / `history` breakers before anything
> else — a strategy restart cannot fix either.
> ```bash
> gcloud compute ssh calypso-bot --zone=us-east1-b --command="curl -s http://127.0.0.1:8788/health; echo; sudo journalctl -u calypso-broker --since '15 minutes ago' --no-pager | grep -E 'CircuitBreaker\[ib\.(market|history)\]'"
> ```
> **Known-benign:** `CircuitBreaker[ib.history] OPEN` **outside market hours** is correct behaviour —
> IBKR returns `500 "Chart data unavailable"` when closed, so each half-open probe fails and the
> breaker re-opens rather than hammering a dead endpoint. It feeds only the EMA trend signal, which
> is informational and does not drive entry type. **Still OPEN during RTH is the real fault.**

### Symptom
- Telegram alert: `DATA_QUALITY` — "First snapshot warmup exhaustion of the day on conid {conid}" (Polish Item 1) OR `DATA_QUALITY` — "25+ snapshot exhaustions today — data flow severely degraded"
- OR `journal | grep` shows: `_read_index_price(SPX) failed` or `get_vix_price returned None` repeatedly
- OR `_check_credit_gate` is skipping every entry with "credit estimation failed" (because MKT-011 can't get quotes)
- OR HYDRA heartbeat shows `SPX: N/A` / `VIX: N/A`

### Triage
1. **Run the Step-2 probe from a separate shell** (does NOT disrupt the bot):
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python scripts/probe_ibkr_market_data.py 2>&1 | tail -40'"
   ```
2. **Read field 6509** in each row (R / D / Z):
   - `'R'` = real-time. Healthy.
   - `'D'` = delayed-only. **Subscription gap** — bot needs real-time for credit gate timing. See "Resolution: delayed-only" below.
   - `'Z'` = frozen. Only expected outside market hours. During regular session = IBKR snapshot service degraded.
3. **Check the warmup-exhaustion counter** (Polish Item 1):
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra --since '1 hour ago' --no-pager | grep -c 'snapshot warmup exhausted'"
   ```
   - 0-2: transient illiquid conid, no action
   - 5-20: degraded service, monitor
   - 25+: HIGH alert should have already fired (Polish Item 1); proceed to "Resolution: degraded service"

### Root cause: degraded IBKR snapshot service
IBKR's snapshot endpoint is having issues. SPX/VIX/options all affected.

### Resolution: degraded service
1. Confirm via IBKR status page.
2. If during a regular session: **stop the bot** to prevent placing trades against null data:
   ```bash
   # `hydra` is variant A — a DRY-RUN shadow. Stopping it alone halts no trading.
   # Stop the unit(s) that actually place orders: today that is hydra_variant_bl (the live
   # paper seat since 2026-10-09, dry_run=false), plus hydra_variant_bm once real money runs
   # (see STEP 0). NOTE: hydra_variant_b is `B-A`, a DRY-RUN control since the seat moved —
   # stopping it halts nothing. This said hydra_variant_b until 2026-11-22.
   # If this runbook concerns one specific variant, substitute that unit instead.
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra_variant_g"
   ```
3. Wait for IBKR to recover (status page green) + Step-2 probe shows `6509='R'` again.
4. Restart:
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl start hydra"
   ```
5. Document the outage + duration in the journal.

### Root cause: delayed-only subscription
The IBKR account doesn't have real-time entitlement for the index. SPX/VIX show `6509='D'` (delayed).

### Resolution: delayed-only
1. Verify subscription state in the IBKR account portal: Settings → Account Configuration → Market Data Subscriptions.
2. For SPX index: need "US Securities Snapshot and Futures Value Bundle" or equivalent (includes real-time VIX).
3. Subscribe; propagation can take up to 24h. **Do NOT trade live on delayed data.**

### Root cause: bot ignored `6509='Z'` during off-hours

Not a real problem. The bot suppresses `_read_index_price` failures outside market hours.

### Verification
```bash
# Step-2 probe shows R on all 3 instruments
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python scripts/probe_ibkr_market_data.py 2>&1 | grep \"6509\"'"
```

### Post-mortem trigger
2+ DATA_QUALITY alerts in a single trading week → review subscription stack with IBKR + tighten ARGUS data-flow check.

---

## RB-4 — Session stolen by another client

> **DEPLOYED (broker mode).** The IBKR session is owned by `calypso-broker`, not
> the `hydra*` units. A stolen / competing session is cleared by signing out the
> other client and then `sudo systemctl restart calypso-broker` (inspect via
> `journalctl -u calypso-broker`) — restarting a `hydra*` unit only re-probes the
> broker's `/health` and cannot re-establish the IBKR session, because in broker
> mode HYDRA's `ensure_connected()` is a probe only (the re-auth loop lives in
> `calypso-broker`, the single process that holds the session). The
> stop/start-`hydra` steps below apply ONLY when `CALYPSO_BROKER_URL` is unset
> (standalone, non-broker mode).

### Symptom
- Telegram alert: `API_ERROR` — "IBKR session lost mid-day — likely competing session" (Polish Item 1)
- AND journal shows: `Auth status: ... competing=true`
- HYDRA exits + auto-restarts in a loop, EACH restart hits competing=true.

### Triage
1. **Identify the other client:**
   - IBKR Client Portal web (https://www.interactivebrokers.com/en/home.php → login)
   - TWS or IBKR Mobile app
   - Another `IBClient` process (orphan Python from earlier debugging?):
     ```bash
     gcloud compute ssh calypso-bot --zone=us-east1-b --command="ps aux | grep -E 'ibind|ib_client|IbkrClient' | grep -v grep"
     ```
   - The dashboard (no — dashboard does NOT import `IBClient`, verified)
   - The Step-2 probe IF run while the bot is also running (the probe constructs its own `IBClient` → competes)

### Root cause
Each new IBKR Web API session "wins" — older sessions get evicted (Last-In-Wins). If you ran the probe at 11:00 ET while the bot was running, the probe stole the bot's session for the duration of the probe.

### Resolution
1. **Stop the bot** (interrupt the restart loop):
   ```bash
   # `hydra` is variant A — a DRY-RUN shadow. Stopping it alone halts no trading.
   # Stop the unit(s) that actually place orders: today that is hydra_variant_bl (the live
   # paper seat since 2026-10-09, dry_run=false), plus hydra_variant_bm once real money runs
   # (see STEP 0). NOTE: hydra_variant_b is `B-A`, a DRY-RUN control since the seat moved —
   # stopping it halts nothing. This said hydra_variant_b until 2026-11-22.
   # If this runbook concerns one specific variant, substitute that unit instead.
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra_variant_g"
   ```
2. **Sign out the other client.** For the IBKR portal: top-right name → Sign Out.
3. **Kill any orphan probe / `IBClient` Python processes:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo pkill -f 'probe_ibkr|ibind'"
   ```
   (This is the rare safe exception to the 'no kill' rule — these are not systemd-managed.)
4. **Restart HYDRA:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl start hydra"
   ```
5. Watch journal for clean auth flow (no `competing=true`).

### Verification
```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra --since '2 minutes ago' --no-pager | grep -E 'competing|connected successfully'"
# Expected: "competing=false" + "connected successfully"
```

### Post-mortem trigger
If the competing client wasn't run by the operator (you, the operator, ran nothing): security concern — investigate IBKR account access logs.

---

## RB-5 — VM deploy broken — rollback

> **BROKER MODE (deployed): restart order is `calypso-broker` FIRST, then the strategies.**
> ⚠️ **If the bad deploy touched `shared/` code the broker imports** (`ib_client.py`,
> `broker_service.py`, `ib_retry.py`, `ib_oauth.py`, `alert_hooks.py`), the broker is holding LOADED
> BYTECODE — a `git pull` does not update a running process. The strategies forward new kwargs
> blindly over `/rpc`, so an un-restarted broker on old code raises
> `TypeError: unexpected keyword argument …` → `BrokerError` → **the bot goes blind and skips every
> entry**. This is the 2026-06-08 modularity deploy bug. Roll back, then restart the broker BEFORE
> the strategies, and prove the signature is live:
> ```bash
> gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl restart calypso-broker && sleep 15 && curl -s http://127.0.0.1:8788/health"
> ```
> ⚠️ **A branch switch or revert can also overwrite `config_variant_*.json`** despite `skip-worktree`
> — re-verify every live variant's `dry_run`, `contracts_per_entry` and `alerts.email` afterwards.

### Symptom
- `systemctl status hydra` shows `failed` (not `active` or `inactive`)
- OR HYDRA crash-loops past `StartLimitBurst=5` and systemd refuses further restarts
- OR `journalctl -u hydra -n 100` shows a clear Python traceback / ImportError / config-load error after a recent `git pull`

### Triage
1. **Read the failure:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra -n 100 --no-pager"
   ```
2. **Identify the recent change:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && git log -5 --format=\"%h %ai %s\"'"
   ```
3. **Classify the failure:**
   - **ImportError / syntax error** → bad code on the branch tip
   - **OSError / file-not-found on `/etc/calypso/ibkr/*.cred`** → credentials issue, see Gate 5 of `LIVE_READINESS_CHECKLIST.md`
   - **IBAuthError on startup** → IBKR-side or credentials, see RB-1
   - **`load_credentials("paper")` raising RuntimeError on empty $CREDENTIALS_DIRECTORY** → systemd's `LoadCredentialEncrypted=` failed, see `deploy/IBKR_CREDENTIALS_SETUP.md` pre-start verification

### Resolution: code regression → rollback

1. **Identify the last known good commit** — the previous trading day's commit, or per the merge tag:
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && git log --oneline -20'"
   ```
2. **Hard-reset the VM checkout to the last good commit:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && git fetch origin && git reset --hard <LAST_GOOD_SHA>'"
   ```
3. **Clear Python bytecode cache** (always after any git change):
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && find bots shared -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null; echo Cache cleared'"
   ```
4. **Restart:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl reset-failed hydra && sudo systemctl restart hydra"
   ```
   (`reset-failed` clears the `StartLimitBurst` counter so systemd will try again.)
5. **Verify:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl status hydra"
   # Expected: active (running)
   ```

### Resolution: credentials regression → rotate

Follow `deploy/IBKR_CREDENTIALS_SETUP.md` to re-encrypt the affected credential. The pre-start verification section will catch typos before `systemctl start` is attempted.

### Resolution: state-file corruption → restore from snapshot

If `journalctl` shows `json.decoder.JSONDecodeError` on `hydra_state.json` load:

> **Per-variant paths.** The commands below use strategy **A**'s paths
> (`data/hydra_state.json`, `data/state_snapshots/`, unit `hydra`). For a
> variant, substitute the variant tree and unit: variant **B** →
> `data/variant_b/hydra_state.json`, `data/variant_b/state_snapshots/`, unit
> `hydra_variant_b`; the **live seat `g`** (since 2026-12-14) → `data/variant_g/...`, unit
> `hydra_variant_g`; the former seat **`bl`** → `data/variant_bl/...`, unit
> `hydra_variant_bl`; variant **C** → `data/variant_c/...`, unit
> `hydra_variant_c`. Restoring A's file over a variant (or vice-versa)
> corrupts the wrong bot.

1. **Stop the bot** (it's auto-restarting; interrupt the loop):
   ```bash
   # `hydra` is variant A — a DRY-RUN shadow. Stopping it alone halts no trading.
   # Stop the unit(s) that actually place orders: today that is hydra_variant_bl (the live
   # paper seat since 2026-10-09, dry_run=false), plus hydra_variant_bm once real money runs
   # (see STEP 0). NOTE: hydra_variant_b is `B-A`, a DRY-RUN control since the seat moved —
   # stopping it halts nothing. This said hydra_variant_b until 2026-11-22.
   # If this runbook concerns one specific variant, substitute that unit instead.
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra_variant_g"
   ```
2. **List available state-file snapshots** (Polish Item 5):
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="ls -lat /opt/calypso/data/state_snapshots/ | head -10"
   ```
3. **Restore the most recent valid one:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso cp /opt/calypso/data/state_snapshots/hydra_state.pre_restart_<TIMESTAMP>.json /opt/calypso/data/hydra_state.json"
   ```
4. **Verify it's valid JSON before restart:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -c \"import json; json.load(open(\\\"data/hydra_state.json\\\"))\" && echo OK'"
   ```
5. **Restart:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl reset-failed hydra && sudo systemctl restart hydra"
   ```

### Verification
```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl status hydra --no-pager"
# AND
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra --since '2 minutes ago' --no-pager | tail -20"
```

### Post-mortem trigger
Any rollback is automatic P0 — file the underlying cause, add a regression test before re-attempting the deploy.

---

## RB-6 — Naked short detected, bot still running

> **BROKER MODE (deployed): the close goes through `calypso-broker`.** If the handler reports
> `FAILED to close naked short`, check the broker's `orders` breaker before assuming a strategy bug —
> a manual close will fail the same way (see RB-2).
> ⚠️ **A naked short is halt criterion H6** ([`LIVE_HALT_CRITERIA.md`](LIVE_HALT_CRITERIA.md)):
> undefined risk. Halt first, diagnose second.
> ⚠️ **Verify flatness by QUANTITY, never by row count** — IBKR returns rows with `quantity 0` for
> expired contracts, so `len(positions)` is not flatness and has misled this project before.

### Symptom
- Telegram alert: **CRITICAL** `NAKED_POSITION` — "NAKED SHORT: {leg_name} (position {uic}) - closing immediately"
- AND journal shows: `HANDLING NAKED SHORT: ...` + either `Closed naked short ...` (good — handler succeeded) or `FAILED to close naked short` (bad — needs intervention)

### Triage

**FIRST: Determine if the naked short was actually closed.**

```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra --since '15 minutes ago' --no-pager | grep -E 'NAKED|naked_short'"
```

Look for:
- `Closed naked short {uic} via order ...` → handler succeeded, no action needed (alert was informational; the handler did its job)
- `FAILED to close naked short` → handler failed, manual close required NOW
- `Exception closing naked short` → handler crashed, manual close required NOW

### Root cause

A NAKED_POSITION alert means: at some point during entry placement, a SHORT leg filled but the corresponding LONG leg either didn't fill or had its fill detection fail. The bot detected this asymmetry post-fill and attempted to close the short via market order.

The C1 fix made this path correctly use `uic` (conid) instead of `pos_id`. A C1 regression would manifest here.

### Resolution: handler succeeded

No action. The short was closed; the trade is over. Confirm via:

```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -c \"
from shared.ib_client import IBClient, IBConfig
from shared.ib_oauth import load_credentials
c = IBClient(IBConfig(credentials=load_credentials(\\\"paper\\\")))
c.connect()
try:
    for p in c.get_positions():
        print(p.get(\\\"conid\\\"), p.get(\\\"position\\\"), p.get(\\\"contractDesc\\\"))
finally: c.disconnect()
\"'"
```

Expected: the conid mentioned in the alert is NOT in the position list (position = 0 or absent).

### Resolution: handler failed (URGENT — manual close required)

**Stop the bot to prevent further side effects:**

```bash
# `hydra` is variant A, a DRY-RUN shadow — stopping it halts no trading.
# Stop what actually trades: hydra_variant_g (the live seat since 2026-12-14), plus
# hydra_variant_bm once real money runs (see STEP 0). hydra_variant_bl and
# hydra_variant_b are DRY-RUN controls and halt nothing. (Said hydra_variant_b
# until 2026-11-22 and hydra_variant_bl until 2026-12-11.)
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra_variant_g"
```

**Manually close the naked short via the IBKR portal** (NOT via a script — at this point we don't know what's wrong with the bot's close path):

1. Log into the IBKR Client Portal (web).
2. Account → Positions.
3. Find the position with the matching conid.
4. Close it via "Trade" → "Close Position" → confirm.

**After manual close, investigate the failure:**

```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo journalctl -u hydra --since '1 hour ago' --no-pager | grep -A 5 -B 5 'NAKED_SHORT_CLOSE_FAILED'"
```

The handler logs the error reason. Common causes:
- `breaker OPEN` → see RB-2
- `IBAuthError` mid-session → see RB-1
- `connection reset` / `timed out` → likely transient; retry the close after stopping
- Anything else → likely a code regression; file P0 bug; do not restart the bot until root cause is understood.

### Verification

```bash
# Position is gone
gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -c \"
from shared.ib_client import IBClient, IBConfig
from shared.ib_oauth import load_credentials
c = IBClient(IBConfig(credentials=load_credentials(\\\"paper\\\")))
c.connect()
try:
    targets = [p for p in c.get_positions() if int(p.get(\\\"conid\\\", 0)) == <CONID_FROM_ALERT>]
    print(\\\"REMAINING:\\\" , targets if targets else \\\"NONE\\\")
finally: c.disconnect()
\"'"
# Expected: REMAINING: NONE
```

### Post-mortem trigger
ANY naked-short event (handler succeeded OR failed) is P0. File a journal entry with:
- Why did the asymmetry happen (which long leg didn't fill, and why)?
- What did the handler do (the alert log + the close log)?
- Was the bot's recovery correct?
- Should the entry order have prevented this via a different sequence or limit?

This is the C1 family of bugs — exactly the failure mode the P7 audit closed. A naked-short event means we need to re-verify C1 hasn't regressed.

---

## RB-7 — Backup restore procedure (rarely run, must be rehearsed)

Not a failure mode by itself — but referenced by `LIVE_READINESS_CHECKLIST.md` Gate 7 as a test that must be rehearsed in the last 30 days.

> **Two different procedures live here. Do not confuse them.**
> **A. REHEARSAL** (§A) is NON-DESTRUCTIVE — it restores to a scratch directory and proves the
> artefacts are usable. This is what Gate 7 asks for, and what you should run every 30 days.
> **B. REAL RESTORE** (§B) OVERWRITES live data and is only for an actual incident.
> The old version of this runbook documented only B and called it the rehearsal. Running it as a
> drill would overwrite a healthy live state file with a days-old copy — causing the incident it is
> meant to prepare for.

### When to run a REAL restore (§B)
- State file is corrupted and snapshots from Polish Item 5 don't go back far enough
- `backtesting.db` corrupted and you want yesterday's data back
- VM rebuild

---

### §A — REHEARSAL (non-destructive, Gate 7)

Restores into `/tmp/rb7_rehearsal` and never touches `/opt/calypso/data`. Substitute the live
variant (`variant_readers.live_seat_id()` — **B** today) and a recent date.

```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --command='sudo -u calypso bash -s' <<'EOF'
set -uo pipefail
R=/tmp/rb7_rehearsal; rm -rf $R; mkdir -p $R
B=gs://calypso-backups; PY=/opt/calypso/.venv/bin/python; V=variant_b

# 1. restore to SCRATCH.
#    Pick the most recent backup that EXISTS. This used to be D=$(date -u +%Y%m%d),
#    but db_backup.timer fires at 23:00 UTC — so "today's" backup does not exist for
#    23 hours of every day and the rehearsal failed at step 1 unless you happened to
#    run it late at night (found 2026-09-19, running it at 08:46 UTC).
D=$(gsutil ls "$B/${V}_backtesting_*.db" 2>/dev/null | sed 's/.*_\([0-9]\{8\}\)\.db/\1/' | sort | tail -1)
echo "rehearsing against ${V} backup dated: $D"
gsutil -q cp $B/${V}_backtesting_$D.db     $R/backtesting.db
gsutil -q cp $B/${V}_hydra_state_$D.json   $R/hydra_state.json
gsutil -q cp $B/${V}_hydra_metrics_$D.json $R/hydra_metrics.json

# 2. is it sound? integrity + schema + row counts
$PY - "$R/backtesting.db" <<'PYEOF'
import sqlite3, sys
c = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
print("integrity:", c.execute("PRAGMA integrity_check").fetchone()[0])
print("schema  :", c.execute("SELECT value FROM schema_info WHERE key='version'").fetchone()[0])
for t in ("trade_entries","trade_stops","daily_summaries"):
    print(f"{t:<16}", c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
PYEOF

# 3. would the BOT accept it? (the check that actually matters)
cd /opt/calypso && $PY -c "
import sys; sys.path.insert(0,'/opt/calypso')
from shared.data_recorder import DataRecorder, SCHEMA_VERSION
print('ensure_schema:', DataRecorder('$R/backtesting.db').ensure_schema(), 'expects v%d' % SCHEMA_VERSION)"

# 4. JSON artefacts parse
$PY -c "
import json; [json.load(open(f)) for f in ('$R/hydra_state.json','$R/hydra_metrics.json')]
print('state + metrics JSON: OK')"
EOF
```

**PASS criteria:** `integrity_check` = `ok`; schema version equals the code's `SCHEMA_VERSION`;
row counts are non-zero and close to live; `ensure_schema()` returns `True`; both JSON files parse.
**Record the run below.**

---

### §B — REAL RESTORE (destructive — incident only)

1. **List available GCS backups:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso gsutil ls gs://calypso-backups/ | tail -10"
   ```
2. **Stop the affected unit** (the LIVE variant, not `hydra`, unless A is the one broken —
   the live seat is **`g`** since 2026-12-14 — it was `bl` from 2026-10-09, and this said
   `hydra_variant_b` until 2026-11-22):
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl stop hydra_variant_g"
   ```
3. **Snapshot what you are about to overwrite** — you may need it if the backup is worse:
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso cp /opt/calypso/data/variant_b/hydra_state.json /opt/calypso/data/variant_b/hydra_state.json.pre_restore_\$(date -u +%Y%m%dT%H%M%SZ)"
   ```
   For a **database**, never `cp` — it is WAL-mode and a file copy can drop committed rows. Use
   `shared/db_backup.py:safe_db_backup()`.
4. **Restore the file:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso gsutil cp gs://calypso-backups/variant_b_hydra_state_20260911.json /opt/calypso/data/variant_b/hydra_state.json"
   ```
5. **Validate JSON:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo -u calypso bash -c 'cd /opt/calypso && .venv/bin/python -c \"import json; json.load(open(\\\"data/variant_b/hydra_state.json\\\"))\" && echo OK'"
   ```
6. **Restart:**
   ```bash
   gcloud compute ssh calypso-bot --zone=us-east1-b --command="sudo systemctl start hydra_variant_b"
   ```

### Rehearsal cadence
- Repeat: every 30 days (per LIVE_READINESS_CHECKLIST Gate 7)
- After any GCS bucket policy change

### Rehearsal log

| Date | By | Result | Notes |
|---|---|---|---|
| 2026-09-19 | Claude | **PASS** | Second rehearsal; 30-day clock reset to **2026-10-19**. Restored `variant_b_backtesting_20260918.db` (34.9 MB) + state + metrics to scratch: `integrity_check ok`, schema **v17** = code's `SCHEMA_VERSION`, 297 trade_entries / 115 trade_stops / 96 daily_summaries / 80,634 market_ticks, latest trade 2026-09-15; `ensure_schema()` **True**; both JSON artefacts parsed; counts **matched live exactly** (297/115/96 both sides, no drift); live DB mtime unchanged. **Found the date bug above** — the procedure asked for *today's* backup, which does not exist until 23:00 UTC, so a morning rehearsal failed at step 1. Now auto-detects the latest. |
| 2026-09-12 | Claude (operator-approved) | **PASS** | First rehearsal ever run. Restored `variant_b_backtesting_20260912.db` (32 MB) + state + metrics to scratch: `integrity_check ok`, schema **v17** (4/4 v17 columns), 287 trade_entries / 113 trade_stops / 91 daily_summaries / 77,875 market_ticks, latest trade 2026-09-11; `DataRecorder.ensure_schema()` **True**; both JSON artefacts parsed; counts **matched live exactly** (no drift); live data untouched. **The rehearsal found a real gap first — see below.** |

> **What the first rehearsal found (2026-09-12):** there was **nothing to restore for the live
> seat**. `db_backup.sh` copied variant A's `backtesting.db`/`hydra_metrics.json` plus every
> variant's *state* file, but no variant's **database or metrics** — so B, the live paper seat, had
> its entire trading record and lifetime P&L on one VM disk with no off-box copy, while the *gating*
> backup protected a dry-run shadow. Fixed in `ab63407` (seat-agnostic; every `backtesting.db` is now
> gating). The restore above was performed against the first backup produced by the fixed script.

## RB-10 — Chaos test (LIVE_READINESS_CHECKLIST Gate 4)

Crash the live seat with SIGKILL and prove it comes back correctly. **Run it only via
`scripts/chaos_test.sh`** — that script is the project's ONE sanctioned `kill -9`, and it carries the
guards that make it defensible (refuses inside RTH, refuses unless the broker is connected, refuses
unless the account is flat **by quantity** — IBKR returns qty-0 rows for expired contracts).

```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot \
  --command="sudo bash /opt/calypso/scripts/chaos_test.sh"     # default: hydra_variant_b
```

**PASS criteria:** unit restarts automatically; state file still parses as JSON; no leftover `.tmp`
atomic-write residue; recovery log shows POSITION RECOVERY; account still flat afterwards.

**Two criteria corrections** (the original Gate-4 wording was unachievable):
- **NOT "restart < 30s".** The units set `RestartSec=30`, so a correct restart is **≥30s**. Do not
  fail a good run on this.
- **NOT "mid-trade-attempt".** That needs an in-flight order, i.e. RTH, which the script refuses.
  This covers crash → restart → recovery → reconciliation. The crash-between-placing-and-recording
  case rests on cOID dedup (`_ensure_coid`; IBKR dedupes server-side), which is unit-tested. A true
  mid-order test is a separate, riskier exercise and an operator decision.

### Chaos test log

| Date | Unit | Result | Detail |
|---|---|---|---|
| 2026-09-12 | `hydra_variant_b` (live seat) | **PASS** | First chaos test ever run. Guards passed (Sat 13:44Z, broker connected, account flat). SIGKILL pid 1577074 → restarted in **33s** as pid 1591335. State JSON **still valid** (43 keys). `ExecStartPre` snapshot fired (`pre_restart_20260912_134513Z.json`; count stayed 50 because 50 is the retention cap — `retention: removed 1 snapshot(s)`). **0** leftover `.tmp` residue, confirming the atomic-write path. Recovery log: `POSITION RECOVERY: reconstructing today's session from the state file… no prior session for today — starting fresh`, then `DataRecorder initialized`. Account **still flat** — no orphan, no duplicate. |

> **Benign noise seen during the run:** `CircuitBreaker[ib.history] is OPEN` warnings. Not a fault —
> IBKR returns `500 "Chart data unavailable"` outside market hours, so each half-open probe fails and
> the breaker correctly re-opens rather than hammering a dead endpoint. Chart data feeds only the EMA
> trend signal, which is informational and does not drive entry type. Expect it to clear when the
> market reopens; if it is still open during RTH, that IS worth chasing.

---

## RB-8 — Flip a variant from dry-run to LIVE paper trading

> **Historical example — see RB-9 below for the current live-seat-swap procedure.**
> RB-8 documents the 2026-06-02 A+C go-live (`flip_ac_live.sh`),
> which is still valid for flipping **A** on its own, but is NOT how the live paper seat is moved between
> the narrow-width Brandon variants today — that's RB-9. Under stress, confirm which variant you actually
> need to act on before running either script.

**When:** an operator decides to take a variant from `dry_run:true` (simulation) to
`dry_run:false` (real paper orders) — e.g. the 2026-06-02 A+C go-live. **This is a
deliberate, manual operator action. There is intentionally NO auto-flip timer for
A+C** (a date-pinned auto-flip is a go-live footgun — a clock change or a leftover
unit could re-fire it).

> Paper-only reminder: this branch trades the IBKR **paper** account regardless of
> `dry_run`. "LIVE" here means "places real paper orders", not real money.

### Preconditions (the flip scripts hard-gate on these)
1. **Broker session healthy now:** `curl -s http://127.0.0.1:8788/health` shows
   `"connected": true`. The flip aborts (exit 0, no change) if not.
2. **A fresh same-ET-day paper-smoke PASS sentinel** exists at
   `/opt/calypso/data/smoke/last_pass.txt` with a line `^<today-ET> PASS`. The smoke
   places a real 1-contract paper round-trip THROUGH the broker and writes the
   sentinel (ET-dated) only on a clean fill+close. Guard 2 aborts without it.

### Procedure
```bash
# 1. (Same ET day as the flip) run a fresh paper-smoke so the sentinel is today's.
#    The smoke is hard-gated to a paper (DU…) account; it also flips A via its
#    ExecStartPost on a clean PASS (flip_a_live.sh).
sudo systemctl start broker-paper-smoke
sudo journalctl -u broker-paper-smoke -n 40 --no-pager   # expect "FULL ROUND TRIP OK" + "wrote PASS sentinel … ET"
cat /opt/calypso/data/smoke/last_pass.txt                # expect "<today-ET> PASS"

# 2. AFTER the 16:00 ET close + after-hours settlement, flip A + C (B stays dry-run).
#    Idempotent + guarded; safe to re-run. Run as root (it restarts the units).
sudo /opt/calypso/scripts/flip_ac_live.sh
sudo journalctl -u hydra -u hydra_variant_c -n 40 --no-pager   # confirm restart, no "DRY RUN" lines

# 3. Verify the flip stuck.
for c in config.json config_variant_c.json; do
  sudo -u calypso /opt/calypso/.venv/bin/python -c \
    "import json;print('$c', json.load(open('/opt/calypso/bots/hydra/config/$c'))['dry_run'])"
done
# Expect: config.json False ; config_variant_c.json False
```

### Abort/skip behavior (by design)
- Broker not connected → "ABORT: broker /health not connected" → leaves dry-run.
- No fresh ET-day sentinel → "ABORT: no fresh (… ET) paper-smoke PASS sentinel" →
  run step 1 first.
- A variant already `dry_run:false` → "dry_run is 'False' (not True) — no change".

### Rollback (revert to dry-run)
```bash
sudo -u calypso /opt/calypso/.venv/bin/python - <<'PY'
import json
for fn in ("/opt/calypso/bots/hydra/config/config.json",
           "/opt/calypso/bots/hydra/config/config_variant_c.json"):
    d = json.load(open(fn)); d["dry_run"] = True
    open(fn, "w").write(json.dumps(d, indent=2) + "\n")
    print("reverted", fn)
PY
sudo systemctl restart hydra hydra_variant_c
```

---

## RB-9 — Swap the live-paper seat between two 0DTE-IC variants (B↔C)

**When:** an operator decides to move which 0DTE-IC variant (B or C) holds the live paper seat — e.g. the
2026-07-24 swap that moved live trading from C to B (7c, 7-slot grid). Unlike RB-8 (which independently flips
one variant from dry-run to live), this is a coordinated **two-variant swap**: the outgoing variant goes dry
FIRST, then the incoming variant goes live — the narrow-width Brandon variants trade the same underlyings on
the one shared paper account, so they must never both be live at once (IBKR merges positions at the same
`(conid, side)`). **A is never touched by this procedure.**

### Preconditions (`flip_bc_swap.sh` hard-gates on all of these)
1. **Broker session healthy now:** `curl -s http://127.0.0.1:8788/health` shows `"connected": true`. Aborts
   (exit 0, no change) if not.
2. **A fresh same-ET-day paper-smoke PASS sentinel** at `/opt/calypso/data/smoke/last_pass.txt` — same
   mechanism as RB-8's Guard 2.
3. **The overlay over-placement fix is deployed** — `_brandon_unwind_overlay_legs` must exist in
   `bots/hydra/brandon/strategy.py`. B places defensive overlays live; the pre-fix code over-placed each
   overlay leg `contracts_per_entry`-fold and could truncate into a naked short. The swap refuses to put B on
   the live seat on unpatched code.
4. **B's concentration cap fits its overlay load (B4 coherence)** — with overlays enabled,
   `max_contracts_per_underlying` must cover the full entry grid plus an equal overlay allowance, else every
   overlay is silently unwound by ORDER-006 (quietly defeating B's defense). The script computes the required
   cap and aborts if undersized (warns and proceeds only if it can't verify).
5. **The shared paper account must be FLAT** — checked live against the broker (authoritative), not a state
   file. Run this AFTER the close + after-hours settlement, once the day's 0DTE positions have expired.

### Procedure — swap C → B (generalizes to any two 0DTE-IC variants)
```bash
# 1. Same ET day: run a fresh paper-smoke so the sentinel is today's
sudo systemctl start broker-paper-smoke
sudo journalctl -u broker-paper-smoke -n 40 --no-pager   # expect "wrote PASS sentinel … ET"

# 2. Set the incoming variant's desired live sizing BEFORE swapping — the script does NOT
#    change contract size or the position cap (edit config_variant_b.json: contracts_per_entry,
#    max_contracts_per_underlying)

# 3. AFTER the close + after-hours settlement, with the account flat: run the swap
sudo /opt/calypso/scripts/flip_bc_swap.sh
sudo journalctl -u hydra_variant_b -u hydra_variant_c -n 40 --no-pager

# 4. Verify the flip stuck
for v in b c; do
  sudo -u calypso /opt/calypso/.venv/bin/python -c \
    "import json;print('$v', json.load(open('/opt/calypso/bots/hydra/config/config_variant_$v.json'))['dry_run'])"
done
# Expect: b False ; c True
```

Order matters (swap-audit B5): C is set `dry_run:true` + `alerts.enabled:false` FIRST and restarted, THEN B is
set `dry_run:false` + `alerts.enabled:true` and restarted, THEN `dashboard` is restarted so its WebSocket/widget
canonical view re-resolves onto the new live seat (the request-scoped `/api/*` endpoints already follow the
live seat per-request with no restart needed).

### What the swap already handles — verify, don't manually redo
The dashboard's canonical/WS/widget/legacy views, `is_live`/`is_primary`, the cumulative-card baseline, and the
Telegram alert identity all resolve **dynamically** off the live seat
(`dashboard/backend/services/variant_readers.py` `live_seat_id()`), and B/C's `dry_run` + `alerts.enabled` are
flipped by the script itself. Post-flip, **verify** these rather than re-wiring them by hand:
- Dashboard main page / picker shows the new live variant labeled live, the outgoing one labeled dry-run/shadow.
- The cumulative card's baseline has moved to the new live seat and isn't blending the outgoing variant's
  dry-run/live history into the incoming variant's "live" P&L.
- `services/agents_config.json` (HERMES/CLIO/HOMER `data_source`/`read_db`) resolves against the new live
  variant's DB — check the next HERMES/CLIO/HOMER report narrates the right variant before trusting it.
- Telegram alerts arrive tagged for the new live variant.

### Abort/skip behavior (by design)
- Broker not connected → `"ABORT: broker /health not connected"` → leaves B/C unchanged.
- No fresh ET-day sentinel → `"ABORT: no fresh (… ET) paper-smoke PASS"` → run the smoke first.
- Overlay fix not deployed → `"ABORT: overlay over-placement fix NOT deployed"` → deploy the fix, clear
  `__pycache__`, restart `hydra_variant_b`, then retry.
- B's cap undersized for its overlay load → `"ABORT: B cap too small for its overlay load"` → raise
  `max_contracts_per_underlying` in `config_variant_b.json` first.
- Account not flat → `"ABORT: broker shows N open position(s)"` → wait for settlement, or flatten first
  (`flatten_paper_account.py --execute`).

### Rollback (hand the live seat back)
```bash
sudo /opt/calypso/scripts/flip_bc_rollback.sh
```
`flip_bc_rollback.sh` **hard-aborts unless the account is already flat** — flipping B to dry-run does NOT
close, manage, or even monitor B's open positions, so a live position would ride to expiry **unmanaged**.
Flatten B FIRST while it is still live:
```bash
sudo -u calypso CALYPSO_BROKER_URL=http://127.0.0.1:8788 \
    /opt/calypso/.venv/bin/python /opt/calypso/scripts/flatten_paper_account.py --execute
```
then confirm flat and re-run. Easiest path: run it AFTER the close + settlement, once the day's 0DTE positions
have expired on their own. Order-matters + dashboard-restart + verify-don't-redo notes apply in reverse (B off
the live seat first, then C on, then `dashboard` restart, then re-verify the dynamic views/baseline/agents
config followed C back).

---

## RB-11 — Promote variant G (UNDEFINED RISK) to the live paper seat, displacing `bl`

**When:** an operator decides the live paper seat should move from `bl` (7c defined-risk IC) to **G**
(1c 0DTE SPX **naked short strangle**) in order to test real orders and real fills on an
undefined-risk structure. Scripts: [`flip_g_live.sh`](../../scripts/flip_g_live.sh) /
[`flip_g_rollback.sh`](../../scripts/flip_g_rollback.sh).

**How this differs from RB-9.** RB-9 swaps two structurally identical IC variants. Here the incoming
variant has **no protective wings and no loss cap**, so three things are different in kind:

1. **`dry_run=false` cannot arm G on its own.** `StrangleStrategy` requires a second key,
   `strategy.undefined_risk_live_ack`, set to an exact sentinel, and caps sizing at 1 contract **in
   code**. Flipping only `dry_run` leaves the unit raising `ConfigError` and crash-looping every 30s
   under `Restart=always` — i.e. it takes G off the air rather than live.
2. **G's halt criteria are its own document.** [`G_HALT_CRITERIA.md`](G_HALT_CRITERIA.md) GH1–GH11.
   **Do not use `LIVE_HALT_CRITERIA.md` for G** — three of its ten rows are wrong for a wingless
   structure and two (H3 ≥3 stops, H4 ≥4 consecutive stop-days) would halt G immediately, since G
   stops ≥3 sides on 20.5% of sessions and has run a **14-session** stop streak.
3. **Stopping the unit does not make G safe.** G's open positions are naked. "Let it expire" is a
   bounded choice for an IC and is not one here — **flatten explicitly** through the broker.

### Preconditions (`flip_g_live.sh` hard-gates on all eight, all failing closed)
1. **Broker session healthy now** — `curl -s http://127.0.0.1:8788/health` shows `"connected": true`.
2. **A fresh same-ET-day paper-smoke PASS** at `/opt/calypso/data/smoke/last_pass.txt`.
3. **The two-key arming gate is deployed** — `_assert_live_arming_allowed` present in
   `bots/hydra/strangle_strategy.py`. Without it the flip crash-loops the unit (see above).
4. **The G-3 halt criteria are ADOPTED** — an approval commit matching
   `approved: variant G halt criteria` exists in the repo. A draft is not a control.
5. **The first live session is neither an FOMC announcement day nor T+1** (blocker G-1). ⚠️ **The
   next announcement is 2026-12-09.** The guard aborts rather than guessing if it cannot evaluate.
6. **`strategy_taxonomy.py` already declares the new seat** (`g` → `live`, `bl` → `dry_run_shadow`).
   This is **code, not config**, so the script cannot do it — deploy it first. Safe to deploy early:
   `dry_run` wins in `live_seat_id()`, so the seat does not move until the config flip.
7. **The shared paper account is FLAT.** This is the one that matters most: G and `bl` picked the
   **same short strike on 42% of shared sessions** (both P 7175 on 2026-12-07), and IBKR merges at
   `(conid, side)` while `bl` reconciles on `(conid, quantity)`.
8. **Both restarted variants have SETTLED today** (added 2026-12-08). Guard 7 proves the account is
   **flat**, which on a 0DTE fleet is true from ~16:00 ET the moment positions expire. Settlement —
   which resolves expiries against the true settlement price and writes the day's books — runs
   **21:45–22:37 ET**. Restarting in that gap is the known stale-SPX bug that once booked a phantom
   **−$6,036.92**, and this script restarts **both** `bl` and G. So before Guard 8 a 16:30 run passed
   every check green and walked straight into it. The signal is the variant's own `daily_summaries`
   row for today ET — written at settlement, and written even on a zero-entry day, so "no row" means
   "not settled", never "quiet day". Pinned by
   `tests/test_flip_g_settlement_guard_2026_12_08.py`, which parses this script's own
   `systemctl restart hydra_variant_*` lines, so **adding a restart without extending `SETTLE_IDS`
   fails the suite.**

### Procedure

> 🔴 **ORDER MATTERS, and the obvious order does not work (corrected 2026-12-08).** This procedure
> used to read "0. After the close + settlement" and then run the smoke at step 1 — but
> `broker_paper_smoke.py --place` is **RTH-only**: outside regular hours it exits 75
> `SKIPPED: market closed` and **writes no PASS sentinel**, so Guard 2 then aborts the flip. The
> smoke must run **during RTH**, and the flip **after settlement on the same ET day**. The sentinel
> is ET-dated, so a 15:00 ET smoke satisfies a 22:45 ET flip.
>
> Timeline for a single flip day:
>
> | when (ET) | step |
> |---|---|
> | any time before | 0 — deploy the code (gate, halt criteria, taxonomy swap) |
> | **~15:00, market OPEN** | 1 — `broker-paper-smoke` (writes the dated PASS sentinel) |
> | ~16:00 | positions expire — account goes flat, but **not yet settled** |
> | **~22:45, after settlement** | 2 — `flip_g_live.sh` (Guard 8 enforces this) |
> | immediately after | 3 — refresh the tracked config samples (see below) |

```bash
# 0. ANY TIME BEFORE THE FLIP DAY (this is code, not config).
#    Deploy: the gate, G_HALT_CRITERIA.md, and the taxonomy status swap.
#
#    The taxonomy swap is a two-line edit in shared/strategy_taxonomy.py,
#    committed and pulled like any code change (Guard 6 verifies it):
#      - the StrategyMeta with id="g"  : status="dry_run_locked" -> status="live"
#      - the StrategyMeta with id="bl" : status="live" -> status="dry_run_shadow"
#    Safe to deploy BEFORE the flip: dry_run wins in live_seat_id(), so the seat
#    does not actually move until the config flip in step 2.
#    tests/test_flip_g_scripts_2026_12_07.py pins that at most ONE paper
#    strategy declares status="live", so a half-done swap fails the suite.
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot   --command="sudo -u calypso bash -c 'cd /opt/calypso && git pull && find bots shared -name __pycache__ -type d -exec rm -rf {} + 2>/dev/null; echo Cache cleared'"

# 0a. REHEARSE THE GUARDS (new 2026-12-08). Read-only: evaluates all eight
#     guards and returns BEFORE the first mutation, naming every blocker in one
#     pass rather than one per flip-night. Run it the DAY BEFORE and again right
#     before the real flip.
#       exit 0 = every guard clear   exit 1 = would abort (summary names which)
#     ⚠️ Guard 2 requires a paper-smoke PASS dated TODAY ET, so a rehearsal on
#     any day without one will correctly report Guard 2 as blocking. That is the
#     expected Thursday result, not a defect — read the OTHER seven.
sudo /opt/calypso/scripts/flip_g_live.sh --check

# 0b. DEPLOY THE FRONTEND. `git pull` does NOT update what the browser is
#     served — the dashboard UI is a BUILT artifact in
#     dashboard/frontend/dist/, and `flip_g_live.sh` STEP 4 restarts only the
#     BACKEND. Without this, G's own homepage still renders its naked shorts
#     as "7280/0" (a strike of zero) after the flip, because the fix is in JSX.
#     Zero risk, read-only, so do it BEFORE the flip rather than after.
#     ⚠️ Copy in FIRST, then prune — `cp -r` over dist/ only ADDS, which is how
#     a 1,054,800-byte orphan chunk from 2026-10-21 was still being served
#     (CLAUDE.md § front-end performance budget).
cd dashboard/frontend && npm run build && node scripts/check-bundle-budget.mjs
gcloud compute scp --recurse dist/ calypso-bot:/tmp/dash-dist --zone=us-east1-b --project=calypso-trading-bot
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot   --command="sudo cp -r /tmp/dash-dist/* /opt/calypso/dashboard/frontend/dist/ && sudo chown -R calypso:calypso /opt/calypso/dashboard/frontend/dist/ && rm -rf /tmp/dash-dist"

# 1. Fresh smoke TODAY (ET) — MUST be during RTH, or it writes no sentinel.
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot   --command="sudo systemctl start broker-paper-smoke"
#    Confirm the sentinel is TODAY's before going further:
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot   --command="cat /opt/calypso/data/smoke/last_pass.txt; TZ=America/New_York date +%F"

# 2. Run the swap — AFTER settlement (Guard 8 refuses before it).
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot   --command="sudo bash /opt/calypso/scripts/flip_g_live.sh"
```

### STEP 3 — refresh the tracked config samples (MANDATORY, straight after the flip)

🔴 **Skipping this leaves a loaded gun: a later `git pull` can resurrect `bl` as a SECOND live
seat.** `bots/hydra/config/config_variant_bl.json` is **tracked in git** and ships
`dry_run: false, alerts.enabled: true`. The flip script edits the **VM** copy, not the repo, and
`skip-worktree` does **not** stop a fast-forward pull from overwriting the file in place —
empirically verified, see CLAUDE.md § Config Files. Two live seats on the one paper account is
exactly the 42%-strike-collision failure this whole procedure is ordered to avoid.

**Why it cannot be done BEFORE the flip:** refreshing G's sample to `dry_run: false` + the ack would
arm G on disk at pull time, so any restart of `hydra_variant_g` (`Restart=always`) between the pull
and the flip would put naked shorts on the wire **while `bl` is still live**. The safe direction is
sample-disarmed before, sample-truthful after.

In the same commit, make these derive rather than re-hardcoding a new seat:
- `config_variant_g.json` → `dry_run: false`, `alerts.enabled: true`, the ack sentinel
- `config_variant_bl.json` → `dry_run: true`, `alerts.enabled: false`
- `tests/test_variant_bl_live_seat_2026_10_09.py::test_only_one_config_has_dry_run_false` — assert
  the one sample with `dry_run: false` **is the taxonomy's declared seat**, not a literal. That
  assertion is the control that catches this step being FORGOTTEN; without it, nothing fails.
- CLAUDE.md — the live-seat references throughout (it was left truthful until the flip on purpose).

The script then: demotes `bl` (dry_run true, alerts off) **and restarts it first**; writes G's ack and
`fomc_announcement_skip:true` **before** `dry_run:false`; restarts G and **auto-rolls-back if the unit
does not come up**; repoints `agents_config.json` `read_db` → `data/variant_g/backtesting.db` (the one
manual step every seat swap has needed — the agents do **not** follow `live_seat_id()`); restarts the
dashboard; verifies and sends a CRITICAL Telegram.

### Expected UI behaviour after the flip (not defects)

- **No "Compare" tab contains the live seat.** G's group `undefined_risk_0dte` is
  `comparable=False`, so the nav shows only `0DTE Iron Condor` (A/B/C/F) and
  `Multi-day Calendar` (D/E) — neither holds G. That is correct and deliberate: nothing in
  the fleet shares G's P&L shape, and `gf` is G's own code with one flag flipped, so a
  G-vs-`gf` head-to-head would be comparing a strategy with itself. Same reasoning as
  `/longstrangle` for H. The Header suppresses the strategy label on group tabs, so no page
  claims G's identity over a cohort it is not in.
- **Strikes render as `7280 (naked)`, not `7280/7285`.** G has no long wing —
  `long_*_strike` is permanently 0. Four renderers share that wording (EntryCard, the
  dashboard side-line, the History drill-down, the legacy comparison page), coupled by
  `src/__tests__/nakedStrikeRendering.test.tsx`.
- **Telegram now says `Strangle (0DTE Naked)`**, not `HYDRA_BL`. `display_name` is the live
  seat's alert identity; it is pinned per seat in `_ALERT_IDENTITY`.
- **Header badge reads `Strangle (0DTE Naked) · LIVE · 1 contract`** in the live (green)
  colour rather than the dry-run amber.

### Verify
```bash
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot   --command="sudo systemctl is-active hydra_variant_g hydra_variant_bl && sudo journalctl -u hydra_variant_g -n 30 --no-pager | grep -i 'ARMED LIVE\|ACCOUNT-ASSERT\|STRANGLE stops'"
```
Expect `STRANGLE ARMED LIVE — undefined risk, no protective wings … contracts_per_entry=1`.

### Week 1
**1 contract every day, no intra-week scaling** (`G_HALT_CRITERIA.md` §4 scaling rule). Watch GH1
(a stop filling at >2× its trigger) and GH3 (an open side past −$1,000 → flatten, do not wait for the
stop). Those two are the naked-specific ones with no B analogue.

### Rollback
```bash
# Flatten FIRST if G holds anything — the script hard-aborts unless the book is empty.
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot   --command="sudo systemctl stop hydra_variant_g"
gcloud compute ssh calypso-bot --zone=us-east1-b --project=calypso-trading-bot   --command="sudo bash /opt/calypso/scripts/flip_g_rollback.sh"
```
The rollback **removes** the acknowledgement, restoring the two-key property — a stale ack would mean a
later `dry_run=false` arms naked shorts with only one key.


## Appendix — Alert → Runbook map

Use this table when a Telegram alert arrives and you need the matching runbook.

| Alert text contains | AlertType | Priority | Runbook |
|---|---|---|---|
| "IBKR session lost" | API_ERROR | HIGH | RB-1 |
| "competing session" | API_ERROR | HIGH | RB-4 |
| "Cannot place orders — orders breaker tripped" | CIRCUIT_BREAKER | CRITICAL | RB-2 |
| "Broker degraded — {family} breaker OPEN" | API_ERROR | HIGH | RB-2 |
| "{family} breaker recovered" | CONNECTION_RESTORED | LOW | RB-2 follow-up only |
| "still OPEN after N minutes" | API_ERROR | HIGH | RB-2 (escalate) |
| "First snapshot warmup exhaustion of the day" | DATA_QUALITY | MEDIUM | RB-3 |
| "25+ snapshot exhaustions today" | DATA_QUALITY | HIGH | RB-3 (escalate) |
| "NAKED SHORT" | NAKED_POSITION | CRITICAL | RB-6 |
| "Position Mismatch Detected" | CRITICAL_INTERVENTION | CRITICAL | RB-5 (state-file path) |
| "ARGUS Health Check FAILED" | (ARGUS direct) | (varies) | check `failures` JSON for the specific check, map to RB-1/3/5 |

Generic ops (not in this file but in `IBKR_CREDENTIALS_SETUP.md`):
- Credentials-encrypt failed → `IBKR_CREDENTIALS_SETUP.md` "Pre-start verification" section
- Credential rotation → same file, "Rotation" section
