#!/usr/bin/env python3
"""
main.py - HYDRA 0DTE Trading Bot Entry Point

HYDRA: Multi-entry iron condor bot with credit gates, progressive OTM tightening,
VIX regime adaptation, and buffer decay stops. Based on Tammy Chambless's MEIC
strategy with EMA-based trend detection (informational) and advanced risk controls.

Strategy Summary:
-----------------
1. 2 effective base entries at 10:45, 11:15 ET (E#1 at 10:15 dropped at ALL VIX levels
   via regime max_entries [2,2,2,1]) + conditional E6 at 14:00 firing as put-only on
   up days (Upday-035, +0.25%) or call-only on down days (Downday-035, −0.25%).
   FOMC T+1 days skipped entirely (fomc_t1_skip_enabled).
2. EMA 20/40 trend signal logged per entry (informational only)
3. Credit gate validates minimum credit before each entry (VIX-regime-dependent;
   base fallback $2.00 call / $2.75 put is effectively dead — regime floors apply)
4. Progressive OTM tightening finds optimal strikes (MKT-020/MKT-022)
5. Hold-to-expiry (MKT-018 early close intentionally disabled)
6. Stop loss closes both legs (total_credit + asymmetric buffer: call $0.75, put $1.75,
   with MKT-042 buffer decay 2.50× → 1× over 4h and MKT-046 10-second anti-spike filter)

Usage:
------
    python -m bots.hydra.main              # Connect to IBKR paper, place real paper orders
    python -m bots.hydra.main --dry-run    # Connect to IBKR paper, simulate orders only
    python -m bots.hydra.main --status     # Show current status and exit

This branch is IBKR-paper only. The legacy `--live` flag is a no-op
(retained for CLI back-compat).

See docs/HYDRA_STRATEGY_SPECIFICATION.md for full HYDRA details.
See docs/migration/HYDRA_STANDALONE_REWRITE_PLAN.md for the Saxo→IBKR
migration history.
"""

import os
import sys
import time
import math
import signal
import argparse
import logging
import subprocess
import threading
from datetime import datetime

# MONITOR-STARVED: how long one run_strategy_check() may block before the loop
# says so. Entries and stop monitoring share this thread, so a long call is a
# blind spell for every stop check. Set between the two measured modes rather
# than guessed: healthy entry attempts are p90 66s (bl, since 2026-09-01) while
# the broker-degraded tail is 550-730s. 120s is ~2x p90, so a normal day is
# silent and only genuine starvation is reported.
MONITOR_STARVED_WARN_S = 120.0


def monitor_starved_report(
    elapsed_s: float,
    open_before: int,
    open_after: int,
    checkpoints_ran: int,
) -> tuple[str, str]:
    """Build the MONITOR-STARVED line and the level it deserves.

    Returns ``(level, message)`` where level is ``"warning"`` or ``"info"``.

    Extracted 2026-11-23 so the derivation is testable. It lived inline in the
    monitoring loop, where the only way to assert it was to grep the source —
    and a source scan cannot tell whether the right VARIABLE reaches the right
    SLOT, which is precisely the bug that prompted this.

    ``open_before`` is the exposure. The caller must sample it BEFORE the
    blocking call: read afterwards, an entry the block ITSELF created counts as
    though it had been at risk throughout, which both overstates the risk and
    escalates a flat-book block to a WARNING plus a MONITOR_STARVED safety
    event. Live seat 2026-11-23: a 246s block ran 13:44:58->13:49:04 while e#1
    filled at 13:49:02, so the position existed for 2 of 246 seconds.

    An entry born mid-block is reported, not ignored — the ENTRY-CHECKPOINT
    cannot protect a position that does not exist yet, so counting it as exposed
    is wrong, but hiding it would understate what the block did.
    """
    cover = (
        f"{checkpoints_ran} stop check(s) ran inside it (ENTRY-CHECKPOINT)"
        if checkpoints_ran else
        "no stop check, MKT-046 confirmation or cushion read ran in that window"
    )
    born = (open_after - open_before
            if open_before >= 0 and open_after >= 0 else 0)
    msg = (
        f"MONITOR-STARVED: the trading loop blocked for {elapsed_s:.0f}s with "
        f"{open_before} open entr{'y' if open_before == 1 else 'ies'} AT RISK"
        + (f" (+{born} opened during it, not exposed for most of the window)"
           if born > 0 else "")
        + f" — {cover}"
    )
    # Flat for the window => no stop risk, even if it ENDED by opening a
    # position. Still recorded (it delays entries), but not a warning and not a
    # safety event.
    return ("warning" if open_before > 0 else "info"), msg


# Ensure project root is in path for imports when running as script
_project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

# Import shared modules
from shared.ib_client import (
    IBClient, IBConfig, IBClientError, IBAuthError, IBConnectionError,
)
from shared.ib_oauth import load_credentials, resolve_environment
from shared.broker_client import BrokerClient, BrokerError
from shared.logger_service import setup_logging
from shared.market_hours import (
    is_market_open, get_market_status_message, calculate_sleep_duration,
    get_holiday_name, get_us_market_time, is_weekend
)
from shared.config_loader import ConfigLoader
from shared.secret_manager import is_running_on_gcp
from shared.alert_service import AlertType, AlertPriority
# Polish Item 1: Telegram alert hooks for IBKR-specific failure modes.
from bots.hydra.alert_hooks import IBKRAlertHooks

# Import bot-specific strategy
from bots.hydra.strategy import HydraStrategy, OVERNIGHT_CHECK_WINDOW_END_ET

# Configure main logger
logger = logging.getLogger(__name__)

# REST-only mode for reliability (same as MEIC)
USE_WEBSOCKET_STREAMING = False

# Global flag for graceful shutdown
shutdown_requested = False

# 2026-08-03: a reference to the running strategy instance, set once
# build_strategy() succeeds (see run_bot()) — purely so signal_handler can log
# a "what were you doing" snapshot on SIGTERM. Found in the full-day audit:
# hydra/hydra_variant_{b,d,e} needed a forced SIGKILL during a same-day
# restart and the exact reason was NOT fully root-caused (unlike
# calypso-broker's confirmed ensure_connected-retry hang, fixed separately in
# shared/ib_retry.py) — this diagnostic exists so, IF it recurs, the next
# incident's logs pinpoint exactly what the process was doing instead of
# requiring another round of journalctl archaeology. Read-only / best-effort;
# never used to alter shutdown behavior.
_active_strategy = None


def signal_handler(signum, frame):
    """Handle shutdown signals (CTRL+C, SIGTERM)."""
    global shutdown_requested
    logger.info(f"\nShutdown signal received ({signum}). Initiating graceful shutdown...")
    try:
        strat = _active_strategy
        if strat is not None:
            state = getattr(strat, "state", None)
            current_entry = getattr(strat, "_current_entry", None)
            entry_num = getattr(current_entry, "entry_number", None) if current_entry else None
            logger.info(
                "SIGTERM-DIAG: strategy state=%s entry_in_progress=%s current_entry=%s",
                state, getattr(strat, "_entry_in_progress", None), entry_num,
            )
    except Exception as diag_exc:  # noqa: BLE001 — diagnostics must never block shutdown
        logger.warning("SIGTERM-DIAG: snapshot failed (non-fatal): %s", diag_exc)
    shutdown_requested = True


def close_alert_service_safely(strategy, trade_logger) -> None:
    """Best-effort AlertService.close() call from the shutdown sequence.

    Part of the 2026-08-18 shutdown-hang investigation (see
    AlertService.close()'s own docstring for the full writeup) — releases
    the Pub/Sub publisher's gRPC channel promptly instead of leaving it to
    GC. Never raises: a failure here must not prevent the rest of shutdown
    (in particular the "Shutdown complete" log line main.py's own
    idempotency/restart handling depends on) from completing."""
    if strategy is None:
        return
    try:
        strategy.alert_service.close()
    except Exception as e:  # noqa: BLE001 — must never block shutdown
        trade_logger.log_event(f"alert_service.close() failed (non-fatal): {e}")


def log_shutdown_diagnostics(trade_logger) -> None:
    """SHUTDOWN-DIAG: log what's still alive right before the final
    "Shutdown complete" line.

    The original SIGTERM-DIAG (signal_handler, above) captures a snapshot
    at signal-RECEIPT time — nothing about live threads. That gap is what
    made the 2026-08-18 shutdown-hang investigation (strategy processes
    occasionally taking 44-82+ seconds, sometimes past the 100s systemd
    TimeoutStopSec, to actually exit after this point) require a full
    forensic pass instead of reading a log line. threading.enumerate()
    cannot see grpc-core's native C threads (confirmed during that
    investigation — they're spawned via grpc_core::Thread/pthread_create,
    entirely outside Python's thread registry), so this also reads
    /proc/self/status's native thread count on Linux as a coarse
    cross-check. Best-effort only; never raises."""
    try:
        py_threads = [t.name for t in threading.enumerate()]
        native_thread_count = None
        try:
            with open("/proc/self/status") as f:
                for line in f:
                    if line.startswith("Threads:"):
                        native_thread_count = line.split()[1]
                        break
        except OSError:
            pass  # non-Linux or /proc unavailable — best-effort only
        trade_logger.log_event(
            f"SHUTDOWN-DIAG: {len(py_threads)} Python thread(s) alive {py_threads}; "
            f"native OS threads (includes non-Python, e.g. grpc-core): "
            f"{native_thread_count or 'unknown'}"
        )
    except Exception as e:  # noqa: BLE001 — diagnostics must never block shutdown
        trade_logger.log_event(f"SHUTDOWN-DIAG logging failed (non-fatal): {e}")


def interruptible_sleep(seconds: int, check_interval: int = 1) -> bool:
    """Sleep for the specified duration, but check for shutdown signal periodically."""
    remaining = seconds
    while remaining > 0 and not shutdown_requested:
        time.sleep(min(check_interval, remaining))
        remaining -= check_interval
    return not shutdown_requested


def _read_proc_variant_id(pid: int):
    """
    Read another HYDRA process's HYDRA_VARIANT_ID from /proc/<pid>/environ.

    Returns the variant ID (lowercased, stripped, or None for variant A).
    Returns the sentinel "?" if we can't determine the variant — caller
    should treat that as "don't kill" to be safe (skip rather than risk
    cross-variant termination).
    """
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            env_bytes = f.read()
    except (FileNotFoundError, PermissionError, OSError):
        return "?"

    for kv in env_bytes.split(b"\0"):
        if kv.startswith(b"HYDRA_VARIANT_ID="):
            value = kv[len(b"HYDRA_VARIANT_ID="):].decode(errors="replace").strip().lower()
            return value or None
    return None  # env var not set → variant A


def kill_existing_instances() -> int:
    """
    DUPLICATE-001: Find and kill any existing HYDRA bot instance with the SAME
    variant ID as this process. Skips other variants so A and B can coexist.
    """
    current_pid = os.getpid()
    my_variant = (os.environ.get("HYDRA_VARIANT_ID", "") or "").strip().lower() or None
    killed_count = 0

    try:
        result = subprocess.run(
            ["pgrep", "-f", "hydra[./]main\\.py"],
            capture_output=True,
            text=True
        )

        if result.returncode == 0 and result.stdout.strip():
            pids = result.stdout.strip().split('\n')

            for pid_str in pids:
                try:
                    pid = int(pid_str.strip())
                    if pid == current_pid:
                        continue

                    other_variant = _read_proc_variant_id(pid)
                    if other_variant == "?":
                        logger.info(
                            f"DUPLICATE-001: Cannot determine variant of PID {pid} — skipping (safe default)"
                        )
                        continue

                    if other_variant != my_variant:
                        logger.info(
                            f"DUPLICATE-001: PID {pid} is variant '{other_variant or 'A'}', "
                            f"we are '{my_variant or 'A'}' — leaving it alone"
                        )
                        continue

                    logger.info(
                        f"DUPLICATE-001: Found same-variant HYDRA (PID: {pid}, variant={my_variant or 'A'}), terminating..."
                    )
                    os.kill(pid, signal.SIGTERM)
                    killed_count += 1
                    time.sleep(1)
                except (ValueError, ProcessLookupError):
                    pass

        if killed_count > 0:
            logger.info(f"DUPLICATE-001: Terminated {killed_count} existing HYDRA instance(s)")
            time.sleep(2)

    except FileNotFoundError:
        logger.warning("DUPLICATE-001: pgrep not available - cannot check for existing instances")
    except Exception as e:
        logger.warning(f"DUPLICATE-001: Error checking for existing instances: {e}")

    return killed_count


def load_config(config_path: str = "bots/hydra/config/config.json") -> dict:
    """Load configuration from appropriate source (cloud or local)."""
    loader = ConfigLoader(config_path)
    config = loader.load_config()
    return config


def _variant_bot_name() -> str:
    """Derive the monitor-log bot_name from HYDRA_VARIANT_ID so the shared
    logs/monitor.log can attribute each line to the variant that emitted it.

    All three variants (A/B/C) append to the SAME logs/monitor.log, where each
    line is tagged with the bot_name column. Variant A leaves HYDRA_VARIANT_ID
    unset (-> "HYDRA"); B/C set it (hydra_variant_b/c.service) -> "HYDRA_B" /
    "HYDRA_C". Mirrors the variant read at kill_existing_instances():125.
    """
    variant = (os.environ.get("HYDRA_VARIANT_ID", "") or "").strip().lower()
    return f"HYDRA_{variant.upper()}" if variant else "HYDRA"


def print_banner():
    """Print the application banner, driven by the strategy taxonomy.

    The banner is built from shared.strategy_taxonomy (display name + comparability
    group + structure/pnl-shape/cadence/status) keyed on HYDRA_VARIANT_ID, so every
    variant — including future ones — gets a correct, non-misleading startup banner
    without a hardcoded ``if variant == "d"`` special-case.
    """
    from shared import strategy_taxonomy as tax

    m = tax.meta()
    g = tax.group()
    banner = f"""
    ╔═══════════════════════════════════════════════════════════════╗
    ║  CALYPSO · HYDRA on Interactive Brokers (paper)
    ║  ─────────────────────────────────────────────
    ║  Strategy : {m.display_name}  [{m.id.upper()}]
    ║  Group    : {g.label}  ({m.structure_family} · {m.pnl_shape})
    ║  Cadence  : {m.dte_class}   Status: {m.status}
    ║  Version  : 2.0.0-rc.1 (IBKR-standalone)
    ╚═══════════════════════════════════════════════════════════════╝
    """
    print(banner)


def _build_broker():
    """Construct the broker the strategy talks to.

    If CALYPSO_BROKER_URL is set, return a BrokerClient that proxies to the
    shared calypso-broker service (which owns the ONE IBKR session — see
    docs/migration/BROKER_SESSION_SERVICE_DESIGN.md), so this process opens NO
    IBKR session of its own. This is how A/B/C run concurrently without the
    one-session-per-username eviction war. Otherwise (unset), return a direct
    IBClient that owns its own session (legacy / single-bot mode). Either object
    is a drop-in: it answers connect()/ensure_connected() + the 16 data methods.
    """
    broker_url = os.environ.get("CALYPSO_BROKER_URL")
    if broker_url:
        return BrokerClient(broker_url)
    return IBClient(IBConfig(credentials=load_credentials(resolve_environment())))


def _broker_account_kind(broker):
    """Which account kind the broker we ACTUALLY reached is holding, or None.

    Added 2026-09-18 (docs/migration/LIVE_MONEY_ARCHITECTURE.md §3.1). Feeds
    ``strategy_taxonomy.assert_account_matches``, which fail-stops this process when the
    answer disagrees with what this variant declares. Before that pair existed, a
    strategy was bound to an account by exactly one line — ``CALYPSO_BROKER_URL`` — that
    nothing verified, so once a paper broker and a real-money broker both run, a typo
    would silently place REAL orders from a paper-intended variant.

    Returns ``None`` for "cannot say" rather than guessing, on every failure path. That
    is not a cop-out: ``assert_account_matches`` treats unknown asymmetrically — fatal
    for a real-money variant, tolerated for a paper one — so the safe-but-vague answer
    is handled correctly at exactly one place instead of being second-guessed here.
    """
    from shared import strategy_taxonomy as _tax

    if isinstance(broker, BrokerClient):
        # Broker mode: only the broker knows, and it says so in /health. One extra
        # loopback GET at startup; the broker caches health for HEALTH_CACHE_S anyway.
        try:
            health = broker.health()
        except Exception:  # noqa: BLE001 — unverifiable is a valid answer here
            return None
        if not isinstance(health, dict):
            return None
        return _tax.account_kind_for_environment(health.get("environment"))

    # Legacy direct-IBClient path. The credential environment is the declaration, and
    # IBClient._assert_account_matches_env has ALREADY refused the session if the
    # account code IBKR returned disagreed with it in the money-losing direction — so by
    # the time we are here it is a verified fact, not a claim.
    #
    # Read `environment` rather than the `is_paper` bool on purpose: is_paper is
    # `environment == "paper"`, so False conflates "live" with "some value we do not
    # recognise". Mapping the raw string keeps an unrecognised value as None.
    try:
        creds = getattr(getattr(broker, "cfg", None), "credentials", None)
        return _tax.account_kind_for_environment(getattr(creds, "environment", None))
    except Exception:  # noqa: BLE001
        return None


def run_bot(config: dict, dry_run: bool = False, check_interval: int = 1, config_path: str = "bots/hydra/config/config.json"):
    """Run the main trading bot loop."""
    global shutdown_requested

    # Initialize logging service. bot_name is variant-derived so the shared
    # monitor.log can attribute each line to A/B/C (was hardcoded "HYDRA").
    trade_logger = setup_logging(config, bot_name=_variant_bot_name())
    trade_logger.log_event("=" * 60)
    trade_logger.log_event("HYDRA BOT STARTING")
    trade_logger.log_event(f"Mode: {'DRY RUN (Simulation)' if dry_run else 'LIVE TRADING'}")
    trade_logger.log_event(f"Check Interval: {check_interval} seconds")
    trade_logger.log_event("=" * 60)

    # Initialize the IBKR broker client (paper account — never live).
    # P7-audit H4: IBClient.connect() returns True or RAISES — it never
    # returns False — so a bare `if not broker.connect()` is dead code.
    # Catch the real exception, shut the logger down cleanly, exit.
    trade_logger.log_event("Connecting to Interactive Brokers (paper)...")
    try:
        broker = _build_broker()
    except Exception as e:
        trade_logger.log_error(f"Failed to build broker client: {e}")
        # 2026-08-18 shutdown-hang investigation, round-1 review: this early
        # exit bypasses run_bot()'s main finally: block entirely, so without
        # this call any AlertService/Secret-Manager grpc state from code run
        # before this point would get zero cleanup or diagnostics. No
        # `strategy` exists yet at this point in the function — pass None
        # explicitly (close_alert_service_safely no-ops on it).
        close_alert_service_safely(None, trade_logger)
        log_shutdown_diagnostics(trade_logger)
        trade_logger.shutdown()
        return

    # 2026-06-03 incident fix: in BROKER mode the bot WAITS for the shared
    # calypso-broker instead of crashing. The broker self-heals in its own
    # maintenance loop after an IBKR session-bridge blip; restarting THIS bot
    # can't fix a broker-side fault and just crash-loops into systemd's
    # StartLimit (which took all bots down today). A BrokerError at startup
    # means the broker isn't holding a session yet — wait + retry rather than
    # exit. LEGACY direct-IBClient mode keeps fail-fast (its connect failure is
    # a genuine auth problem and a fresh-connect restart re-auths).
    _is_broker_mode = isinstance(broker, BrokerClient)
    _connect_attempts = 0
    _CONNECT_MAX_ATTEMPTS = 48  # ~12 min at 15s, then give up (systemd backstop)
    while True:
        try:
            broker.connect()
            break
        except BrokerError as e:
            if not _is_broker_mode or _connect_attempts >= _CONNECT_MAX_ATTEMPTS:
                trade_logger.log_error(f"Failed to connect to IBKR broker: {e}")
                # See the matching comment at the broker-build except above.
                close_alert_service_safely(None, trade_logger)
                log_shutdown_diagnostics(trade_logger)
                trade_logger.shutdown()
                return
            _connect_attempts += 1
            trade_logger.log_event(
                f"calypso-broker not holding a session yet ({e}) — waiting 15s "
                f"+ retrying (attempt {_connect_attempts}/{_CONNECT_MAX_ATTEMPTS}); not exiting."
            )
            if not interruptible_sleep(15):
                close_alert_service_safely(None, trade_logger)
                log_shutdown_diagnostics(trade_logger)
                trade_logger.shutdown()
                return
        except (IBAuthError, IBConnectionError, IBClientError) as e:
            trade_logger.log_error(f"Failed to connect to IBKR: {e}")
            close_alert_service_safely(None, trade_logger)
            log_shutdown_diagnostics(trade_logger)
            trade_logger.shutdown()
            return

    trade_logger.log_event("IBKR connection successful!")

    strategy = None
    try:
        # Item 4a: strategy selected by name via the registry (was a hardcoded
        # if brandon.enabled / else). resolve_strategy_name preserves the legacy
        # precedence (brandon.enabled wins, else strategy.name, else "hydra"), so
        # this is behavior-identical for the current config.
        from bots.hydra.registry import build_strategy, resolve_strategy_name
        from shared import strategy_taxonomy as _tax

        # Guardrail (LIVE_MONEY_ARCHITECTURE.md §3.1): does the broker we reached hold
        # the account this variant is supposed to trade? Sibling of the class guard
        # below and the same root cause — a mis-pointed systemd unit — but this one has
        # real money on the other side of it, so it runs FIRST.
        #
        # Deliberately here and NOT inside the connect() retry loop above: that loop
        # treats BrokerError as transient and waits 15s x 48 before giving up, which is
        # right for "the broker has not got a session yet" and wrong for an account
        # mismatch. A mismatch is permanent — retrying it for twelve minutes would just
        # bury the reason. Fail-stop immediately instead.
        _actual_account = _broker_account_kind(broker)
        _declared_account = _tax.meta(_tax.variant_id()).account_kind
        if _actual_account is None and _declared_account == _tax.PAPER:
            trade_logger.log_event(
                f"ACCOUNT-ASSERT: broker did not report its identity — proceeding "
                f"unverified because variant {_tax.variant_id().upper()} declares "
                f"account_kind={_declared_account!r} (paper cannot lose real money). "
                f"Upgrade calypso-broker to restore verification."
            )
        _tax.assert_account_matches(_tax.variant_id(), _actual_account)
        trade_logger.log_event(
            f"ACCOUNT-ASSERT OK: variant {_tax.variant_id().upper()} declares "
            f"{_declared_account!r}; broker reports {_actual_account!r}"
        )

        selected = resolve_strategy_name(config)
        # Guardrail (audit AUD-4-F1): the variant->class binding is config-driven
        # (which --config the unit passes) and enforced nowhere, so a mis-pointed
        # unit could silently run the wrong strategy under a letter and mis-render
        # it across every surface. Fail-stop if the runtime-resolved class disagrees
        # with the taxonomy's expectation for this variant.
        _tax.assert_class_matches(_tax.variant_id(), selected)
        trade_logger.log_event(
            f"Loading strategy: {selected} "
            f"({_tax.display_name()} [{_tax.variant_id().upper()}] · {_tax.group().label})"
        )
        strategy = build_strategy(config, broker, trade_logger, dry_run=dry_run)
        global _active_strategy
        _active_strategy = strategy
    except Exception as e:
        trade_logger.log_error(f"Failed to initialize strategy: {e}")
        logger.exception("Strategy initialization failed")
        # strategy is still None here (build_strategy's assignment never
        # completed) — passed anyway for clarity; the real value of this
        # call on THIS path is log_shutdown_diagnostics, since a raise deep
        # inside build_strategy's __init__ (e.g. AlertService's
        # PublisherClient construction succeeding, then a later __init__
        # line raising) can leave grpc-core threads alive with no reference
        # anywhere to close — see the 2026-08-18 shutdown-hang investigation.
        close_alert_service_safely(strategy, trade_logger)
        log_shutdown_diagnostics(trade_logger)
        trade_logger.shutdown()
        return

    # Log dashboard metrics on startup
    try:
        trade_logger.log_event("Logging dashboard metrics on startup...")
        strategy.update_market_data()
        strategy.log_account_summary()
        # Startup/intraday snapshot → default period "Intraday" (Sheets-throttled).
        # The settlement caller passes period="End of Day" (throttle-exempt); see
        # the after-hours settlement block below.
        strategy.log_performance_metrics()
        strategy.log_position_snapshot()

        status = strategy.get_status_summary()
        trade_logger.log_bot_activity(
            level="INFO",
            component="Main",
            message=f"Bot started - State: {status['state']}, Entries today: {status['entries_completed']}",
            spy_price=status['underlying_price'],
            vix=status['vix'],
            flush=True
        )

        # AUD5: only claim "logged to Google Sheets" when Sheets is actually
        # enabled (dry-run shadows have it off — the write is a no-op).
        if trade_logger.google_logger.enabled:
            trade_logger.log_event("Dashboard metrics logged to Google Sheets")
        else:
            trade_logger.log_event("Dashboard metrics updated (Sheets disabled — local/DB only)")
    except Exception as e:
        trade_logger.log_error(f"Failed to log startup dashboard metrics: {e}")

    # L-M10: post-connect instrument resolvability probe. _assert_instrument_
    # parameterized only checks truthiness; a stale-but-non-empty symbol (e.g. a
    # leftover Saxo ticker like "US500.I") passes it and then silently fails at
    # IBKR resolution — the bot then runs BLIND and skips every trade. If the
    # underlying price is still 0/None after the startup market-data fetch
    # DURING market hours, treat it as an unresolvable-instrument signal: alert
    # CRITICAL and refuse to enter the trading loop (loud startup failure beats a
    # silent runtime blind-spot). Outside market hours a 0 is normal → warn only.
    try:
        from shared.market_hours import is_market_open as _mkt_open
        _px = getattr(strategy, "current_price", 0) or 0
        _sym = getattr(strategy, "underlying_symbol", "?")
        _exch = getattr(strategy, "exchange", "?")
        if _px <= 0:
            if _mkt_open():
                msg = (
                    f"Underlying {_sym} returned NO price at startup during market "
                    f"hours — the symbol may be stale/unresolvable at the broker "
                    f"(exchange={_exch}). Refusing to trade blind."
                )
                logger.critical(f"L-M10: {msg}")
                try:
                    strategy.alert_service.send_alert(
                        alert_type=AlertType.DATA_QUALITY,
                        title="HYDRA refusing to start — underlying unresolvable",
                        message=msg,
                        priority=AlertPriority.CRITICAL,
                    )
                except Exception:
                    pass
                # strategy is fully constructed and live here (its
                # alert_service was just used above) — this early exit
                # bypasses run_bot()'s main finally: block, so without this
                # call its Pub/Sub channel would get zero cleanup.
                close_alert_service_safely(strategy, trade_logger)
                log_shutdown_diagnostics(trade_logger)
                trade_logger.shutdown()
                return
            else:
                logger.warning(
                    f"L-M10: underlying {_sym} has no price at startup (market "
                    f"closed — normal); will re-verify once the session opens."
                )
        else:
            logger.info(f"L-M10: instrument probe OK — {_sym} priced at {_px:.2f}")
    except Exception as _probe_exc:
        logger.warning(f"L-M10 instrument probe skipped (non-fatal): {_probe_exc}")

    # Send BOT_STARTED alert. The contracts= kwarg auto-prefixes title with
    # [{N}c] when > 1, so the manual prefix used in Phase 1 T-3 is removed —
    # single source of truth at the service layer (avoids double-prefixing).
    try:
        mode = "DRY-RUN" if dry_run else "LIVE"
        status = strategy.get_status_summary()
        contracts = getattr(strategy, 'contracts_per_entry', 1)
        scale_note = (
            f" \u26a0\ufe0f  all P&L/credit/stop figures are scaled \u00d7{contracts}"
            if contracts > 1 else ""
        )
        strategy.alert_service.send_alert(
            alert_type=AlertType.BOT_STARTED,
            title=f"Bot Started ({mode})",
            message=(
                f"HYDRA started in {mode} mode.\n"
                f"Contracts/entry: {contracts}{scale_note}\n"
                f"State: {status.get('state', 'Unknown')}, "
                f"Entries today: {status.get('entries_completed', 0)}"
            ),
            priority=AlertPriority.LOW,
            contracts=contracts,
        )
    except Exception as e:
        trade_logger.log_error(f"Failed to send BOT_STARTED alert: {e}")

    # Initialize the Telegram command handler (16 commands incl. /compare).
    # POLLER OWNERSHIP (2026-06-14): Telegram getUpdates allows only ONE consumer
    # per bot token — if every variant polled, the long-poll offset race would
    # route a /status (etc.) to a RANDOM variant. So ONLY variant A
    # (HYDRA_VARIANT_ID unset) owns the poller; B/C/D do NOT start their own.
    # A's /compare aggregates the other variants from their state files. This
    # also fixes a latent LIVE bug: previously every variant started its own
    # poller, so B/C already raced A on the shared token.
    from bots.hydra.telegram_commands import TelegramCommandHandler
    _tg_variant = (os.environ.get("HYDRA_VARIANT_ID", "") or "").strip().lower() or None
    telegram_cmd_handler = TelegramCommandHandler()
    if _tg_variant is not None:
        trade_logger.log_event(
            f"Telegram command poller NOT started for variant {_tg_variant.upper()} "
            f"— only variant A owns the shared bot-token getUpdates poller."
        )
    else:
        try:
            telegram_cmd_handler.start(
                snapshot_callback=strategy.build_telegram_snapshot,
                lastday_callback=strategy.build_telegram_lastday,
                account_callback=strategy.build_telegram_account,
                status_callback=strategy.build_telegram_status,
                hermes_callback=strategy.build_telegram_hermes,
                apollo_callback=strategy.build_telegram_apollo,
                clio_callback=strategy.build_telegram_clio,
                week_callback=strategy.build_telegram_week,
                entry_callback=strategy.build_telegram_entry,
                stops_callback=strategy.build_telegram_stops,
                config_callback=strategy.build_telegram_config,
                compare_callback=strategy.build_telegram_compare,
                calendars_callback=getattr(strategy, "build_telegram_calendars", None),
                long_strangle_callback=getattr(strategy, "build_telegram_longstrangle", None),
                config_path=config_path,
                active_positions_callback=lambda: len(strategy.daily_state.active_entries),
            )
        except Exception as e:
            trade_logger.log_error(f"Failed to start Telegram command handler: {e}")

    # REST-only mode
    trade_logger.log_event("REST-only mode: WebSocket streaming disabled")
    trade_logger.log_event("All price fetching will use REST API directly")

    # Main trading loop
    trade_logger.log_event("Entering main trading loop...")
    trade_logger.log_event("Press Ctrl+C to stop the bot gracefully")
    trade_logger.log_event("-" * 60)

    last_status_time = datetime.now()
    # Heartbeat cadence — drives spread_snapshots, account summary, state file
    # write, and cushion bar updates. Variants pace this looser via
    # api_pacing_multiplier (variant A = 1.0 → 10s; B at 2.0 → 20s; C at 2.0 → 20s).
    # Account summary calls the IBKR balance endpoint every cycle so this is
    # one of the API-load levers when running 3+ variants.
    pacing = float(getattr(strategy, "api_pacing_multiplier", 1.0) or 1.0)
    status_interval = max(10, int(round(10 * pacing)))
    last_bot_log_time = datetime.now()
    bot_log_interval = 3600
    last_snapshot_time = None  # Telegram snapshot — starts after first entry
    snapshot_interval = 1800   # 30 minutes
    last_day = get_us_market_time().date()
    consecutive_errors = 0
    daily_summary_sent_date = None
    last_session_check_date = None  # P7: once-per-day IBKR re-auth gate
    last_intraday_session_check = datetime.min  # P7-audit H6: periodic re-check
    INTRADAY_SESSION_CHECK_INTERVAL_S = 15 * 60  # 15 min
    # 2026-06-03: in broker mode, ride out a transiently-down broker (it
    # self-heals) by pausing trading + re-checking, instead of exiting into a
    # StartLimit crash-loop. Track the outage so we alert/log ONCE per blip.
    broker_outage_active = False
    BROKER_OUTAGE_RECHECK_S = 20  # re-check cadence while waiting for the broker

    # ALERT ONLY ONCE THE OUTAGE PERSISTS (2026-12-05). The latch above fires
    # the paired LOW alert on the FIRST failed probe, and the morning re-auth
    # gate fails its first probe nearly every day: the brokerage session does
    # not survive IBKR's ~01:00 ET reset, so the 09:30 probe catches
    # calypso-broker mid-recovery and clears on the next re-check.
    #
    # Measured on the live seat over 19 occurrences (2026-10-12 .. 2026-12-04):
    # EIGHTEEN lasted 20-46 SECONDS -- one re-check -- and the nineteenth,
    # 2026-11-13, lasted 09:30:18 -> 11:16:20 (6,362s). So the alert was
    # notifying a routine self-healing blip on 18 of 19 days while the one
    # genuinely actionable outage looked identical at the moment it fired.
    #
    # 120s sits 2.6x above the worst benign episode and 53x below the real
    # one, so the separation is measured, not guessed. The WARNING log line
    # still fires immediately -- it is free, it is what makes the episode
    # visible in the log, and the audit greps for it. Only the NOTIFICATION
    # waits. A 2-minute delay costs nothing here: this alert is LOW and
    # informational by construction (the bot does not exit and cannot repair
    # the session), and the actionable one is the BROKER's own HIGH, which it
    # raises only after >=2 failed re-auth cycles.
    #
    # This is deliberately applied at the LATCH, which both the morning gate
    # and the intraday re-check share, so the two cannot drift apart.
    BROKER_OUTAGE_ALERT_AFTER_S = 120
    broker_outage_since = None  # monotonic seconds at the start of the episode
    broker_outage_alerted = False

    # Polish Item 1: IBKR-specific Telegram alert bridge. Polls the broker's
    # circuit-breaker state + snapshot warmup exhaustion counter once per
    # iteration. Idempotent per state transition (each CLOSED→OPEN fires
    # ONE alert; stuck-OPEN reminders every 15 min, capped 4/day per
    # family). main.py calls on_ensure_connected_failed() at both
    # ensure_connected() gates so the operator doesn't see the bot
    # vanish silently.
    alert_hooks = IBKRAlertHooks(broker, strategy.alert_service)
    trade_logger.log_event("IBKR alert hooks initialized (breaker / warmup / re-auth)")

    try:
        while not shutdown_requested:
            try:
                # Check for new trading day
                today = get_us_market_time().date()
                if today != last_day:
                    trade_logger.log_event("New trading day detected - resetting strategy")
                    strategy._reset_for_new_day()
                    # 2026-08-31 forensic: `last_day` is set UNCONDITIONALLY here
                    # regardless of whether _reset_for_new_day() succeeded — this
                    # is intentional, don't "fix" it in isolation. STATE-004's own
                    # retry budget (strategy.py: STATE004_MAX_ATTEMPTS /
                    # _read_open_positions_for_new_day_reset) is what protects a
                    # transient broker blip now; without it, a bare failure here
                    # with this line still unconditional would leave the bot
                    # silently stuck in DAILY_COMPLETE forever (this loop would
                    # never attempt the reset again today).
                    last_day = today
                    last_snapshot_time = None
                    # Polish Item 1: reset per-day alert flags (first-of-day
                    # warmup-exhaustion alert + 25+ severe alert + per-day
                    # stuck-OPEN reminder counts).
                    alert_hooks.mark_new_day()

                # Polish Item 1: poll IBKR-specific signals → Telegram on
                # state transitions. Cheap when nothing changes (dict +
                # int comparison per family). Wrapped in its own
                # exception-handler inside the hook so a bug here cannot
                # propagate.
                alert_hooks.poll()

                # Check if market is open
                if not is_market_open():
                    market_status = get_market_status_message()
                    trade_logger.log_event(market_status)

                    holiday_name = get_holiday_name()
                    now_et = get_us_market_time()

                    if holiday_name:
                        close_reason = f"({holiday_name})"
                    elif is_weekend():
                        close_reason = "(weekend)"
                    else:
                        close_reason = ""

                    # After-hours settlement reconciliation
                    # FIX #39: Check settlement until complete, not just during 4-5 PM window.
                    # 0DTE options settle after the close, so we keep checking until
                    # settlement_complete returns True (all positions cleared).
                    today_date = now_et.date()
                    if not is_weekend() and daily_summary_sent_date != today_date:
                        try:
                            settlement_complete = strategy.check_after_hours_settlement()
                        except Exception as e:
                            trade_logger.log_error(f"Settlement check failed: {e}")
                            settlement_complete = False

                        if not settlement_complete:
                            trade_logger.log_event("Settlement pending - positions still open")
                        else:
                            # FIX #48: Don't send empty daily summary on pre-market startup
                            # If settlement is "complete" because there's nothing to settle AND
                            # we're before market open with no trading activity, skip the summary
                            # 2026-08-18: delegated to a strategy method (was inlined here) so a
                            # calendar variant can override it — its daily_state.entries always
                            # holds any CARRIED multi-day position, so the naive len(entries) > 0
                            # check below is trivially true for as long as one is held, even on a
                            # day nothing new happened (see CalendarStrategyBase._had_trading_
                            # activity_today's docstring for the 2026-08-18 incident this fixed).
                            market_open_time = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
                            had_trading_activity = strategy._had_trading_activity_today()
                            is_after_market_close = now_et.hour >= 16  # 4 PM or later

                            # PHANTOM-SUMMARY GUARD (06-03 incident): if the bot
                            # was down at the 9:30 open and started mid-session, it
                            # can reach the close still holding the PRIOR day's
                            # in-memory state with no live price captured for today.
                            # A summary built from it records yesterday's entries/P&L
                            # under today's date (spx_close=0) — the phantom row.
                            # Use the RESOLVED close (recovers the day's last
                            # recorded tick when the live current_price has gone
                            # to 0 at a late after-hours write — e.g. C's 0DTE
                            # settlement completing ~6h after the close). Without
                            # this, a legitimate traded day was mis-flagged as a
                            # phantom and its summary+metrics silently skipped
                            # (the 2026-06-05→11 C recording gap).
                            _resolve = getattr(strategy, "_resolve_spx_close", None)
                            _spx_close = _resolve() if callable(_resolve) else strategy.current_price
                            # Ask for the REASONS, not just a bool: the two
                            # staleness signatures have different consequences and
                            # the log must name the one that actually fired. The
                            # old message asserted "stale prior-day state" (i.e.
                            # only STALE_NO_RESET) unconditionally, and on variant
                            # GF's first start it fired on STALE_NO_SPX_TODAY with
                            # state_date == today — naming a cause that was
                            # demonstrably absent (2026-12-07).
                            _stale_reasons = strategy._daily_summary_stale_reasons(
                                getattr(strategy.daily_state, "date", "") or "",
                                now_et.strftime("%Y-%m-%d"),
                                _spx_close,
                            )

                            if (had_trading_activity or is_after_market_close) and _stale_reasons:
                                # Skip the WHOLE summary (DB + Sheets + metrics) and
                                # lock the gate so we don't retry the stale write all
                                # evening. A clean row records after the next reset.
                                #
                                # Severity is DERIVED from what is actually at
                                # stake, not fixed:
                                #   • STALE_NO_RESET present  -> the 06-03 phantom
                                #     signature; real aggregates belong to another
                                #     day. Always ERROR.
                                #   • trading activity today  -> a day that traded
                                #     is losing its summary (the 2026-06-05..11 C
                                #     recording gap). ERROR.
                                #   • otherwise               -> nothing traded and
                                #     there is no close to record, so NOTHING IS
                                #     LOST. That is a brand-new variant's first
                                #     start, or a start after the close. WARNING.
                                _no_reset = strategy.STALE_NO_RESET in _stale_reasons
                                _loses_data = _no_reset or had_trading_activity
                                _px_note = ""
                                if (_spx_close or 0) != (strategy.current_price or 0):
                                    # These differ exactly when _resolve_spx_close
                                    # recovered (or failed to recover) a close that
                                    # the live price no longer holds — which is the
                                    # whole reason the resolver exists. Report the
                                    # value the DECISION used, and the live one
                                    # beside it, rather than silently printing the
                                    # other variable as the old line did.
                                    _px_note = f", live current_price={strategy.current_price}"
                                _msg = (
                                    "Daily summary SKIPPED — "
                                    + "; ".join(_stale_reasons)
                                    + f" (state_date={getattr(strategy.daily_state, 'date', '') or 'unset'}"
                                    + f", today={now_et.strftime('%Y-%m-%d')}"
                                    + f", spx_close={_spx_close}{_px_note}"
                                    + f", traded_today={had_trading_activity})"
                                    + (" Real aggregates are being discarded — investigate."
                                       if _loses_data
                                       else " Nothing traded and there is no close to record,"
                                            " so no data is lost.")
                                    + " Resets at the next day boundary."
                                )
                                if _loses_data:
                                    trade_logger.log_error(_msg)
                                else:
                                    trade_logger.log_event(_msg, level="WARNING")
                                daily_summary_sent_date = today_date
                            elif had_trading_activity or is_after_market_close:
                                trade_logger.log_event("Settlement complete - sending daily summary...")
                                try:
                                    strategy.log_daily_summary()
                                    strategy._record_daily_summary_to_db()
                                    # Fix #65: Also log post-settlement account summary and performance metrics
                                    # These were previously only logged during market hours heartbeat (pre-settlement),
                                    # meaning the final values with settled P&L were never recorded
                                    # I-M1: force=True so the settled-state
                                    # account-summary + position-snapshot writes
                                    # bypass the intraday Sheets-write throttle —
                                    # otherwise the final daily record could be
                                    # silently dropped (DB stays authoritative).
                                    strategy.log_account_summary(force=True)
                                    # AUD5 C-3: pass an EXEMPT period so the
                                    # settled-P&L write bypasses the intraday
                                    # Sheets-write throttle (heartbeat callers
                                    # keep the default "Intraday").
                                    strategy.log_performance_metrics(period="End of Day")
                                    strategy.log_position_snapshot(force=True)
                                except Exception as e:
                                    trade_logger.log_error(f"Failed to log daily summary: {e}")
                                daily_summary_sent_date = today_date
                                # AUD5: accurate event text — dry-run shadows
                                # have Sheets + alerts off (the sends are no-ops).
                                if trade_logger.google_logger.enabled:
                                    trade_logger.log_event("Daily summary sent to Google Sheets and alerts")
                                else:
                                    trade_logger.log_event("Daily summary recorded (Sheets/alerts disabled — local/DB only)")
                            else:
                                # FIX #82: Do NOT lock the settlement gate pre-market when there's no activity.
                                # At midnight ET, _reset_for_new_day() clears the registry, then settlement
                                # finds nothing and returns True. If we set daily_summary_sent_date here,
                                # the gate stays locked ALL DAY, preventing post-market settlement at 4 PM.
                                # Only lock the gate after market close (is_after_market_close handled above).
                                trade_logger.log_event("Settlement complete - no trading activity yet (pre-market), gate stays open")

                    sleep_time = calculate_sleep_duration(max_sleep=900)
                    market_open_time = now_et.replace(hour=9, minute=30, second=0, microsecond=0)

                    # STATE-004 restart-gap backstop (2026-09-06).
                    #
                    # _reset_for_new_day() — where the overnight-position check
                    # historically lived — only fires when a process observes the
                    # ET date CHANGE under it. If NO process survives across ET
                    # midnight (VM reboot, crash storm, a deploy straddling
                    # midnight), every process starts with the date already
                    # stamped to today, the reset never runs, and the check is
                    # silently skipped for that day.
                    #
                    # Guards, all of which matter:
                    #   * now_et.time() < OVERNIGHT_CHECK_WINDOW_END_ET (09:20)
                    #     — MANDATORY. The check reads the WHOLE account (no
                    #     symbol/variant filter), so it may only run when no
                    #     variant can legitimately hold a position. This same
                    #     market-closed branch ALSO runs at 16:30 with 0DTE legs
                    #     still legitimately open, which is why the guard is
                    #     "before the window ends", not merely "market closed".
                    #     The 10-minute margin before the 09:30 open covers the
                    #     check's own ~4-minute worst-case retry budget; see the
                    #     constant's comment in strategy.py.
                    #   * weekday + not a holiday — no point on a closed day; the
                    #     next real rollover covers it.
                    #   * owed — run_overnight_check_if_owed() no-ops once the
                    #     check has completed cleanly for this ET date.
                    #
                    # Deliberately NOT inside the once-per-day
                    # `last_session_check_date` block below: a deferred or failed
                    # check must be free to retry on the next loop while still
                    # pre-market. Runs before the open, so its retry sleeps cost
                    # nothing and can't stall stop monitoring.
                    _oc_owed = (
                        now_et.weekday() < 5
                        and not holiday_name
                        and hasattr(strategy, "run_overnight_check_if_owed")
                        and getattr(strategy, "_overnight_check_date", None)
                        != now_et.strftime("%Y-%m-%d")
                    )
                    if _oc_owed and now_et.time() < OVERNIGHT_CHECK_WINDOW_END_ET:
                        try:
                            if broker.ensure_connected():
                                _oc = strategy.run_overnight_check_if_owed()
                                if _oc not in ("already_done", "clean"):
                                    trade_logger.log_event(
                                        f"Pre-market overnight-position check: {_oc}"
                                    )
                            else:
                                trade_logger.log_event(
                                    "Pre-market overnight-position check deferred "
                                    "— broker session unavailable; will retry."
                                )
                        except Exception as e:
                            # Never let the backstop take the bot down: the
                            # midnight reset remains the primary path and the
                            # hourly orphan sweep is a further backstop.
                            trade_logger.log_error(
                                f"Pre-market overnight-position check errored "
                                f"({e}) — continuing; check stays owed."
                            )
                    elif _oc_owed and now_et < market_open_time:
                        # Owed, but the process came up too late in the
                        # pre-market window to run the check safely (e.g. a
                        # RestartSec=30 crash loop spanning 09:20-09:30).
                        # Deliberately skipped rather than run into RTH. The
                        # hourly reconciliation's orphan sweep still fires a
                        # CRITICAL alert ~2 min after the open if a genuine
                        # overnight leg exists, so this is not a blind spot.
                        trade_logger.log_event(
                            "Pre-market overnight-position check SKIPPED — "
                            f"started after {OVERNIGHT_CHECK_WINDOW_END_ET:%H:%M} ET. "
                            "Orphan sweep remains the backstop."
                        )

                    if now_et < market_open_time and now_et.weekday() < 5 and not holiday_name:
                        seconds_until_open = (market_open_time - now_et).total_seconds()
                        if seconds_until_open > 0 and seconds_until_open < sleep_time:
                            sleep_time = int(seconds_until_open)
                            trade_logger.log_event(f"Pre-market: will wake at 9:30 AM ({sleep_time}s)")

                    if sleep_time > 0:
                        minutes = sleep_time // 60
                        # IBKR session keepalive is handled by IBClient's
                        # Tickler thread; no manual token refresh needed.
                        trade_logger.log_event(f"HEARTBEAT | Market closed {close_reason} - sleeping for {minutes}m")

                        if not interruptible_sleep(sleep_time):
                            break
                    else:
                        trade_logger.log_event(f"HEARTBEAT | Market closed {close_reason} - rechecking in 60s")
                        if not interruptible_sleep(60):
                            break
                    continue

                # P7: morning IBKR re-auth gate. The brokerage session does
                # NOT survive IBKR's ~01:00 ET daily server reset or the 24h
                # live-session-token TTL — ibind's Tickler only holds off the
                # idle timeout. Verify (and, if stale, re-establish) the
                # session once per trading day before any entry. On failure,
                # break the loop so systemd restarts with a fresh connect().
                if last_session_check_date != today:
                    trade_logger.log_event("Verifying IBKR session for the trading day...")
                    if not broker.ensure_connected():
                        if _is_broker_mode:
                            # 2026-06-03: broker self-heals in its own loop;
                            # restarting THIS bot can't fix it. Pause trading +
                            # wait (re-check each loop) instead of exiting into a
                            # StartLimit crash-loop. Alert/log ONCE per outage.
                            if not broker_outage_active:
                                broker_outage_active = True
                                broker_outage_since = time.monotonic()
                                broker_outage_alerted = False
                                # WARNING, not ERROR. In broker mode this is a
                                # routine, self-healing pause — we deliberately
                                # do NOT exit, and the paired alert is LOW. It
                                # fired on a/f/h at 09:30 on 2026-10-23 and
                                # showed up in an error sweep as three faults
                                # that were nothing of the kind. Reserve ERROR
                                # for the legacy path below, where the outage
                                # really does end in a restart.
                                trade_logger.log_event(
                                    "Broker session unavailable (morning re-auth "
                                    "gate) — pausing trading and waiting for the "
                                    "broker to self-heal (NOT exiting).",
                                    level="WARNING",
                                )
                            if (not broker_outage_alerted
                                    and broker_outage_since is not None
                                    and time.monotonic() - broker_outage_since
                                    >= BROKER_OUTAGE_ALERT_AFTER_S):
                                broker_outage_alerted = True
                                alert_hooks.on_ensure_connected_failed(
                                    reason=(
                                        "morning daily re-auth gate, still down "
                                        f"after {BROKER_OUTAGE_ALERT_AFTER_S}s"
                                    ),
                                    paused=True,
                                )
                            interruptible_sleep(BROKER_OUTAGE_RECHECK_S)
                            continue
                        # Legacy direct-IBClient: a fresh-connect restart re-auths.
                        alert_hooks.on_ensure_connected_failed(
                            reason="morning daily re-auth gate"
                        )
                        trade_logger.log_error(
                            "IBKR session could not be re-established — "
                            "exiting for systemd restart (fresh connect)."
                        )
                        break
                    if broker_outage_active:
                        broker_outage_active = False
                        broker_outage_since = None
                        broker_outage_alerted = False
                        trade_logger.log_event("Broker session recovered — resuming trading.")
                    last_session_check_date = today
                    last_intraday_session_check = datetime.now()
                    trade_logger.log_event("IBKR session verified.")

                # P7-audit H6: intraday session re-check. The daily gate
                # above only fires once/day, so a mid-session 401/410
                # (the 24h LST TTL elapsing mid-day, IBKR-side restart,
                # a competing login) would silently leave the bot
                # trading on a dead session. Re-verify every 15 minutes via
                # ensure_connected(). Behavior depends on the broker object:
                #   - legacy direct IBClient (CALYPSO_BROKER_URL unset):
                #     ensure_connected() itself round-trips auth/status (one
                #     cheap call if healthy) and re-establishes if not.
                #   - deployed BrokerClient (CALYPSO_BROKER_URL set): it GETs the
                #     broker's /health, which is now AUTHORITATIVE — the broker
                #     performs a LIVE check_auth_status() round-trip per call
                #     (audit #13), reporting connected only when the session is
                #     authenticated AND connected AND not competing (5s cached).
                #     Session RE-ESTABLISH still happens in calypso-broker's own
                #     maintenance loop, not here. Either way a dead session
                #     reports connected=False here, so this gate fails CLOSED and
                #     breaks for restart.
                now_ = datetime.now()
                if (now_ - last_intraday_session_check).total_seconds() >= INTRADAY_SESSION_CHECK_INTERVAL_S:
                    if not broker.ensure_connected():
                        if _is_broker_mode:
                            # 2026-06-03: broker self-heals; restarting THIS bot
                            # can't fix it and crash-loops StartLimit. Pause +
                            # wait (re-check each loop), don't exit. Alert ONCE.
                            if not broker_outage_active:
                                broker_outage_active = True
                                broker_outage_since = time.monotonic()
                                broker_outage_alerted = False
                                # WARNING for the same reason as the morning
                                # gate above: a self-healing pause is not a
                                # fault, but it is not routine either.
                                trade_logger.log_event(
                                    "Broker session unavailable (intraday re-check) "
                                    "— pausing trading and waiting for the broker to "
                                    "self-heal (NOT exiting).",
                                    level="WARNING",
                                )
                            if (not broker_outage_alerted
                                    and broker_outage_since is not None
                                    and time.monotonic() - broker_outage_since
                                    >= BROKER_OUTAGE_ALERT_AFTER_S):
                                broker_outage_alerted = True
                                alert_hooks.on_ensure_connected_failed(
                                    reason=(
                                        "intraday session re-check (every 15 min), "
                                        f"still down after "
                                        f"{BROKER_OUTAGE_ALERT_AFTER_S}s"
                                    ),
                                    paused=True,
                                )
                            interruptible_sleep(BROKER_OUTAGE_RECHECK_S)
                            continue
                        # Legacy direct-IBClient: a fresh-connect restart re-auths.
                        alert_hooks.on_ensure_connected_failed(
                            reason="intraday session re-check (every 15 min)"
                        )
                        trade_logger.log_error(
                            "Intraday IBKR session check failed — "
                            "exiting for systemd restart."
                        )
                        break
                    if broker_outage_active:
                        broker_outage_active = False
                        broker_outage_since = None
                        broker_outage_alerted = False
                        trade_logger.log_event("Broker session recovered — resuming trading.")
                    last_intraday_session_check = now_

                # Directional-pivot continuous monitor (introduced 2026-05-01 in v1.26.0).
                # Fires BEFORE the strategy state machine on each heartbeat, so a
                # breach detected this tick can close open base entries before the
                # state machine's stop-loss / entry-placement logic runs. Idempotent
                # within the day (won't re-fire after the first trigger). No-op when
                # `directional_pivot.enabled: false` (default — disabled across all
                # variants as of v1.27; new B/C use Brandon GEX-breach exit instead).
                # Wrapped in try/except so a pivot bug never blocks the main loop.
                try:
                    if hasattr(strategy, "_check_directional_pivot_continuous"):
                        strategy._check_directional_pivot_continuous()
                except Exception as e:
                    trade_logger.log_error(f"Directional pivot monitor error (non-fatal): {e}", exception=e)

                # Run strategy check
                #
                # MONITOR-STARVED (2026-10-22): time this call and say so when
                # it blocks for long enough to matter. run_strategy_check does
                # entries AND stop monitoring sequentially on this one thread,
                # so a slow entry attempt is also a blind spell for every stop
                # check, MKT-046 confirmation window and A2 evaluation.
                #
                # This was completely silent until now. On 2026-10-21 the live
                # seat went 569 seconds without a tick (13:14:56 -> 13:24:25)
                # while carrying an open entry at 72% call cushion, and nothing
                # in the log said so — it was only visible as a gap in
                # market_ticks, after the fact. Measured fleet-wide since
                # 2026-09-01: b 96 spells >120s totalling 410 min, bl 17 / 98
                # min. Healthy entry attempts are p90 66s; the degraded tail is
                # 550-730s, so the two are cleanly separable and the threshold
                # below sits between them rather than being a round guess.
                #
                # Observability only — it changes no decision. The point is to
                # know when a blind spell coincides with an open position,
                # because the risk is currently LATENT: across 73 spells >180s
                # and 63 stops, none has yet overlapped (~1.6 expected by
                # chance, so zero is luck, not safety).
                _iter_started = time.monotonic()
                _cp_before = getattr(strategy, "entry_checkpoints_run", 0)
                # Exposure must be sampled BEFORE the call, not after it.
                # `active_entries` read afterwards counts an entry the block
                # ITSELF created as though it had been at risk throughout —
                # see the derivation below.
                try:
                    _open_before = len(
                        getattr(strategy.daily_state, "active_entries", ()) or ())
                except Exception:  # noqa: BLE001
                    _open_before = -1
                action = strategy.run_strategy_check()
                _iter_elapsed = time.monotonic() - _iter_started
                _cp_ran = getattr(strategy, "entry_checkpoints_run", 0) - _cp_before
                if _iter_elapsed >= MONITOR_STARVED_WARN_S:
                    try:
                        _open_after = len(
                            getattr(strategy.daily_state, "active_entries", ()) or ())
                    except Exception:  # noqa: BLE001
                        _open_after = -1
                    _level, _msg = monitor_starved_report(
                        _iter_elapsed, _open_before, _open_after, _cp_ran)
                    if _level == "warning":
                        logger.warning(_msg)
                        try:
                            strategy._log_safety_event(
                                "MONITOR_STARVED",
                                f"loop blocked {_iter_elapsed:.0f}s with "
                                f"{_open_before} open entries",
                            )
                        except Exception:  # noqa: BLE001
                            pass  # never let observability break the loop
                    else:
                        logger.info(_msg)

                consecutive_errors = 0

                skip_logging = (
                    action == "No action" or
                    "Waiting" in action or
                    "Monitoring" in action[:10]
                )
                if not skip_logging:
                    if dry_run:
                        trade_logger.log_event(f"[DRY RUN] {action}")
                    else:
                        trade_logger.log_event(action)

                # Periodic status logging
                now = datetime.now()
                if (now - last_status_time).total_seconds() >= status_interval:
                    status = strategy.get_status_summary()
                    mode_prefix = "[DRY RUN] " if dry_run else ""

                    total_pnl = status['realized_pnl'] + status['unrealized_pnl']
                    # MKT-031: Append scout score to heartbeat if available
                    scout_suffix = ""
                    if 'scout_score' in status:
                        scout_suffix = f" | Scout: {status['scout_score']}/{strategy.scout_score_threshold}"
                    # Use effective count so pre-VIX-regime heartbeats don't show /4
                    _total_entries_display = (
                        strategy._effective_total_entry_count()
                        if hasattr(strategy, "_effective_total_entry_count")
                        else len(strategy.entry_times)
                    )
                    _contracts_display = getattr(strategy, "contracts_per_entry", 1) or 1
                    _contracts_tag = f" | {_contracts_display}c" if _contracts_display > 1 else ""
                    heartbeat_msg = (
                        f"{mode_prefix}HEARTBEAT | {status['state']} | "
                        f"SPX: {status['underlying_price']:.2f} | "
                        f"VIX: {status['vix']:.2f} | "
                        f"Entries: {status['entries_completed']}/{_total_entries_display} | "
                        f"Active: {status['active_entries']} | "
                        f"Trend: {status.get('current_trend', 'N/A')}"
                        f"{_contracts_tag}"
                        f"{scout_suffix}"
                    )
                    trade_logger.log_event(heartbeat_msg)

                    # MKT-031: Detailed scout score breakdown line
                    if 'scout_score' in status:
                        trade_logger.log_event(
                            f"  Scout: {status['scout_score']}/{strategy.scout_score_threshold} "
                            f"[spike={status['scout_spike']}, momentum={status['scout_momentum']}]"
                        )

                    try:
                        position_lines = strategy.get_detailed_position_status()
                        for line in position_lines:
                            trade_logger.log_event(line)
                    except Exception as e:
                        trade_logger.log_error(f"Failed to get position status: {e}")

                    # Visual P&L bar
                    bar_width = 50
                    commission = status.get('total_commission', 0)
                    net_pnl = total_pnl - commission
                    net_sign = "+" if net_pnl >= 0 else ""
                    pnl_text = f"  {net_sign}${net_pnl:.2f} net (${commission:.2f} comm)  "
                    pnl_len = len(pnl_text)
                    left_len = (bar_width - pnl_len) // 2
                    right_len = bar_width - pnl_len - left_len
                    trade_logger.log_event(f"[{'▓' * bar_width}]")
                    trade_logger.log_event(f"[{'░' * left_len}{pnl_text}{'░' * right_len}]")
                    trade_logger.log_event(f"[{'▓' * bar_width}]")

                    # Risk & return metrics line
                    capital = status.get('capital_deployed', 0)
                    max_loss_s = status.get('max_loss_stops', 0)
                    max_loss_c = status.get('max_loss_catastrophic', 0)
                    return_pct = (net_pnl / capital * 100) if capital > 0 else 0
                    return_sign = "+" if return_pct >= 0 else ""
                    # An undefined-risk structure (variant G's naked strangle)
                    # returns inf here: its loss if the stops fail really is
                    # unbounded. Render that as a WORD — "$inf" reads like a
                    # formatting bug, and the old "$0" read like safety.
                    _ml_c = (
                        "UNBOUNDED" if math.isinf(max_loss_c)
                        else f"${max_loss_c:,.0f}"
                    )
                    trade_logger.log_event(
                        f"  Capital: ${capital:,.0f} | "
                        f"Max Loss: ${max_loss_s:,.0f} (stops) / {_ml_c} (no stops) | "
                        f"Return: {return_sign}{return_pct:.1f}%"
                    )

                    # MKT-018: Early close ROC tracking
                    ec_status = status.get('early_close_status', {})
                    if ec_status.get('tracking'):
                        roc_current = ec_status.get('roc', 0)
                        roc_threshold = ec_status.get('threshold', 0.02)
                        roc_sign = "+" if roc_current >= 0 else ""
                        close_cost = ec_status.get('close_cost', 0)
                        trade_logger.log_event(
                            f"  Early Close: ROC {roc_sign}{roc_current*100:.2f}% / "
                            f"{roc_threshold*100:.1f}% threshold | "
                            f"Close cost: ${close_cost:.0f} ({ec_status.get('active_legs', 0)} legs)"
                        )
                        # MKT-023: Hold check preview
                        hc = ec_status.get('hold_check', {})
                        if hc:
                            lean = hc.get('market_lean', '')
                            if lean and lean not in ('ONE_SIDED', 'EQUAL') and 'worst_case_hold_pnl' in hc:
                                decision = "HOLD" if not hc.get('should_close', True) else "CLOSE"
                                wc = hc['worst_case_hold_pnl']
                                cn = hc.get('close_now_pnl', 0)
                                diff = wc - cn
                                diff_sign = "+" if diff >= 0 else ""
                                expire_str = ""
                                if 'all_expire_pnl' in hc:
                                    expire_str = f" | expire=${hc['all_expire_pnl']:.0f}"
                                trade_logger.log_event(
                                    f"  Hold Check: {decision} | close=${cn:.0f} vs hold=${wc:.0f} "
                                    f"({diff_sign}{diff:.0f}){expire_str} | {lean} "
                                    f"(C:{hc.get('avg_call_cushion', 0):.0f}%/P:{hc.get('avg_put_cushion', 0):.0f}%)"
                                )
                    elif ec_status.get('triggered'):
                        trade_logger.log_event(
                            f"  Early Close: TRIGGERED at {ec_status.get('trigger_time', 'N/A')} | "
                            f"Locked P&L: ${ec_status.get('locked_pnl', 0):.2f}"
                        )

                    strategy.log_account_summary()
                    strategy.log_performance_metrics()
                    strategy.log_position_snapshot()
                    strategy._save_state_to_disk()
                    strategy._record_heartbeat_to_db()
                    last_status_time = now

                # Hourly Bot Logs
                if (now - last_bot_log_time).total_seconds() >= bot_log_interval:
                    try:
                        status = strategy.get_status_summary()
                        ema_info = ""
                        if status.get('ema_short', 0) > 0:
                            diff_sign = "+" if status.get('ema_diff_pct', 0) >= 0 else ""
                            ema_info = f", EMA20={status['ema_short']:.0f}/EMA40={status['ema_long']:.0f} ({diff_sign}{status['ema_diff_pct']*100:.2f}%)"
                        trade_logger.log_bot_activity(
                            level="INFO",
                            component="HydraStrategy",
                            message=f"Hourly: State={status['state']}, Entries={status['entries_completed']}, Trend={status.get('current_trend', 'N/A')}{ema_info}, P&L=${status['realized_pnl'] + status['unrealized_pnl']:.2f}",
                            spy_price=status['underlying_price'],
                            vix=status['vix'],
                            flush=True
                        )
                        last_bot_log_time = now
                    except Exception as e:
                        trade_logger.log_error(f"Hourly bot log error: {e}")

                # 30-minute Telegram position snapshot
                if (strategy.daily_state.entries_completed > 0 and
                    (last_snapshot_time is None or
                     (now - last_snapshot_time).total_seconds() >= snapshot_interval)):
                    try:
                        snapshot_msg = strategy.build_telegram_snapshot()
                        strategy.alert_service.send_alert(
                            alert_type=AlertType.POSITION_SNAPSHOT,
                            title="Position Snapshot",
                            message=snapshot_msg,
                            priority=AlertPriority.LOW,
                            contracts=getattr(strategy, 'contracts_per_entry', 1),
                        )
                        last_snapshot_time = now
                    except Exception as e:
                        trade_logger.log_error(f"Failed to send Telegram snapshot: {e}")

                # Sleep until next check
                status = strategy.get_status_summary()
                if status['state'] == 'DailyComplete' and status['active_entries'] == 0:
                    if not interruptible_sleep(60):
                        break
                elif status['active_entries'] > 0:
                    recommended_interval = strategy.get_recommended_check_interval()
                    if not interruptible_sleep(recommended_interval):
                        break
                else:
                    if not interruptible_sleep(check_interval):
                        break

            except KeyboardInterrupt:
                shutdown_requested = True
                break

            except Exception as e:
                consecutive_errors += 1
                trade_logger.log_error(f"Error in main loop (#{consecutive_errors}): {e}", exception=e)

                if consecutive_errors >= 5:
                    trade_logger.log_safety_event({
                        "event_type": "HYDRA_CONSECUTIVE_ERRORS",
                        "spy_price": strategy.current_price,
                        "vix": strategy.current_vix,
                        "description": f"Main loop has {consecutive_errors} consecutive errors",
                        "result": "Continuing but system may be unstable"
                    })
                    logger.critical(f"CRITICAL: {consecutive_errors} consecutive errors in main loop!")

                # P7-audit M1: a persistent fault (dead IBKR session, a
                # strategy bug) must not spin forever — break so systemd
                # restarts with a fresh connect(). StartLimitBurst caps
                # the restart loop. 15 ≈ 15s of failures at check_interval=1.
                if consecutive_errors >= 15:
                    trade_logger.log_error(
                        f"{consecutive_errors} consecutive main-loop errors — "
                        f"exiting for a clean systemd restart."
                    )
                    break

                if not interruptible_sleep(check_interval):
                    break

    finally:
        trade_logger.log_event("=" * 60)
        trade_logger.log_event("INITIATING GRACEFUL SHUTDOWN")
        trade_logger.log_event("=" * 60)

        # Stop Telegram command handler
        try:
            telegram_cmd_handler.stop()
        except Exception:
            pass

        # FIX #75: Wait for async fill corrections before shutdown
        if strategy is not None:
            strategy._wait_for_pending_fill_corrections(timeout=15.0)

        try:
            if strategy is not None:
                status = strategy.get_status_summary()
                state = status.get('state', 'Unknown')
                entries = status.get('entries_completed', 0)
                realized = status.get('realized_pnl', 0)
                unrealized = status.get('unrealized_pnl', 0)
                active = status.get('active_entries', 0)

                trade_logger.log_event(
                    f"Final Status: State={state}, "
                    f"Entries={entries}, "
                    f"P&L=${realized + unrealized:.2f}"
                )

                if active > 0:
                    spy_price = status.get('underlying_price', 0)
                    vix = status.get('vix', 0)
                    # L-M9: the discriminator for "is this a real safety event" is
                    # PLANNED (SIGTERM → shutdown_requested) vs UNEXPECTED (crash/
                    # OOM-kill), NOT dry_run alone. A planned `systemctl restart`
                    # with open positions is normal operation — systemd
                    # (Restart=always) brings the bot back and recovery re-adopts
                    # the positions — so it must not trip the CRITICAL/safety_event
                    # cascade every time (the old code did, on every routine
                    # restart of the live-order paper variant). Only an UNEXPECTED
                    # shutdown of a non-dry-run variant is a genuine safety event.
                    planned = bool(shutdown_requested)
                    is_dry = getattr(strategy, 'dry_run', False)
                    if is_dry:
                        # Dry-run: the "active" positions are SIMULATED — no real
                        # risk regardless of how we stopped. INFO only.
                        logger.info(
                            f"Shutdown with {active} active SIMULATED positions "
                            f"(dry-run, no real risk). P&L: "
                            f"${realized + unrealized:.2f}"
                        )
                    elif planned:
                        # Real positions but a PLANNED restart: systemd restarts +
                        # recovery re-adopts them. Expected — WARNING, no CRITICAL
                        # safety_event, so routine restarts don't cry wolf.
                        logger.warning(
                            f"Planned shutdown with {active} active positions; "
                            f"systemd will restart and recovery will re-adopt them. "
                            f"P&L: ${realized + unrealized:.2f}"
                        )
                        trade_logger.log_event(
                            f"Planned shutdown with {active} active positions "
                            "(systemd restart + recovery expected)."
                        )
                    else:
                        # UNEXPECTED shutdown (crash/kill, no SIGTERM) with real
                        # positions — a genuine safety event: CRITICAL + safety_event.
                        logger.critical(
                            f"CRITICAL: Unexpected shutdown with {active} ACTIVE positions! "
                            f"P&L: ${realized + unrealized:.2f}"
                        )
                        trade_logger.log_event(
                            f"WARNING: Unexpected shutdown with {active} ACTIVE positions! "
                            "Manual intervention may be required."
                        )
                        trade_logger.log_safety_event({
                            "event_type": "HYDRA_SHUTDOWN_WITH_POSITION",
                            "spy_price": spy_price,
                            "vix": vix,
                            "description": f"Unexpected shutdown with {active} active positions",
                            "result": "Positions left open - MANUAL INTERVENTION REQUIRED"
                        })

                # Send BOT_STOPPED alert
                try:
                    reason = "Signal received" if shutdown_requested else "Unexpected shutdown"
                    # L-M9: escalate to HIGH only on an UNEXPECTED shutdown of a
                    # non-dry-run variant with positions open. A planned restart
                    # recovers, and dry-run positions are simulated → LOW (so
                    # routine A/B/C restarts don't fire a HIGH on every stop).
                    escalate = (
                        active > 0
                        and not getattr(strategy, 'dry_run', False)
                        and not bool(shutdown_requested)
                    )
                    priority = AlertPriority.HIGH if escalate else AlertPriority.LOW
                    msg = f"HYDRA stopped. Reason: {reason}\nState: {state}, Entries: {entries}, P&L: ${realized + unrealized:.2f}"
                    if active > 0:
                        msg += f"\n⚠️ {active} ACTIVE positions remaining!"
                    strategy.alert_service.send_alert(
                        alert_type=AlertType.BOT_STOPPED,
                        title="Bot Stopped" if active == 0 else f"Bot Stopped — {active} ACTIVE positions!",
                        message=msg,
                        priority=priority,
                        contracts=getattr(strategy, 'contracts_per_entry', 1),
                    )
                except Exception as e:
                    trade_logger.log_error(f"Failed to send BOT_STOPPED alert: {e}")
            else:
                trade_logger.log_event("Strategy was not initialized - no final status available")
        except Exception as e:
            trade_logger.log_error(f"Error during shutdown status reporting: {e}")

        # 2026-08-18 shutdown-hang investigation: strategy processes were
        # observed taking 44-82+ seconds (occasionally past the 100s
        # systemd TimeoutStopSec, needing a forced SIGKILL) to actually
        # exit after this point, with lingering child threads named
        # grpc_global_tim/event_engine/lifeguard — grpc-core's
        # process-global background threads, spawned by the Secret Manager
        # + Pub/Sub clients every variant constructs at startup (Pub/Sub is
        # constructed even when alerts are config-disabled, so this affects
        # ALL of A/B/C/D/E, not just alert-enabled variants). Those threads
        # can only be torn down by grpc's own internal shutdown sequence at
        # real interpreter exit, not by application code — see
        # close_alert_service_safely / AlertService.close() for what IS
        # achievable, and log_shutdown_diagnostics for the evidence this
        # investigation found was missing.
        close_alert_service_safely(strategy, trade_logger)
        log_shutdown_diagnostics(trade_logger)

        trade_logger.log_event("Shutdown complete.")
        trade_logger.shutdown()


def show_status(config: dict):
    """Show current status without entering trading loop."""
    trade_logger = setup_logging(config, bot_name=_variant_bot_name())
    # P7-audit H4: connect() raises on failure — it never returns False.
    try:
        broker = _build_broker()
        broker.connect()
    except (IBAuthError, IBConnectionError, IBClientError, BrokerError) as e:
        print(f"Failed to connect to IBKR: {e}")
        trade_logger.shutdown()
        return

    try:
        strategy = HydraStrategy(broker, config, trade_logger)
        strategy.update_market_data()
        status = strategy.get_status_summary()

        print("\n" + "=" * 60)
        print("HYDRA CURRENT STATUS")
        print("=" * 60)
        print(f"  State: {status['state']}")
        print(f"  SPX Price: {status['underlying_price']:.2f}")
        print(f"  VIX: {status['vix']:.2f}")

        # Show trend info with EMA values
        trend = status.get('current_trend', 'N/A').upper()
        ema_short = status.get('ema_short', 0)
        ema_long = status.get('ema_long', 0)
        ema_diff = status.get('ema_diff_pct', 0)
        if ema_short > 0 and ema_long > 0:
            diff_sign = "+" if ema_diff >= 0 else ""
            print(f"  Current Trend: {trend}")
            print(f"    EMA 20: {ema_short:.2f}")
            print(f"    EMA 40: {ema_long:.2f}")
            print(f"    Difference: {diff_sign}{ema_diff*100:.3f}% (threshold: ±{strategy.ema_neutral_threshold*100:.1f}%)")
        else:
            print(f"  Current Trend: {trend} (EMA not yet calculated)")

        print("\n  Entry Schedule:")
        for i, entry_time in enumerate(strategy.entry_times):
            completed = i < status['entries_completed']
            marker = "✓" if completed else "○"
            time_fmt = '%H:%M:%S' if hasattr(strategy, 'vix_gate_enabled') and strategy.vix_gate_enabled else '%H:%M'
            print(f"    {marker} Entry #{i+1}: {entry_time.strftime(time_fmt)} ET")

        print("\n  Today's Stats:")
        print(f"    Entries Completed: {status['entries_completed']}")
        print(f"    Entries Failed: {status['entries_failed']}")
        print(f"    Active Positions: {status['active_entries']}")
        print(f"    Total Credit: ${status['total_credit']:.2f}")
        print(f"    Realized P&L: ${status['realized_pnl']:.2f}")
        print(f"    Unrealized P&L: ${status['unrealized_pnl']:.2f}")
        print(f"    Total P&L: ${status['realized_pnl'] + status['unrealized_pnl']:.2f}")
        print(f"    Stops Triggered: {status['total_stops']}")

        print("=" * 60 + "\n")
    except Exception as e:
        print(f"Error getting status: {e}")
    finally:
        trade_logger.shutdown()


def main():
    """Main entry point."""
    kill_existing_instances()

    parser = argparse.ArgumentParser(
        description="HYDRA 0DTE Trading Bot — Multi-Entry Iron Condors (IBKR paper)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m bots.hydra.main              Connect to IBKR paper, place real paper orders
  python -m bots.hydra.main --dry-run    Connect to IBKR paper, simulate orders (no placement)
  python -m bots.hydra.main --status     Show current status and exit

The IBKR-standalone branch trades the paper account only — there is no
live-money path. The legacy `--live` flag is retained for CLI back-compat
and is a no-op.
        """
    )

    parser.add_argument(
        "--config", "-c",
        default="bots/hydra/config/config.json",
        help="Path to configuration file"
    )
    parser.add_argument(
        "--dry-run", "-d",
        action="store_true",
        help="Simulate orders against live IBKR paper quotes (no placement)"
    )
    parser.add_argument(
        "--status", "-s",
        action="store_true",
        help="Show current status and exit"
    )
    parser.add_argument(
        "--interval", "-i",
        type=int,
        default=1,
        help="Strategy check interval in seconds (default: 1)"
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose logging (DEBUG level)"
    )
    parser.add_argument(
        "--live", "-l",
        action="store_true",
        # P7-audit L10: kept for back-compat (no-op). The IBKR-standalone
        # branch does NOT support live trading — it talks to IBKR paper
        # only. Removing the flag would break any caller still passing
        # it; the runtime emits a NOTE that it has no effect.
        help="(DEPRECATED, no-op) Pre-migration flag retained for CLI back-compat."
    )

    args = parser.parse_args()

    print_banner()

    try:
        config = load_config(args.config)

        running_on_cloud = is_running_on_gcp()
        if running_on_cloud:
            print("\n" + "=" * 60)
            print("  RUNNING ON GOOGLE CLOUD PLATFORM")
            print("  Environment: LIVE (Cloud deployment)")
            print("  Credentials: Loaded from Secret Manager")
            print("=" * 60 + "\n")
        else:
            # HYDRA trades the IBKR paper account only — there is no
            # live-money path. `--live` is retained for CLI back-compat
            # but has no effect.
            if args.live:
                print("\n  NOTE: --live has no effect — HYDRA trades the "
                      "IBKR paper account only.\n")
            if args.dry_run:
                print("\n  Environment: IBKR PAPER (DRY RUN - No real orders)\n")
            else:
                print("\n  Environment: IBKR PAPER\n")

        if args.verbose:
            config["logging"]["log_level"] = "DEBUG"

        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

        dry_run = args.dry_run or config.get("dry_run", False)

        if args.status:
            show_status(config)
        else:
            run_bot(
                config=config,
                dry_run=dry_run,
                check_interval=args.interval,
                config_path=args.config,
            )

    except FileNotFoundError as e:
        print(f"\n  Error: {e}")
        print("  Make sure config file exists at: bots/hydra/config/config.json")
        sys.exit(1)

    except ValueError as e:
        print(f"\n  Configuration Error: {e}")
        sys.exit(1)

    except Exception as e:
        print(f"\n  Unexpected Error: {e}")
        logger.exception("Unexpected error in main()")
        sys.exit(1)


def _hard_exit(code: int):
    """Exit immediately, bypassing CPython interpreter finalization.

    ROOT CAUSE (established 2026-09-06, correcting the record). After
    run_bot()'s graceful shutdown has fully completed and logged, the process
    was spending 58-100+s inside Py_FinalizeEx and getting SIGKILLed by
    systemd at TimeoutStopSec (100s). The blocker is NOT any Python thread:
      * Every thread in the SHUTDOWN-DIAG line is a daemon — the logger's
        _process_log_queue (logger_service.py), the "Dummy-N" threads (created
        outside the threading module, e.g. by grpc), and
        Thread-CommitBatchPublisher (daemon=True in the installed
        google-cloud-pubsub). Daemon threads cannot block threading._shutdown().
      * On 2026-09-03 ALL SEVEN units were SIGKILLed in the same second, and
        six of them (A/C/D/E/F/G) never publish to Pub/Sub and had no
        Thread-CommitBatchPublisher at all. That alone rules out the publisher
        as the cause — the 2026-09-05 traceback from that thread is a
        consequence of shutdown, not its trigger.
    What actually persists to SIGKILL are grpc-core's process-global native
    threads (grpc_global_tim / event_engine / lifeguard). AlertService.close()
    already documents (2026-08-18) that those are process-wide singletons torn
    down only by grpc's own sequence at real interpreter exit and CANNOT be
    eliminated per-channel — which is exactly why closing channels was never
    going to fix this. The escape hatch is to not run finalization at all.

    WHY os._exit IS SAFE HERE — each precondition verified, not assumed:
      * ZERO atexit handlers are registered anywhere in shared/, bots/ or
        services/ (pinned by a test — see tests/test_shutdown_hard_exit_*).
      * DataRecorder commits per write; nothing is buffered awaiting exit.
      * _save_state_to_disk writes tmp + os.replace (atomic, already durable).
      * Logging handlers flush per record, and logging.shutdown() runs below.
      * This runs ONLY after main()/run_bot() has returned, i.e. after the
        graceful shutdown sequence is complete. It skips no bot logic.

    THE ONE REAL DOWNSIDE: any atexit handler added to this codebase in future
    would be silently skipped. The test above exists to catch that.
    """
    try:
        logging.shutdown()
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os._exit(code)


if __name__ == "__main__":
    _exit_code = 0
    try:
        main()
    except SystemExit as e:
        # Preserve main()'s own sys.exit(1) paths — without this, every error
        # exit would be reported to systemd as a clean 0.
        _exit_code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    finally:
        _hard_exit(_exit_code)
