#!/usr/bin/env python3
"""
Alert Service Module

Provides Telegram and email alerting for CALYPSO trading bots via Google Cloud Pub/Sub.

Architecture:
    Bot → AlertService → Pub/Sub Topic → Cloud Function → Telegram/Gmail → User

IMPORTANT: Alerts are sent AFTER actions complete, with ACTUAL results.
    1. Event occurs (e.g., wing breach detected)
    2. Bot executes the action (e.g., emergency close)
    3. Bot gets real result (e.g., actual P&L)
    4. Bot publishes alert with real data to Pub/Sub (~50ms)
    5. Bot continues to next iteration immediately
    6. Cloud Function delivers Telegram/Email asynchronously

Benefits:
    - Accurate: Alerts contain real outcomes, not predictions
    - Non-blocking: Bot doesn't wait for Telegram/Gmail API (saves 1-2s per alert)
    - Reliable once published: Pub/Sub retries delivery to the Cloud Function
      for 7 days, and a subscription-side dead-letter queue captures failures
      AFTER that point. This does NOT cover a publish-time failure (the
      message never reaching the topic at all, e.g. a client-side timeout) —
      that case is handled locally by send_alert's own retry + the
      data/failed_alerts.jsonl dead-letter fallback (see send_alert).
    - Auditable: Full trail in Cloud Logging
    - Scalable: Add new alert channels without changing bot code

Timezone:
    All timestamps use US Eastern Time (ET) - the exchange timezone.
    This ensures consistent timestamps regardless of where you travel.
    DST transitions (EST ↔ EDT) are handled automatically via pytz.

Alert Priorities:
    CRITICAL: Telegram + Email (circuit breaker, emergency exit, naked positions,
              daily halt, ITM risk close, critical intervention)
    HIGH:     Telegram only (stop loss, max loss, position issues)
    MEDIUM:   Telegram only (position opened, profit target, daily summaries)
    LOW:      Telegram only (informational, startup/shutdown)

Note: All priority levels send to Telegram for immediate visibility.
      Only CRITICAL also sends email (see _should_send_email) — narrowed from
      HIGH/MEDIUM/LOW-also-email on 2026-08-28 at the operator's request (the
      live variant alone was generating 4-8+ emails/day into a personal inbox
      for every stop loss, position close, and daily summary).

Usage:
    from shared.alert_service import AlertService, AlertPriority

    alert_service = AlertService(config)

    # Send a critical alert (Telegram + Email)
    alert_service.send_alert(
        bot_name="IRON_FLY",
        alert_type="CIRCUIT_BREAKER",
        priority=AlertPriority.CRITICAL,
        title="Circuit Breaker Triggered",
        message="5 consecutive failures detected. Trading halted.",
        details={"consecutive_failures": 5, "reason": "API timeout"}
    )
"""

import fcntl
import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from enum import Enum
import concurrent.futures as _futures
from typing import Any, Dict, Optional

import pytz

from shared.secret_manager import is_running_on_gcp, get_project_id

# US Eastern timezone (handles EST/EDT automatically based on DST)
US_EASTERN = pytz.timezone('America/New_York')

logger = logging.getLogger(__name__)

# Dead-letter file for alerts that failed to publish even after retry — see
# AlertService._write_dead_letter. Module-level (not computed inline) so
# tests can monkeypatch it to a tmp path.
FAILED_ALERTS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "failed_alerts.jsonl"
)

# Bounded wait for the dead-letter file's flock — see _write_dead_letter.
# Best-effort record of an already-failed alert; skipping it on contention
# beats blocking the caller (which can be the main trading loop).
DEAD_LETTER_LOCK_TIMEOUT_S = 2.0


def describe_exception(e: Exception) -> str:
    """Render an exception for logging without ever producing a blank string.

    Some common exceptions here (notably ``concurrent.futures.TimeoutError``,
    raised by ``Future.result(timeout=...)`` on Pub/Sub publish timeout) have
    an empty ``str(e)`` — a bare f"...: {e}" then logs nothing useful about
    WHY an alert failed. Always prefix the exception type so the log line is
    diagnosable even when the message body is empty.
    """
    text = str(e)
    return f"{type(e).__name__}: {text}" if text else type(e).__name__


# Contact fields inside the payload's `delivery` block. Named explicitly
# rather than pattern-matched: a guessing redactor that misses a renamed key
# fails silently and leaks, which is worse than one that must be updated.
_CONTACT_KEYS = ("email_address", "phone_number")

# What `future.result(timeout=...)` raises when OUR WAIT expires. Both names
# are listed deliberately: they are the same object on 3.11+ and separate
# classes before it, and getting this wrong makes the publish-timeout branch
# below unreachable rather than noisy.
_PUBLISH_TIMEOUTS = (TimeoutError, _futures.TimeoutError)


def _redact_contact_details(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Copy of ``payload`` with recipient contact details masked.

    For the LOCAL LOG ONLY. The publish-failure path logs the whole payload so
    the alert's content survives a Pub/Sub problem, but the payload also
    carries the operator's email address and phone field — and that line fired
    54 times into a rotating log file for alerts that had most likely been
    delivered anyway (see the exhaustion branch in ``send_alert``).

    The channel BOOLEANS are preserved, because "was email even requested?"
    is the diagnostically useful part and carries no personal data. The full
    unredacted payload still goes to the dead-letter file, which is the
    forensic record.

    Never mutates the input: the caller is mid-flight on the real payload and
    the publish may still be in progress against that very object.
    """
    try:
        out = dict(payload)
        delivery = out.get("delivery")
        if isinstance(delivery, dict):
            masked = dict(delivery)
            for key in _CONTACT_KEYS:
                if masked.get(key):
                    masked[key] = "[redacted]"
            out["delivery"] = masked
        return out
    except Exception:  # noqa: BLE001 — a redactor must never break logging
        # Fail CLOSED: if the copy went wrong we cannot prove the contact
        # fields are masked, so log nothing from the payload rather than risk
        # emitting it. The dead-letter file still has the whole thing.
        return {"_redaction_failed": True}


class AlertPriority(Enum):
    """Alert priority levels determining delivery channels."""
    CRITICAL = "critical"  # Telegram + Email
    HIGH = "high"          # Telegram only (was + Email before 2026-08-28)
    MEDIUM = "medium"      # Telegram only (was + Email before 2026-08-28)
    LOW = "low"            # Telegram only


class AlertType(Enum):
    """Standardized alert types for all bots."""
    # Circuit Breaker / Safety Events
    CIRCUIT_BREAKER = "circuit_breaker"
    CRITICAL_INTERVENTION = "critical_intervention"
    DAILY_HALT = "daily_halt"

    # Position Events
    POSITION_OPENED = "position_opened"
    POSITION_CLOSED = "position_closed"
    PARTIAL_FILL = "partial_fill"

    # Exit Events
    STOP_LOSS = "stop_loss"
    PROFIT_TARGET = "profit_target"
    MAX_LOSS = "max_loss"
    EMERGENCY_EXIT = "emergency_exit"
    WING_BREACH = "wing_breach"
    TIME_EXIT = "time_exit"
    DTE_EXIT = "dte_exit"

    # Risk Events
    NAKED_POSITION = "naked_position"
    DELTA_BREACH = "delta_breach"
    GAP_WARNING = "gap_warning"
    VIX_THRESHOLD = "vix_threshold"
    PREMARKET_GAP = "premarket_gap"  # Big overnight/premarket move
    VIGILANT_ENTERED = "vigilant_entered"  # Price entering 0.1%-0.3% danger zone
    VIGILANT_EXITED = "vigilant_exited"    # Price back to safe zone (>0.3%)
    ITM_RISK_CLOSE = "itm_risk_close"      # Shorts closed due to ITM risk (0.1% threshold)

    # Roll/Recenter Events
    ROLL_COMPLETED = "roll_completed"
    ROLL_FAILED = "roll_failed"
    RECENTER = "recenter"

    # System Events
    BOT_STARTED = "bot_started"
    BOT_STOPPED = "bot_stopped"
    API_ERROR = "api_error"
    CONNECTION_RESTORED = "connection_restored"

    # Order Quality Events (added 2026-02-01 for MEIC safety features)
    SLIPPAGE_ALERT = "slippage_alert"        # Fill price slippage detected
    EMERGENCY_CLOSE = "emergency_close"      # Emergency position close event
    DATA_QUALITY = "data_quality"            # Data quality issue (stale quotes, invalid P&L)
    # Terminal fallback for a caller that passed an alert_type this enum does
    # not know (see the str coercion in send_alert). It exists so such an
    # alert can still be DELIVERED: every gate and the Pub/Sub payload read
    # `.value`, so without a real member the send raised and the message was
    # lost — which is the one outcome an alerting path must never have. The
    # label is honest rather than a guess at what the caller meant.
    UNCLASSIFIED = "unclassified"

    # Market Status Events (Telegram only — none of these are CRITICAL, see _should_send_email)
    MARKET_OPENING_SOON = "market_opening_soon"  # 1h, 30m, 15m countdown
    MARKET_OPEN = "market_open"                   # Market just opened
    MARKET_CLOSED = "market_closed"               # Market just closed
    MARKET_HOLIDAY = "market_holiday"             # Holiday - market closed
    MARKET_EARLY_CLOSE = "market_early_close"     # Early close day alert

    # Daily Summary
    DAILY_SUMMARY = "daily_summary"

    # Position Snapshot (periodic Telegram dashboard)
    POSITION_SNAPSHOT = "position_snapshot"

    # Entry Events
    ENTRY_SKIPPED = "entry_skipped"  # Entry skipped (credit gate, VIX gate, illiquidity, etc.)
    ENTRY_EXECUTION_FAILED = "entry_execution_failed"  # Order placement exhausted all retries — broker/API failure, not a strategic skip

    # Variant comparison (1v1 dry-run experiment) — fires once at end-of-day
    # from variant A only. Variant B never fires (alerts.enabled=false in
    # its config), so there's no risk of double-broadcast.
    VARIANT_COMPARISON_DAILY = "variant_comparison_daily"


# Default priority mapping for alert types
DEFAULT_PRIORITIES = {
    AlertType.CIRCUIT_BREAKER: AlertPriority.CRITICAL,
    AlertType.CRITICAL_INTERVENTION: AlertPriority.CRITICAL,
    AlertType.DAILY_HALT: AlertPriority.CRITICAL,
    AlertType.NAKED_POSITION: AlertPriority.CRITICAL,
    AlertType.EMERGENCY_EXIT: AlertPriority.CRITICAL,

    AlertType.STOP_LOSS: AlertPriority.HIGH,
    AlertType.MAX_LOSS: AlertPriority.HIGH,
    AlertType.WING_BREACH: AlertPriority.HIGH,
    AlertType.ROLL_FAILED: AlertPriority.HIGH,
    AlertType.ENTRY_EXECUTION_FAILED: AlertPriority.HIGH,  # order accepted but never filled after retries — distinct from a routine skip
    AlertType.DELTA_BREACH: AlertPriority.HIGH,
    AlertType.API_ERROR: AlertPriority.HIGH,
    AlertType.PREMARKET_GAP: AlertPriority.HIGH,  # Big gap affects positions
    AlertType.VIGILANT_ENTERED: AlertPriority.HIGH,  # Price near short strike
    AlertType.ITM_RISK_CLOSE: AlertPriority.CRITICAL,  # Emergency close of shorts
    AlertType.SLIPPAGE_ALERT: AlertPriority.HIGH,  # Fill slippage detected
    AlertType.EMERGENCY_CLOSE: AlertPriority.HIGH,  # Emergency position close
    AlertType.DATA_QUALITY: AlertPriority.MEDIUM,  # Data quality issue

    AlertType.POSITION_OPENED: AlertPriority.MEDIUM,
    AlertType.POSITION_CLOSED: AlertPriority.MEDIUM,
    AlertType.PROFIT_TARGET: AlertPriority.MEDIUM,
    AlertType.ROLL_COMPLETED: AlertPriority.MEDIUM,
    AlertType.RECENTER: AlertPriority.MEDIUM,
    AlertType.TIME_EXIT: AlertPriority.MEDIUM,
    AlertType.DTE_EXIT: AlertPriority.MEDIUM,
    AlertType.GAP_WARNING: AlertPriority.MEDIUM,
    AlertType.VIX_THRESHOLD: AlertPriority.MEDIUM,
    AlertType.PARTIAL_FILL: AlertPriority.MEDIUM,
    AlertType.CONNECTION_RESTORED: AlertPriority.MEDIUM,

    AlertType.BOT_STARTED: AlertPriority.LOW,
    AlertType.BOT_STOPPED: AlertPriority.LOW,
    AlertType.DAILY_SUMMARY: AlertPriority.LOW,
    AlertType.VIGILANT_EXITED: AlertPriority.LOW,  # Back to safe zone
    AlertType.POSITION_SNAPSHOT: AlertPriority.LOW,  # Periodic Telegram dashboard

    # Market status alerts - LOW priority (informational)
    AlertType.MARKET_OPENING_SOON: AlertPriority.LOW,
    AlertType.MARKET_OPEN: AlertPriority.LOW,
    AlertType.MARKET_CLOSED: AlertPriority.LOW,
    AlertType.MARKET_HOLIDAY: AlertPriority.LOW,
    AlertType.MARKET_EARLY_CLOSE: AlertPriority.LOW,
    AlertType.ENTRY_SKIPPED: AlertPriority.LOW,  # Informational — entry skipped
    AlertType.VARIANT_COMPARISON_DAILY: AlertPriority.LOW,  # End-of-day A vs B summary
}

# Alert types that are RECORDED but never notified. See the gate in send_alert.
ROUTINE_SUPPRESSED_TYPES = {
    AlertType.ENTRY_SKIPPED,
}


class AlertService:
    """
    Alert service that publishes trading alerts to Google Cloud Pub/Sub.

    On GCP:
        - Publishes to Pub/Sub topic "calypso-alerts"
        - Cloud Function processes messages and sends Telegram/Email

    Locally:
        - Logs alerts but doesn't publish (no Pub/Sub available)
        - Set ALERT_DRY_RUN=true to test alert formatting
    """

    PUBSUB_TOPIC = "calypso-alerts"
    # Bound for close()'s background transport-close thread — a class
    # attribute (not a bare literal) so tests can monkeypatch it to a tiny
    # value instead of needing to wait out the real 5s to prove the bound
    # actually applies. See close()'s docstring.
    CLOSE_TIMEOUT_S = 5.0

    def __init__(self, config: Dict[str, Any], bot_name: str):
        """
        Initialize the alert service.

        Args:
            config: Bot configuration dictionary
            bot_name: Name of the bot (e.g., "IRON_FLY", "DELTA_NEUTRAL", "ROLLING_PUT_DIAGONAL")
        """
        self.config = config
        self.bot_name = bot_name
        self._publisher = None
        self._topic_path = None
        self._initialized = False
        # Monotonic timestamp of the last (re-)init attempt. Lets send_alert
        # retry a failed publisher construction (e.g. a transient GCP
        # auth/network hiccup at process start) on a cooldown instead of
        # staying permanently local-only for the process's whole life. See
        # the lazy-reinit block in send_alert.
        # NEGATIVE INFINITY, not 0.0. The cooldown below compares against
        # `time.monotonic()`, whose ZERO POINT IS MACHINE BOOT — so 0.0 does not
        # mean "never attempted", it means "attempted at boot". On a host that
        # has just started, `monotonic() - 0.0` is a small number, the 60s
        # cooldown reads as NOT elapsed, and the lazy Pub/Sub reinit is
        # suppressed for the first minute of uptime — exactly when a bot
        # starting alongside the machine would need it.
        #
        # Invisible on a long-running box (this laptop: 1.5M seconds of
        # uptime, so 0.0 looks like the distant past) and caught only when CI
        # ran the suite in a container 33 seconds old.
        self._last_init_attempt: float = float("-inf")
        self._dry_run = os.environ.get("ALERT_DRY_RUN", "").lower() == "true"
        # The bot's TRADING mode, not ALERT_DRY_RUN above. Used only to narrow
        # the L-C2 severity bypass: see the comment at that gate in send_alert.
        self._trading_dry_run = bool(config.get("dry_run", False))

        # Alert configuration from config file
        alert_config = config.get("alerts", {})
        self._enabled = alert_config.get("enabled", True)
        self._phone_number = alert_config.get("phone_number", "")
        self._email = alert_config.get("email", "")

        # ── Anti-spam gate state (see _apply_alert_gate) ──────────────────────
        # The single chokepoint that makes the alert stream un-spammable by
        # construction: identical alerts collapse within a per-priority window,
        # each alert TYPE is rate-limited by a token bucket, and a global email
        # ceiling caps any burst. Added 2026-06-11 after a retry-loop flooded
        # the inbox with dozens of duplicate CRITICAL/HIGH emails. All state is
        # in-process (per bot instance) and guarded by a lock because the
        # Telegram daemon thread and the main loop both call send_alert.
        self._gate_lock = threading.Lock()
        self._dedup_last: Dict[str, float] = {}        # fingerprint -> last-send monotonic ts
        self._dedup_suppressed: Dict[str, int] = {}    # fingerprint -> #suppressed since last send
        self._type_buckets: Dict[Any, Dict[str, float]] = {}  # alert_type -> token bucket
        self._email_times: list = []                   # monotonic ts of recent EMAILS (ceiling)

        # Dedicated lock for the lazy-reinit block below — deliberately NOT
        # _gate_lock. _apply_alert_gate acquires _gate_lock on EVERY send_alert
        # call; _initialize() can block for an unbounded time (GCP credential/
        # metadata-server discovery inside pubsub_v1.PublisherClient() has no
        # explicit timeout). Reusing _gate_lock here would mean a stuck reinit
        # on one thread blocks every OTHER thread's send_alert — including a
        # concurrent CRITICAL alert from the Telegram poller thread on variant
        # A — on the anti-spam gate, which has nothing to do with reinit.
        self._reinit_lock = threading.Lock()

        # Cache for the direct-Telegram bypass (see _attempt_telegram_bypass /
        # shared/telegram_direct.py) — only ever populated on a SUCCESSFUL
        # credential fetch. Stays None on a failed fetch so a later bypass
        # trigger retries rather than treating a transient Secret Manager
        # blip as a permanent failure.
        self._telegram_creds_cache: Optional[Dict[str, Any]] = None

        self._initialize()

    def _initialize(self) -> None:
        """Initialize Pub/Sub publisher if running on GCP.

        L-C2: the publisher is initialized even when alerts are DISABLED so the
        severity bypass in ``send_alert`` can still deliver CRITICAL/HIGH events
        (a disabled config must never silence an emergency on the live-order
        variant). Routine LOW/MEDIUM alerts are still suppressed at the
        ``send_alert`` gate — only the publisher setup is no longer skipped.
        """
        if not self._enabled:
            logger.info(
                "Alert service: routine alerts DISABLED in config "
                "(CRITICAL/HIGH still delivered via severity bypass)"
            )
            # Intentionally fall through to publisher init below so the bypass
            # path has a working Pub/Sub channel for emergencies.

        if self._dry_run:
            logger.info("Alert service running in DRY RUN mode (ALERT_DRY_RUN=true)")
            self._initialized = True
            return

        if not is_running_on_gcp():
            logger.info("Not running on GCP - alerts will be logged only")
            return

        try:
            from google.cloud import pubsub_v1

            project_id = get_project_id()
            if not project_id:
                logger.error("Could not determine GCP project ID for Pub/Sub")
                return

            self._publisher = pubsub_v1.PublisherClient()
            self._topic_path = self._publisher.topic_path(project_id, self.PUBSUB_TOPIC)
            self._initialized = True

            logger.info(f"Alert service initialized with Pub/Sub topic: {self._topic_path}")

        except ImportError:
            logger.warning(
                "google-cloud-pubsub not installed. Run: pip install google-cloud-pubsub"
            )
        except Exception as e:
            logger.error(f"Failed to initialize Pub/Sub publisher: {describe_exception(e)}")

    def close(self) -> None:
        """Best-effort teardown of the Pub/Sub publisher's gRPC channel.

        Part of the 2026-08-18 shutdown-hang investigation: strategy
        processes were observed taking 44-82+ seconds (sometimes past the
        100s systemd TimeoutStopSec, needing a forced SIGKILL) to actually
        exit after logging a complete graceful-shutdown sequence, with
        lingering child threads named grpc_global_tim/event_engine/
        lifeguard — grpc-core's process-global timer/poller/watchdog
        threads, lazily spawned by the first channel any client library
        constructs (Secret Manager at startup, this publisher — built even
        when alerts are config-disabled, see the L-C2 comment in
        _initialize). Those three threads are process-wide singletons only
        torn down by grpc's own internal shutdown sequence at real
        interpreter exit, NOT per-channel — closing this one publisher
        cannot eliminate them. What it DOES do, correctly: releases this
        channel's own connection/subchannel state promptly instead of
        leaving it to Channel.__del__, which deliberately does not close
        the channel (upstream grpc/grpc#12531) — real, achievable cleanup,
        called once from main.py's shutdown sequence right before the
        final "Shutdown complete" log line. Safe to call multiple times or
        when the publisher was never constructed.

        Round-1 adversarial review (2026-08-18) caught that the first
        version of this method called transport.close() with NO timeout —
        breaking this codebase's own established convention for every
        other potentially-hanging client-library call (Sheets/Secret
        Manager 10s, ib_oauth 30s — see CLAUDE.md's "Bot frozen" section)
        and running unconditionally on the exact shutdown path this
        investigation exists to unblock. If transport.close() itself ever
        stalled, it would block BEFORE log_shutdown_diagnostics even runs.
        Fixed to match shared/logger_service.py's _sheets_call_with_timeout
        pattern: run the close on a daemon thread, bound the wait, give up
        (but let the thread keep running in the background) past the
        timeout rather than block shutdown on it.

        Snapshots self._publisher into a local BEFORE clearing the
        instance attribute, so a concurrent send_alert() that already read
        the (still-valid-at-the-time) publisher reference keeps using its
        own snapshot rather than crashing on a None — narrows, though
        doesn't fully eliminate, the unsynchronized-access window a
        reviewer flagged (low severity, not reachable today: this is
        called exactly once, single-threaded, at the very end of
        run_bot()'s shutdown sequence — see main.py). Full locking wasn't
        added: it would need to wrap every send_alert() publish call too,
        and this class's only other lock (_reinit_lock) is deliberately
        non-blocking to avoid pileup on a possibly-hung reinit — reusing
        it here for a blocking acquire would change its behavior for a
        currently-unreachable race, which is a bigger, riskier change than
        this fix warrants."""
        publisher = self._publisher
        self._publisher = None
        self._initialized = False
        if publisher is None:
            return

        result: list = [None]

        def _do_close():
            try:
                # 2026-09-06: stop() BEFORE transport.close(). The publisher
                # runs a background commit thread per sequencer
                # (Thread-CommitBatchPublisher); closing the transport out from
                # under an in-flight commit is what produced the truncated
                # "Exception in thread Thread-CommitBatchPublisher" traceback
                # observed on 2026-09-05. stop() flushes outstanding batches and
                # refuses new publishes, so the commit thread finishes cleanly
                # instead of being amputated mid-RPC. Cosmetic — that traceback
                # was a CONSEQUENCE of shutdown, never its cause (the thread is
                # daemon=True and cannot block interpreter exit; six variants
                # that never publish at all hung identically on 2026-09-03).
                # Still inside the bounded daemon thread below, so a stop() that
                # blocks on flush cannot extend shutdown past CLOSE_TIMEOUT_S.
                try:
                    publisher.stop()
                except RuntimeError:
                    pass  # already stopped — stop()/close() are idempotent here
                except Exception as e:  # noqa: BLE001 — never fatal on shutdown
                    logger.debug(
                        f"AlertService.close(): publisher.stop() failed "
                        f"(non-fatal): {e}"
                    )
                publisher.transport.close()
            except Exception as e:  # noqa: BLE001 — never fatal, see docstring
                result[0] = e

        thread = threading.Thread(target=_do_close, daemon=True)
        thread.start()
        thread.join(timeout=self.CLOSE_TIMEOUT_S)
        if thread.is_alive():
            logger.warning(
                f"AlertService.close(): publisher transport close timed out "
                f"after {self.CLOSE_TIMEOUT_S}s (non-fatal)"
            )
        elif result[0] is not None:
            logger.debug(f"AlertService.close(): publisher transport close failed (non-fatal): {result[0]}")

    def send_alert(
        self,
        alert_type: AlertType,
        title: str,
        message: str,
        priority: Optional[AlertPriority] = None,
        details: Optional[Dict[str, Any]] = None,
        contracts: int = 1
    ) -> bool:
        """
        Send an alert via Pub/Sub.

        Args:
            alert_type: Type of alert (from AlertType enum). The annotation is
                deliberately the enum so static tooling keeps pushing callers to
                it; at runtime a str is coerced (with a WARNING) rather than
                silently bypassing the dedup/rate-limit gates.
            title: Short alert title (shown in Telegram header and email subject)
            message: Alert message body
            priority: Priority level (defaults to DEFAULT_PRIORITIES mapping)
            details: Additional structured data (e.g., prices, P&L)
            contracts: Contract count for this alert (default 1). When > 1, a
                [{N}c] prefix is automatically added to the title so every
                money-bearing alert is unmistakably annotated. Also included in
                the structured `details` payload for log filtering. Backwards
                compatible: legacy callers that don't pass this kwarg get the
                default of 1, no change in output.

        Returns:
            bool: True if alert was published successfully
        """
        # NORMALISE alert_type AT THE BOUNDARY (2026-11-16).
        #
        # Every gate downstream — the fingerprint dedup, the per-type token
        # bucket, the routine-suppression set, the email check — reads
        # `alert_type.value` or tests membership in a set of AlertType members.
        # A caller passing the bare STRING therefore raised AttributeError
        # inside the gate, which FAILS OPEN: the alert went out, but with no
        # dedup and no rate limit. `scripts/audit_telemetry_health.py` did
        # exactly that on every nightly run, so the one check that is supposed
        # to be quiet could alert daily, unthrottled.
        #
        # Fixing only that call site would leave the NEXT one free to do it
        # again, silently and with no test able to see it, so the coercion
        # lives here where every caller passes through. A string that maps to a
        # member (by value, then by name) is upgraded and the gates work
        # normally; one that maps to nothing keeps today's fail-open delivery
        # but says so at WARNING instead of surfacing as an AttributeError
        # from somewhere deep in the gate.
        if isinstance(alert_type, str):
            _raw = alert_type
            try:
                alert_type = AlertType(_raw)
            except ValueError:
                try:
                    alert_type = AlertType[_raw.upper()]
                except KeyError:
                    # Fall back to a real member rather than leaving the str in
                    # place. Leaving it was what the pre-fix code effectively
                    # did, and it did NOT "fail open": the gate raised, the
                    # error was logged as if the alert had gone out, and then
                    # the Pub/Sub payload build hit `.value` and raised again,
                    # so the message was never published at all. Delivering it
                    # under an honest label is strictly better than losing it.
                    alert_type = AlertType.UNCLASSIFIED
                    logger.warning(
                        f"send_alert got alert_type={_raw!r} as a str with no "
                        f"matching AlertType member — delivering it as "
                        f"{alert_type.value!r} so it is not lost. Pass an AlertType."
                    )
                else:
                    logger.warning(
                        f"send_alert got alert_type={_raw!r} as a str; coerced to "
                        f"{alert_type}. Pass the AlertType enum."
                    )
            else:
                logger.warning(
                    f"send_alert got alert_type={_raw!r} as a str; coerced to "
                    f"{alert_type}. Pass the AlertType enum."
                )

        # Resolve priority FIRST so the disabled-gate can honor a severity bypass.
        if priority is None:
            priority = DEFAULT_PRIORITIES.get(alert_type, AlertPriority.MEDIUM)

        # ROUTINE, HIGH-VOLUME, ALREADY-RECORDED → no notification (2026-10-28).
        # `bl` sent SIX "Entry #N Skipped" messages on 2026-10-27 — one per slot
        # on a day it skipped every slot — out of 13 alerts fleet-wide. A skip
        # is the system working, not an event to interrupt someone for.
        #
        # NOTHING IS LOST, which is the only reason this is a suppression and
        # not a downgrade: the reason is in the log, the structured row is in
        # `skipped_entries`, the safety event is recorded, and the end-of-day
        # summary already prints "(N skipped)".
        #
        # Same principle as silencing APOLLO/CLIO on 2026-10-11: keep the data,
        # drop the notification. Revert by emptying this set.
        if alert_type in ROUTINE_SUPPRESSED_TYPES:
            logger.debug(
                f"Alert suppressed (routine, recorded elsewhere): "
                f"{alert_type.value} - {title}"
            )
            return False

        # L-C2 severity bypass: when alerts are disabled we still publish
        # CRITICAL/HIGH. On the live-order (paper) variant, a naked short, a
        # failed emergency close, or a tripped breaker must never be silenced
        # just because alerts.enabled=false. LOW/MEDIUM stay suppressed.
        # ⚠️ HIGH does NOT bypass for a DRY-RUN variant (2026-10-28). The
        # bypass exists so a config with alerts off can never silence a naked
        # short, a failed emergency close or a tripped breaker — all CRITICAL.
        # A dry-run variant has no position to go naked and no order to fail:
        # its HIGH events (stop_loss, max_loss) describe SIMULATED fills.
        #
        # Measured 2026-10-27: three HIGH `stop_loss` notifications were
        # delivered from A, F and G — all dry-run, all alerts.enabled=false,
        # none actionable — out of 13 alerts that day. POS-003 position
        # mismatch, the other HIGH, is skipped outright in dry-run and so
        # could never have fired anyway.
        #
        # CRITICAL still bypasses from ANY variant: a circuit breaker or a data
        # fault is a real condition about the shared broker even when the
        # strategy observing it is only simulating.
        _bypass = ((AlertPriority.CRITICAL,) if self._trading_dry_run
                   else (AlertPriority.CRITICAL, AlertPriority.HIGH))
        if not self._enabled and priority not in _bypass:
            logger.debug(
                f"Alert skipped (disabled, {priority.value}): {alert_type.value} - {title}"
            )
            return False

        # Determine delivery channels based on priority and alert type
        send_email = self._should_send_email(alert_type, priority)

        # ── Anti-spam gate (the single chokepoint every call site passes) ─────
        # Collapses identical alerts within a per-priority window, rate-limits
        # each alert TYPE via a token bucket, and caps total emails per window.
        # ⚠️ SCOPE, corrected 2026-10-20 — this used to claim "no matter what
        # loop or retry storm fires upstream, the inbox can never be flooded
        # again." That is true only for FAST loops. The gate collapses repeats
        # inside _DEDUP_WINDOWS_S (CRITICAL: 300s), so a caller on a SLOWER
        # cadence is structurally invisible to it: POS-003 reconciles every
        # RECONCILIATION_INTERVAL_MINUTES = 60, twelve times the CRITICAL
        # window, and on 2026-10-19 an unresolved orphan sent four identical
        # CRITICALs straight through. Anything reporting a PERSISTING condition
        # on a slow loop must de-dup at its own source (see
        # strategy.py:_recon_latch_key); this gate is the burst backstop, not a
        # universal guarantee.
        # NEVER_SUPPRESS types (halt/naked/breaker/emergency) bypass this
        # entirely. Uses the RAW details for the fingerprint so
        # entry-number / side keep distinct real events distinct.
        #
        # FAIL-OPEN: a bug in the gate must never SILENCE a real alert. On any
        # gate exception we let the alert through unchanged (risk a duplicate,
        # never a missed emergency). The gate can only ever make us send LESS;
        # this guarantees a gate fault degrades to the old behaviour, not to
        # silence.
        try:
            allow, send_email, gate_note = self._apply_alert_gate(
                alert_type, priority, title, details, send_email
            )
        except Exception as e:  # pragma: no cover - defensive
            # DERIVED, NOT ASSERTED. This used to read "failing open, alert
            # sent" — which it cannot know, because the send happens below and
            # had its own way of dying. On the `alert_type`-as-str bug it was
            # actively false: the gate failed, logged "alert sent", and then the
            # payload build raised on `.value` so nothing was ever published.
            # Say what happened here (the gate was skipped), not what is hoped
            # to happen next.
            logger.error(
                "Alert gate error — gate SKIPPED for this alert (no dedup/rate "
                "limit applied); delivery continues below: %s",
                describe_exception(e),
            )
            allow, gate_note = True, ""
        if not allow:
            logger.info(
                "Alert gated [%s] %s: %s", priority.value, title, gate_note
            )
            return False
        if gate_note:
            # Surviving alert tells the user how many similar ones it stands in for.
            message = f"{message}\n\n{gate_note}"

        # Normalize contracts defensively — `or 1` handles None, 0, and missing
        # (same null-safe pattern adopted in Phase 1 recovery paths). Live entries
        # must always have contracts >= 1; anything else falls back to 1.
        effective_contracts = contracts or 1

        # Automatic title annotation when contracts > 1 so phone notifications are
        # unmissable about scale. Leaves 1-contract titles untouched for backwards
        # compat with existing alert consumers.
        display_title = title
        if effective_contracts > 1 and not title.startswith(f"[{effective_contracts}c]"):
            display_title = f"[{effective_contracts}c] {title}"

        # Enrich structured details with contract count for downstream log filtering
        enriched_details = dict(details) if details else {}
        enriched_details.setdefault("contracts", effective_contracts)

        # ── Additive display fields (Phase 7) ────────────────────────────────
        # NEW payload keys that ride alongside (never replace) the frozen
        # alert-wire `bot_name`. The Cloud Function PREFERS these for the
        # Telegram title / email subject and FALLS BACK to `bot_name` when
        # absent (older payloads / other bots). `bot_name` itself — the
        # anti-spam dedup partition key and the monitor-log column — is
        # UNCHANGED (audit AUD-1-H1): it stays self.bot_name in the payload
        # below, the fingerprint still keys on it, routing is untouched.
        # The taxonomy is stdlib-only so importing it here adds no deps.
        display_name = group_label = None
        try:
            from shared import strategy_taxonomy as _tax
            _vid = _tax.variant_id()
            # Only attach when THIS process's alert-wire name is the HYDRA-family
            # variant name the taxonomy resolves to (e.g. self.bot_name "HYDRA_C"
            # == taxonomy.bot_name("c")). A non-HYDRA AlertService (a legacy
            # IRON_FLY/DELTA_NEUTRAL instance with HYDRA_VARIANT_ID unset) would
            # otherwise be mislabeled "HYDRA Baseline" — so we leave the fields
            # off and the CF falls back to bot_name unchanged.
            if self.bot_name == _tax.bot_name(_vid):
                _m = _tax.meta(_vid)
                display_name = _m.display_name
                group_label = _tax.group(_vid).label
        except Exception as e:  # pragma: no cover - defensive; never block an alert
            logger.debug("Alert display-name resolution skipped: %s", describe_exception(e))

        # Build alert payload
        payload = {
            "bot_name": self.bot_name,
            "alert_type": alert_type.value,
            "priority": priority.value,
            "title": display_title,
            "message": message,
            "timestamp": datetime.now(US_EASTERN).isoformat(),
            "details": enriched_details,
            "delivery": {
                "telegram": True,  # All alerts go to Telegram
                "email": send_email,
                "phone_number": self._phone_number,
                "email_address": self._email
            }
        }
        # Additive only — omit keys entirely if resolution failed so the CF
        # fallback (to bot_name) triggers cleanly rather than rendering None.
        if display_name:
            payload["display_name"] = display_name
        if group_label:
            payload["group_label"] = group_label

        # Format log message
        priority_emoji = {
            AlertPriority.CRITICAL: "🚨",
            AlertPriority.HIGH: "⚠️",
            AlertPriority.MEDIUM: "📧",
            AlertPriority.LOW: "ℹ️"
        }
        emoji = priority_emoji.get(priority, "📧")

        # Use display_title (includes [Nc] prefix) so the service-side log also
        # shows contract scaling when > 1.
        log_msg = (
            f"{emoji} ALERT [{self.bot_name}] [{priority.value.upper()}] "
            f"{alert_type.value}: {display_title}"
        )

        if priority in [AlertPriority.CRITICAL, AlertPriority.HIGH]:
            logger.warning(log_msg)
        else:
            logger.info(log_msg)

        # Dry run mode - just log
        if self._dry_run:
            logger.info(f"DRY RUN - Would publish: {json.dumps(payload, indent=2)}")
            return True

        # Lazy re-init: a publisher that failed to construct (e.g. a transient
        # GCP auth/network hiccup at process start, or a prior publish-time
        # outage) must not stay permanently local-only for the rest of this
        # process's life. Retry at most once a minute — cheap, self-healing.
        #
        # Guarded by _reinit_lock (NOT _gate_lock — see its definition in
        # __init__), and the acquire is NON-BLOCKING: _initialize() can hang
        # for an unbounded time (GCP metadata-server discovery has no
        # explicit timeout), and a blocking acquire here would mean every
        # thread that sees _initialized=False piles up waiting for the SAME
        # possibly-hung call — including the Telegram poller thread on
        # variant A trying to send an unrelated CRITICAL alert. If another
        # thread is already mid-reinit, just fall through to the
        # not-initialized branch below instead of waiting for it.
        if (
            not self._initialized
            and not self._dry_run
            and is_running_on_gcp()
            and self._reinit_lock.acquire(blocking=False)
        ):
            try:
                if (
                    not self._initialized
                    and time.monotonic() - self._last_init_attempt > 60
                ):
                    self._last_init_attempt = time.monotonic()
                    logger.info("Retrying Pub/Sub publisher initialization...")
                    self._initialize()
            finally:
                self._reinit_lock.release()

        # Local mode - Pub/Sub was never initialized (not on GCP — the
        # expected, harmless case for local dev — or a sustained outage the
        # lazy-reinit above hasn't recovered from yet). Round-3 review
        # (2026-08-04) caught that this branch used to return early without
        # ever writing a dead-letter record or attempting the CRITICAL/HIGH
        # Telegram bypass below — silently dropping exactly the alerts the
        # bypass exists to protect (a Pub/Sub outage that prevents the
        # client from even CONSTRUCTING is a more severe case of the same
        # "Pub/Sub is down" scenario a per-publish-call failure covers, and
        # the original code only handled the latter). Fixed to fall through
        # to the same dead-letter + bypass logic used below. In local dev
        # (not on GCP) this is harmless and fast: _write_dead_letter just
        # writes locally, and the bypass's own credential fetch short-
        # circuits immediately via the same not-on-GCP check.
        # Snapshot into a local now, rather than re-reading self._publisher
        # inside the retry loop below — narrows (though per close()'s own
        # docstring, doesn't fully eliminate) the unsynchronized window a
        # 2026-08-18 adversarial review flagged: a concurrent close() could
        # otherwise flip self._publisher to None mid-loop, turning a
        # would-have-succeeded publish into a crash-then-caught AttributeError
        # instead of just using the reference this call already committed to.
        publisher = self._publisher
        if not self._initialized or not publisher:
            logger.info(f"Alert logged (Pub/Sub not available): {json.dumps(payload)}")
            self._write_dead_letter(payload, priority, "Pub/Sub not initialized/available")
            if priority in (AlertPriority.CRITICAL, AlertPriority.HIGH):
                self._attempt_telegram_bypass(display_title, message)
            return False

        # Publish to Pub/Sub. CRITICAL/HIGH get one retry (2 attempts total) —
        # this alert may be the last thing a process does before shutting
        # down (e.g. an emergency-exit alert), so it's worth a bounded second
        # try rather than losing it to a single transient timeout. MEDIUM/LOW
        # get one attempt only, keeping the common case (routine
        # bot_started/bot_stopped alerts fired on every restart) at today's
        # latency.
        #
        # This sleep is deliberately NOT wired to shared.ib_retry.SHUTDOWN_EVENT
        # (the 2026-08-03 shutdown-hang fix's cooperative-abort mechanism):
        # unlike an IBKR session/market retry, continuing to retry a CRITICAL/
        # HIGH alert during shutdown has real safety value (it's often the
        # alert telling an operator something needs attention), so aborting it
        # the instant shutdown begins would defeat the point.
        #
        # Worst case here is ~11s (2×5s timeout + a 1s gap). This is bounded,
        # but NOT a comfortable margin: it CAN stack, within the same shutdown
        # sequence, with a single non-abortable in-flight order-family retry's
        # documented ~55s worst case (shared/ib_retry.py — order placement is
        # deliberately excluded from shutdown-abort) if a close/entry was mid-
        # flight when SIGTERM arrived — 55s + 11s = 66s.
        #
        # ON TOP OF THAT (2026-08-04 golden-loop pass, round-1 review): a
        # failed CRITICAL/HIGH publish also triggers _attempt_telegram_bypass
        # below, adding up to ~20s more worst case (10s Secret Manager fetch
        # on a cache miss + 10s for the Telegram POST's own 2×5s retry;
        # capped at 20s, not 30s, because the double-fetch bug round-1 review
        # caught was fixed — the bypass now fetches credentials at most once
        # per attempt). Grand total worst case: 66s + 20s = 86s (hydra units)
        # / 63s(broker's own order-family worst case) + 11s + 20s = 94s
        # (calypso-broker, which also constructs its own AlertService for
        # breaker/warmup alerting). TimeoutStopSec raised accordingly — see
        # bots/hydra/__init__.py version history (2026-08-03 and 2026-08-04
        # entries) for the full numbers and the deploy/*.service values.
        max_attempts = 2 if priority in (AlertPriority.CRITICAL, AlertPriority.HIGH) else 1
        last_error: Optional[Exception] = None
        # ALERT-DUP (2026-11-11): the retry must NOT re-publish after a WAIT
        # timeout — that is what sent duplicate emails.
        #
        # `future.result(timeout=5)` raises `concurrent.futures.TimeoutError`
        # (the builtin `TimeoutError` on 3.11) purely because OUR WAIT expired.
        # The publish is still in flight, the library is still retrying it
        # internally, and — as the comment below already established — the
        # future CANNOT be cancelled. So calling `publisher.publish()` again
        # does not replace the first message, it adds a SECOND one. Pub/Sub
        # then delivers both, each with its own message id, and the Cloud
        # Function (which has no idempotency, and no shared state to build it
        # on) sends two identical emails.
        #
        # Measured, 2026-11-09 10:45 ET: the fleet logged TWO alert sends while
        # the alert function recorded THREE invocations at 15:45:11.712,
        # 15:45:11.726 and 15:45:13.023 UTC — three DISTINCT cloud_event_ids,
        # which rules out a Pub/Sub redelivery (a redelivery reuses the id).
        # The third was ours, and `bl`'s log names it:
        #   "Pub/Sub publish attempt 1/2 failed (TimeoutError) — retrying"
        #
        # So a wait timeout now RE-WAITS on the SAME future, and only a real
        # publish error starts a new one. The wall-clock budget documented
        # above is unchanged: still at most `max_attempts` waits of 5s.
        future = None
        for attempt in range(1, max_attempts + 1):
            try:
                if future is None:
                    data = json.dumps(payload).encode("utf-8")
                    future = publisher.publish(self._topic_path, data)
                message_id = future.result(timeout=5)  # Wait up to 5 seconds per attempt

                logger.debug(f"Alert published to Pub/Sub with message ID: {message_id}")
                return True

            except TimeoutError as e:
                # OUR WAIT expired; the message is probably already accepted.
                # Keep `future` so the next attempt waits on it again rather
                # than duplicating the alert.
                #
                # 2026-08-18 shutdown-hang investigation (kept — it is the
                # evidence that re-waiting is the ONLY option here): this
                # branch originally also called future.cancel(), on the theory
                # that an abandoned publish RPC stays "in flight" and
                # contributes to the process's slow exit. Round-1 adversarial
                # review caught that this doesn't hold —
                # google.cloud.pubsub_v1.publisher.futures.Future.cancel() is
                # hard-overridden to always `return False` and do nothing,
                # verified against the installed library source. So the first
                # publish can be neither cancelled nor withdrawn, which is
                # precisely why re-publishing duplicates instead of replacing.
                # See AlertService.close() for what IS achievable here.
                last_error = e
                if attempt < max_attempts:
                    logger.warning(
                        f"Pub/Sub publish attempt {attempt}/{max_attempts} timed out "
                        f"waiting for the message id — re-waiting on the SAME "
                        f"publish (NOT re-publishing; the message may already be "
                        f"accepted and a second publish would duplicate the alert)"
                    )
                    time.sleep(1)
                continue

            except Exception as e:
                last_error = e
                # A genuine publish error (serialization, permissions, topic
                # gone). Nothing is in flight, so a fresh publish is correct.
                future = None
                if attempt < max_attempts:
                    logger.warning(
                        f"Pub/Sub publish attempt {attempt}/{max_attempts} failed "
                        f"({describe_exception(e)}) — retrying"
                    )
                    time.sleep(1)

        error_desc = describe_exception(last_error)
        # DERIVE THE OUTCOME, DO NOT ASSERT IT (2026-12-05). This used to log
        # ERROR "Failed to publish alert to Pub/Sub" for every exhaustion,
        # including the one case where this module's own analysis (see the
        # ALERT-DUP block above) establishes the opposite: a
        # `concurrent.futures.TimeoutError` means OUR WAIT expired, not that
        # the publish failed. The publish is still in flight, the library is
        # still retrying it internally, and the future can be neither
        # cancelled nor withdrawn — so the message has very likely been
        # accepted and delivered.
        #
        # That mattered in practice. LOW/MEDIUM get `max_attempts = 1`, i.e. a
        # SINGLE 5s wait, which the first publish of a process regularly
        # exceeds while the gRPC channel, DNS and auth token warm up. Measured
        # fleet-wide: 54 exhaustions, EVERY ONE of them a TimeoutError on a
        # LOW or MEDIUM alert (40 bl LOW, 12 b LOW, 2 MEDIUM) and NONE on a
        # CRITICAL or HIGH. 14 of them were one alert — the 09:30 morning
        # re-auth gate — i.e. the first publish of each trading day.
        #
        # So the single most likely reading of the old ERROR line was "an
        # alert that was delivered, reported as lost", at ERROR severity, in
        # the exact log line an operator would grep to find a REAL delivery
        # failure. Third instance of the repo's own "log lines must DERIVE,
        # not assert" finding.
        # `concurrent.futures.TimeoutError` IS the builtin from Python 3.11
        # (verified on the VM: 3.11.2, `cf.TimeoutError is TimeoutError`), but
        # naming both is free and makes the intent legible without knowing
        # that — and keeps the branch correct if this ever runs on <3.11,
        # where they are DISTINCT classes and the fix would silently go inert.
        timed_out = isinstance(last_error, _PUBLISH_TIMEOUTS)
        if timed_out:
            logger.warning(
                "Pub/Sub publish UNCONFIRMED after %d wait(s) of 5s (%s): our "
                "wait expired, which is NOT evidence the publish failed — the "
                "future cannot be cancelled or re-queried, so the message was "
                "most likely accepted and delivered. Treating delivery as "
                "UNKNOWN: a duplicate is possible, a silent loss is not "
                "established. Recorded in the dead-letter file for forensics. "
                "Alert: [%s] %s",
                max_attempts, error_desc, getattr(priority, 'value', priority), display_title,
            )
        else:
            logger.error(
                "Failed to publish alert to Pub/Sub: %s — a genuine publish "
                "error (nothing was in flight), so this alert did NOT reach "
                "Pub/Sub. Alert: [%s] %s",
                error_desc, getattr(priority, 'value', priority), display_title,
            )
        # Log the content locally so it is never lost to a Pub/Sub problem —
        # but WITHOUT the recipient contact details. The full payload carries
        # the operator's email address and phone field, and this line fired 54
        # times into a world-readable, rotating log file for alerts that were
        # probably delivered anyway. The dead-letter file below keeps the
        # complete payload: it is the forensic record, on disk, not the log.
        logger.warning(
            "Alert content (delivery %s): %s",
            "unconfirmed" if timed_out else "failed",
            json.dumps(_redact_contact_details(payload)),
        )
        self._write_dead_letter(
            payload, priority,
            f"unconfirmed: {error_desc} (wait expired; may have been delivered)"
            if timed_out else error_desc,
        )

        # Last resort: Pub/Sub is the ONLY delivery path above, so a Pub/Sub
        # outage silences even a CRITICAL alert unless something bypasses it
        # entirely. CRITICAL/HIGH only — MEDIUM/LOW already stop at the
        # dead-letter record, matching every other priority-gated behavior in
        # this method (retry count, email routing, NEVER_SUPPRESS).
        #
        # DELIBERATELY UNCHANGED on the timeout path, and the reasoning is
        # worth keeping. After a WAIT timeout the original publish is still in
        # flight and uncancellable, so a bypass send CAN duplicate a
        # CRITICAL — the 2026-11-11 defect's family. We send anyway: a
        # duplicate CRITICAL is an annoyance, a LOST one can be a naked
        # position nobody is told about, and unlike the retry this is a
        # DIFFERENT channel, so it adds real delivery assurance rather than
        # just a second copy on the same one. Measured: no CRITICAL or HIGH
        # has ever reached this branch (all 54 exhaustions were LOW/MEDIUM
        # timeouts), so the duplicate risk is latent, not observed. The
        # bypass message says which case it is, so a duplicate is at least
        # explicable to whoever reads it twice.
        if priority in (AlertPriority.CRITICAL, AlertPriority.HIGH):
            self._attempt_telegram_bypass(
                display_title, message, delivery_unconfirmed=timed_out
            )

        return False

    def _attempt_telegram_bypass(
        self, title: str, message: str, *, delivery_unconfirmed: bool = False
    ) -> None:
        """Pub/Sub-independent last resort for a CRITICAL/HIGH alert whose
        normal publish+retry both failed. See shared/telegram_direct.py for
        why this is a separate module rather than a 4th duplicate of the
        Telegram-send pattern already in bots/hydra/telegram_commands.py /
        services/homer/main.py / cloud_functions/alert_processor/main.py.

        Never raises — this runs inside the failure path of send_alert
        itself; a bug here must not mask the original publish failure
        already logged and dead-lettered above it.
        """
        try:
            from shared.telegram_direct import send_telegram_direct
            from shared.secret_manager import get_telegram_credentials

            if self._telegram_creds_cache is None:
                self._telegram_creds_cache = get_telegram_credentials()

            # Round-1 review (2026-08-04) caught a real bug here: passing a
            # still-None cache straight into send_telegram_direct would have
            # made IT fetch credentials again internally (send_telegram_direct
            # fetches fresh whenever credentials=None), doubling the Secret
            # Manager timeout exposure on exactly the failure path the
            # worst-case shutdown accounting cares most about. Short-circuit
            # instead: if we already know credentials aren't available, don't
            # attempt the Telegram POST at all — one fetch attempt, not two.
            if self._telegram_creds_cache is None:
                logger.error(
                    "Bypass Telegram alert ALSO failed (no credentials) — "
                    "alert is only in the dead-letter file "
                    "(data/failed_alerts.jsonl)"
                )
                return

            # Say WHY the bypass ran — IN THE LOG, not in the alert body.
            # "Pub/Sub unavailable" is only true of a genuine publish error;
            # after a wait timeout the publish may well have succeeded, so
            # this send may be the SECOND copy. Naming that makes an
            # unavoidable duplicate explicable instead of looking like a new
            # defect.
            #
            # ⚠️ The MESSAGE ITSELF is passed through UNCHANGED, deliberately.
            # An earlier draft appended a "you may receive this twice" note to
            # the body and `test_critical_alert_triggers_telegram_bypass`
            # caught it — rightly. This is the last-resort channel for a
            # naked-position CRITICAL; diluting that text to explain our own
            # plumbing is the wrong trade, and it would make the two copies
            # differ, which is more confusing than two identical ones. The
            # operator who gets a duplicate has the log line below.
            if send_telegram_direct(
                message, title=title,
                credentials=self._telegram_creds_cache
            ):
                logger.warning(
                    "Bypass Telegram alert delivered (%s)",
                    "normal-path delivery UNCONFIRMED — this may be a duplicate"
                    if delivery_unconfirmed else "Pub/Sub unavailable",
                )
            else:
                logger.error(
                    "Bypass Telegram alert ALSO failed — alert is only in "
                    "the dead-letter file (data/failed_alerts.jsonl)"
                )
        except Exception as e:
            logger.error(f"Telegram bypass attempt raised: {describe_exception(e)}")

    def _write_dead_letter(
        self, payload: Dict[str, Any], priority: AlertPriority, error: str
    ) -> None:
        """Append a durable, independent record of a lost alert.

        Last line of defense after publish + retry both failed: the alert
        already didn't reach Pub/Sub, so this must not itself depend on
        Pub/Sub, and must never raise — a broken dead-letter write must not
        mask or replace the original publish failure already logged by the
        caller. One JSON line per failure in data/failed_alerts.jsonl,
        independent of any single bot's log file (which rotates and is easy
        to miss) and readable without journalctl/GCP access.

        This ONE file is shared by every process that constructs an
        AlertService (variants A-E and calypso-broker) — and a real Pub/Sub
        outage (the scenario this file exists for) tends to hit them all at
        once, making concurrent writers more likely than usual, not less. An
        flock() around the write prevents interleaved partial JSON lines from
        multiple processes corrupting the file; it's a best-effort advisory
        lock (POSIX-only, matches this codebase's Debian-VM deploy target —
        no Windows support anywhere in this repo) released automatically when
        the file closes even if something raises in between.

        The lock acquire is bounded (LOCK_NB + a short polling timeout), NOT
        a plain blocking flock() — this can be called synchronously from the
        main trading loop, and an unbounded blocking lock acquire would hang
        the loop indefinitely if some other writer were stuck holding it
        (paused process, degraded disk — a live process dying, even via
        SIGKILL, releases its flock immediately, so only a genuinely stuck-
        but-alive holder is a risk, but "no watchdog on a blocking call" is
        exactly the class of bug this codebase has fixed everywhere else it
        appears — see the CLAUDE.md "Bot frozen" troubleshooting entry).
        Matches the established LOCK_EX|LOCK_NB polling pattern already used
        by shared/token_coordinator.py's _acquire_lock. On a timeout, skip
        the write (still hits the outer except below, which just logs a
        warning) rather than block.
        """
        try:
            record = {
                "timestamp": datetime.now(US_EASTERN).isoformat(),
                "bot_name": self.bot_name,
                "priority": priority.value,
                "alert_type": payload.get("alert_type"),
                "title": payload.get("title"),
                "error": error,
                "payload": payload,
            }
            os.makedirs(os.path.dirname(FAILED_ALERTS_PATH), exist_ok=True)
            with open(FAILED_ALERTS_PATH, "a") as f:
                locked = False
                deadline = time.monotonic() + DEAD_LETTER_LOCK_TIMEOUT_S
                while time.monotonic() < deadline:
                    try:
                        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError:
                        time.sleep(0.1)
                if not locked:
                    raise TimeoutError(
                        f"could not acquire dead-letter file lock within "
                        f"{DEAD_LETTER_LOCK_TIMEOUT_S}s"
                    )
                try:
                    f.write(json.dumps(record) + "\n")
                finally:
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except Exception as e:
            logger.warning(
                f"Could not write dead-letter record for failed alert: {describe_exception(e)}"
            )

    # =========================================================================
    # DELIVERY CHANNEL ROUTING
    # =========================================================================

    # 2026-08-28: email narrowed to CRITICAL-only (operator request — B alone
    # was generating 4-8+ emails/day: every stop loss, every position close,
    # every profit-target close, the daily summary, plus rarer HIGH/MEDIUM
    # events, all landing in a personal inbox). Replaces the old per-type
    # _EMAIL_ALWAYS / _TELEGRAM_ONLY override lists (removed — this is now a
    # pure priority check, so there's no separate list to keep in sync with
    # DEFAULT_PRIORITIES). Telegram is UNCHANGED — every alert still goes
    # there at its normal priority; this only narrows the second, noisier
    # channel. CRITICAL today = CIRCUIT_BREAKER, CRITICAL_INTERVENTION,
    # DAILY_HALT, NAKED_POSITION, EMERGENCY_EXIT, ITM_RISK_CLOSE — the
    # genuine can't-miss-this set. To restore a type to email, raise its
    # DEFAULT_PRIORITIES entry to CRITICAL rather than special-casing it here
    # (keeps "what emails" answerable by reading one table, not two).

    # =========================================================================
    # ANTI-SPAM GATE TUNABLES (see _apply_alert_gate)
    # =========================================================================

    # Alert TYPES that bypass content-dedup and the token bucket entirely — a
    # halted bot, a naked short, a tripped breaker, an emergency exit, or an
    # operator-intervention call must ALWAYS get through. They still count
    # toward the email ceiling (so it reflects reality) but the ceiling never
    # suppresses THEM.
    _NEVER_SUPPRESS = {
        AlertType.DAILY_HALT,
        AlertType.NAKED_POSITION,
        AlertType.CRITICAL_INTERVENTION,
        AlertType.CIRCUIT_BREAKER,
        AlertType.EMERGENCY_EXIT,
    }

    # Types exempt from the per-type TOKEN BUCKET (layer 2) only — still fully
    # subject to content-dedup (layer 1) and the email ceiling (layer 3).
    #
    # 🔴 2026-10-06. Measured across B's retained logs: the bucket had dropped
    # **3 "Stop Loss Hit" alerts**, alongside 40 Position Snapshots (correctly)
    # and 4 Position Opened. The bucket is capacity 3, refilling 1 per 10 min —
    # and on 2026-10-05 B stopped twice inside 73 seconds, then a third time.
    # So the operator was NOT told about a realized loss, by design, on the days
    # it mattered most.
    #
    # THE PRINCIPLE, so this set can be reasoned about later: a type whose every
    # occurrence is a DISCRETE COMPLETED ACTION with money attached must never
    # be dropped for being frequent — each one is a different real event, and
    # there is no later alert that carries the same information. A type that
    # reports a PERSISTING CONDITION (delta_breach, wing_breach, api_error) may
    # be bucketed, because the condition is still true at the next evaluation
    # and the next alert carries the same news. That is exactly the storm
    # layer 2 was built for, so those stay in.
    #
    # Bounded by construction: B can stop at most 7 slots x 2 sides = 14 times
    # a day, and the other four types here are rare. Layer 1 still collapses
    # byte-identical repeats — the 84x/hr stuck-close flood of 2026-06-12 fired
    # IDENTICAL alerts, so dedup catches it without the bucket.
    _NEVER_RATE_LIMIT = {
        AlertType.STOP_LOSS,
        AlertType.MAX_LOSS,
        AlertType.EMERGENCY_CLOSE,
        AlertType.ENTRY_EXECUTION_FAILED,
        AlertType.ROLL_FAILED,
    }

    # Identical-alert suppression window per priority. The FIRST alert of a
    # given fingerprint always sends; repeats inside the window are collapsed
    # (counted, then rolled up on the next send). A genuinely new event
    # (different entry / side / wording) has a different fingerprint and is
    # never blocked by this.
    _DEDUP_WINDOWS_S = {
        AlertPriority.CRITICAL: 300,    # 5 min
        AlertPriority.HIGH: 600,        # 10 min
        AlertPriority.MEDIUM: 1800,     # 30 min
        AlertPriority.LOW: 3600,        # 60 min
    }

    # Per-TYPE override of the layer-1 window, for types that report a
    # PERSISTING CONDITION (2026-10-20). The per-PRIORITY windows above are
    # sized for tight loops; a caller on a SLOWER cadence than its window is
    # structurally invisible to layer 1. POS-003 reconciles hourly against a
    # 300s CRITICAL window — twelve times longer — so on 2026-10-19 an
    # unresolved orphan sent four identical CRITICALs straight through a gate
    # built to prevent exactly that.
    #
    # WHY THIS IS SAFE, and why it is NOT the 2026-10-06 token-bucket scar:
    # layer 2 drops by TYPE regardless of content, which is how three real
    # "Stop Loss Hit" alerts were lost. Layer 1 is CONTENT-keyed — the FIRST
    # occurrence always sends, a genuinely different event fingerprints
    # differently and sends immediately, and anything collapsed is COUNTED and
    # rolled up on the next send ("+N similar suppressed since last"). Widening
    # it delays no first notification and loses no event.
    #
    # 🔴 LOAD-BEARING DEPENDENCY — do not remove the persisting-condition
    # branch in `_alert_fingerprint` while this set exists. That safety
    # argument was FALSE when first written: the fingerprint kept only
    # entry_number/side from details, so every orphan alert hashed identically
    # regardless of WHICH conid, and a 4h window would have hidden a genuinely
    # NEW untracked position for four hours — strictly worse than the four
    # duplicates it fixes. The fingerprint was extended (scoped to these types)
    # to make "different condition → different fingerprint" actually true.
    # Pinned by test_persisting_condition_window_2026_10_20.py.
    #
    # MEMBERSHIP follows _NEVER_RATE_LIMIT's principle, inverted: a DISCRETE
    # COMPLETED ACTION with money attached (a stop, a fill, a failed order) is
    # a different real event each time and must NEVER be here. A PERSISTING
    # CONDITION may be, because the next alert carries the same news.
    # DELTA_BREACH / WING_BREACH / API_ERROR are named as persisting by that
    # set's own comment.
    #
    # DELIBERATELY EXCLUDED: NAKED_POSITION, DAILY_HALT, CIRCUIT_BREAKER and
    # EMERGENCY_EXIT. Those persist too, but they are active emergencies where
    # repeated prompting is the POINT — _NEVER_SUPPRESS exists so a naked short
    # always reaches the operator. CRITICAL_INTERVENTION is included despite
    # sharing that set because its own text is "MANUAL REVIEW": it needs action,
    # not hourly nagging, and it is the measured case.
    #
    # 4h is chosen to exceed the slowest periodic re-evaluation in the system
    # (RECONCILIATION_INTERVAL_MINUTES = 60) with margin, while still letting a
    # condition that survives a whole session resurface once or twice rather
    # than going quiet for the day. Source-level latches (see
    # strategy.py:_recon_latch_key) remain the PRECISE mechanism — they can see
    # a condition clear and return, which content-fingerprinting cannot. This
    # is the backstop for a call site that forgot.
    _PERSISTING_CONDITION_WINDOW_S = 4 * 3600
    _PERSISTING_CONDITION_TYPES = {
        AlertType.CRITICAL_INTERVENTION,
        AlertType.DELTA_BREACH,
        AlertType.WING_BREACH,
        AlertType.API_ERROR,
        AlertType.DATA_QUALITY,
        AlertType.VIX_THRESHOLD,
    }

    # Per-type token bucket: a burst of _BUCKET_CAPACITY, then one refill every
    # _BUCKET_REFILL_S. Catches a storm of same-TYPE alerts whose titles differ
    # just enough to dodge content-dedup (e.g. a loop that embeds a live price).
    _BUCKET_CAPACITY = 3.0
    _BUCKET_REFILL_S = 600.0            # +1 token / 10 min
    _TOKEN_EPS = 1e-9                   # float-noise tolerance, see _take_type_token

    # Hard global ceiling on EMAILS across a rolling window. Over the ceiling,
    # non-NEVER_SUPPRESS alerts downgrade to Telegram-only (they still deliver,
    # email is just capped). The backstop that bounds any conceivable burst.
    _EMAIL_CEILING = 12
    _EMAIL_CEILING_WINDOW_S = 900       # 15 min

    # Volatile tokens stripped before fingerprinting so a looping alert whose
    # only difference is a dollar amount / price / percentage collapses to one.
    _VOLATILE_TOKEN_RE = re.compile(
        r'\[\d+c\]'                       # [Nc] contract prefix
        r'|\$\s?-?\d[\d,]*(?:\.\d+)?'     # $1,234.50 / $-1200
        r'|-?\d+\.\d+%?'                  # 7190.0 / 12.5%
        r'|\b\d+%'                        # 50%
    )

    def _should_send_email(self, alert_type: AlertType, priority: AlertPriority) -> bool:
        """
        Determine if an alert should also be sent via email.

        2026-08-28: email narrowed to CRITICAL-only — see the comment above
        this class's old _EMAIL_ALWAYS/_TELEGRAM_ONLY definitions (removed)
        for the full rationale. ``alert_type`` is intentionally unused now
        (kept as a parameter for call-site compatibility and because a
        future per-type carve-out, if ever wanted, belongs here) — every
        routing decision is driven by ``priority`` alone, which already
        reflects DEFAULT_PRIORITIES (or an explicit override the caller
        passed). Telegram delivery is separate and unaffected by this method
        — every alert still reaches Telegram at its normal priority.
        """
        return priority == AlertPriority.CRITICAL

    # =========================================================================
    # ANTI-SPAM GATE
    # =========================================================================

    def _alert_fingerprint(
        self,
        alert_type: AlertType,
        title: str,
        details: Optional[Dict[str, Any]],
    ) -> str:
        """Stable identity for an alert, ignoring volatile $/price/% tokens but
        KEEPING the entry-number / side so distinct real events stay distinct.

        Two stops on entry #1 and entry #2 fingerprint differently (kept). The
        SAME stop re-fired by a loop fingerprints identically (collapsed).
        """
        norm = self._VOLATILE_TOKEN_RE.sub('#', (title or '').lower())
        norm = re.sub(r'\s+', ' ', norm).strip()
        tag = ''
        if details:
            en = details.get('entry_number')
            if en is not None:
                tag += f'|e{en}'
            sd = details.get('side')
            if sd is not None:
                tag += f'|s{sd}'
            # ── Persisting-condition identity (2026-10-20) ───────────────────
            # These types get a 4h window (_PERSISTING_CONDITION_WINDOW_S), and
            # that is ONLY safe if a genuinely different condition fingerprints
            # differently. For the measured case it did NOT: the orphan alert's
            # identity lives in details['orphans'] = {conid: qty}, and the tags
            # above keep only entry_number/side — so EVERY orphan alert
            # fingerprinted identically regardless of WHICH conid. Widening the
            # window without this would have hidden a genuinely NEW untracked
            # position for four hours, which is strictly worse than the four
            # duplicate alerts being fixed. Caught by
            # test_a_DIFFERENT_condition_sends_at_once.
            #
            # Scoped to these types so every other type's dedup identity is
            # byte-for-byte unchanged. Volatile tokens are stripped from the
            # serialized blob exactly as they are from the title, so a drifting
            # P&L figure cannot defeat the collapse while a changed conid or
            # quantity still breaks it.
            if alert_type in self._PERSISTING_CONDITION_TYPES:
                try:
                    blob = json.dumps(details, sort_keys=True, default=str)
                except Exception:
                    blob = repr(sorted(
                        ((str(k), str(v)) for k, v in details.items())))
                blob = self._VOLATILE_TOKEN_RE.sub('#', blob.lower())
                tag += '|d' + hashlib.sha1(blob.encode('utf-8')).hexdigest()[:12]
        return f'{self.bot_name}|{alert_type.value}|{norm}{tag}'

    def _take_type_token(self, alert_type: AlertType, now: float) -> bool:
        """Token-bucket admission for one alert TYPE (called under _gate_lock).
        Returns True if a token was available, False if the type is bursting."""
        b = self._type_buckets.get(alert_type)
        if b is None:
            b = {'tokens': self._BUCKET_CAPACITY, 'last': now}
            self._type_buckets[alert_type] = b
        b['tokens'] = min(
            self._BUCKET_CAPACITY,
            b['tokens'] + (now - b['last']) / self._BUCKET_REFILL_S,
        )
        b['last'] = now
        # Tolerance, not laxity. `now` is time.monotonic(), whose magnitude is
        # the host's uptime, so `(now - last)` for an EXACTLY-one-interval wait
        # is not always exactly the interval: at now=654.496627912 (a real
        # GitHub runner value, 2026-09-18) (now + 600.0) - now is
        # 599.9999999999999, crediting 0.9999999999999998 tokens and denying an
        # alert that had waited the full window. Whether that happens depends on
        # how long the machine has been up, which is not a property anything
        # should depend on. 1e-9 of a token is ~0.6 microseconds of refill — far
        # below any real shortfall, far above float noise.
        if b['tokens'] >= 1.0 - self._TOKEN_EPS:
            b['tokens'] = max(0.0, b['tokens'] - 1.0)
            return True
        return False

    def _apply_alert_gate(
        self,
        alert_type: AlertType,
        priority: AlertPriority,
        title: str,
        details: Optional[Dict[str, Any]],
        send_email: bool,
    ):
        """The single anti-spam chokepoint. Returns (allow, send_email, note).

        allow=False  → drop the alert entirely (duplicate within the priority
                       window, or the TYPE is over its token-bucket burst).
        send_email   → possibly downgraded to False when the global email
                       ceiling is hit (Telegram still delivers).
        note         → roll-up string ("+N similar suppressed") to append to the
                       surviving alert, or '' .

        Design: content-dedup (layer 1) applies to EVERY alert, including
        _NEVER_SUPPRESS, because it only collapses byte-identical repeats — the
        FIRST occurrence always sends and a distinct event (different
        entry/side/wording) fingerprints differently, so a real critical is
        never dropped. This is what protects against a tight pre-halt loop of
        CRITICAL_INTERVENTION / NAKED_POSITION re-firing identically every tick.
        _NEVER_SUPPRESS only exempts a type from the per-type token bucket
        (layer 2) and the global email ceiling (layer 3), so a halted bot /
        naked short / breaker / emergency exit always emails even in a storm.
        """
        never = alert_type in self._NEVER_SUPPRESS
        now = time.monotonic()
        with self._gate_lock:
            # ── Layer 1: content dedup (ALL alerts) ──────────────────────────
            fp = self._alert_fingerprint(alert_type, title, details)
            window = (
                self._PERSISTING_CONDITION_WINDOW_S
                if alert_type in self._PERSISTING_CONDITION_TYPES
                else self._DEDUP_WINDOWS_S.get(priority, 600)
            )
            last = self._dedup_last.get(fp)
            if last is not None and (now - last) < window:
                self._dedup_suppressed[fp] = self._dedup_suppressed.get(fp, 0) + 1
                return (False, send_email,
                        f"duplicate within {window}s "
                        f"(#{self._dedup_suppressed[fp]} suppressed)")
            # New, or window expired: record send time + capture rollup count.
            suppressed_rollup = self._dedup_suppressed.pop(fp, 0)
            self._dedup_last[fp] = now

            # ── Layer 2: per-type token bucket ──────────────────────────────
            # Skipped for never-suppress AND for discrete completed actions
            # (_NEVER_RATE_LIMIT) — see that set for why dropping a stop-loss
            # for being frequent is never correct.
            bucketed = not never and alert_type not in self._NEVER_RATE_LIMIT
            if bucketed and not self._take_type_token(alert_type, now):
                return (False, send_email,
                        f"type {alert_type.value} over burst rate")

            # ── Layer 3: global email ceiling (never-suppress always emails) ─
            if send_email:
                cutoff = now - self._EMAIL_CEILING_WINDOW_S
                self._email_times = [t for t in self._email_times if t >= cutoff]
                if len(self._email_times) >= self._EMAIL_CEILING and not never:
                    send_email = False  # downgrade to Telegram-only; email capped
                else:
                    self._email_times.append(now)

            note = (f"(+{suppressed_rollup} similar suppressed since last)"
                    if suppressed_rollup else '')
            return (True, send_email, note)

    # =========================================================================
    # CONVENIENCE METHODS FOR COMMON ALERTS
    # =========================================================================

    def circuit_breaker(
        self,
        reason: str,
        consecutive_failures: int = 0,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send circuit breaker alert (CRITICAL)."""
        extra = details or {}
        extra["failures"] = consecutive_failures

        return self.send_alert(
            alert_type=AlertType.CIRCUIT_BREAKER,
            title="Circuit Breaker Triggered",
            message=f"Trading halted after {consecutive_failures} failures.\n\n{reason}\n\nManual review required before restart.",
            priority=AlertPriority.CRITICAL,
            details=extra
        )

    def position_opened(
        self,
        position_summary: str,
        cost_or_credit: float,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send position opened alert (MEDIUM)."""
        extra = details or {}

        credit_label = "Credit received" if cost_or_credit > 0 else "Cost"
        return self.send_alert(
            alert_type=AlertType.POSITION_OPENED,
            title="Position Opened",
            message=f"{position_summary}\n\n{credit_label}: ${abs(cost_or_credit):.2f}",
            priority=AlertPriority.MEDIUM,
            details=extra
        )

    def position_closed(
        self,
        reason: str,
        pnl: float,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send position closed alert (priority based on P&L)."""
        extra = details or {}

        # Determine priority based on exit reason and P&L
        if "emergency" in reason.lower() or "circuit" in reason.lower():
            priority = AlertPriority.CRITICAL
        elif pnl < -100:  # Significant loss
            priority = AlertPriority.HIGH
        else:
            priority = AlertPriority.MEDIUM

        pnl_emoji = "✅" if pnl >= 0 else "❌"
        pnl_sign = "+" if pnl >= 0 else ""

        return self.send_alert(
            alert_type=AlertType.POSITION_CLOSED,
            title=f"Position Closed {pnl_emoji}",
            message=f"Exit: {reason}\n\nP&L: {pnl_sign}${pnl:.2f}",
            priority=priority,
            details=extra
        )

    def stop_loss(
        self,
        trigger_price: float,
        pnl: float,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send stop loss triggered alert (HIGH)."""
        extra = details or {}

        return self.send_alert(
            alert_type=AlertType.STOP_LOSS,
            title="Stop Loss Hit",
            message=f"Trigger price: ${trigger_price:.2f}\nRealized P&L: ${pnl:.2f}\n\nPosition closed automatically.",
            priority=AlertPriority.HIGH,
            details=extra
        )

    def wing_breach(
        self,
        breached_wing: str,
        current_price: float,
        wing_strike: float,
        pnl: float,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send wing breach alert for Iron Fly (HIGH)."""
        extra = details or {}

        wing_label = breached_wing.capitalize()
        direction = "below" if breached_wing.lower() == "lower" else "above"

        return self.send_alert(
            alert_type=AlertType.WING_BREACH,
            title=f"{wing_label} Wing Breached",
            message=f"Price moved {direction} {wing_label.lower()} wing.\n\nPrice: ${current_price:.2f}\nWing strike: ${wing_strike:.2f}\nP&L: ${pnl:.2f}\n\nPosition closed automatically.",
            priority=AlertPriority.HIGH,
            details=extra
        )

    def profit_target(
        self,
        target_amount: float,
        actual_pnl: float,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send profit target reached alert (MEDIUM)."""
        extra = details or {}

        return self.send_alert(
            alert_type=AlertType.PROFIT_TARGET,
            title="Profit Target Hit",
            message=f"Target: ${target_amount:.2f}\nRealized: +${actual_pnl:.2f}\n\nPosition closed with profit.",
            priority=AlertPriority.MEDIUM,
            details=extra
        )

    def emergency_exit(
        self,
        reason: str,
        pnl: float,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send emergency exit alert (CRITICAL)."""
        extra = details or {}

        return self.send_alert(
            alert_type=AlertType.EMERGENCY_EXIT,
            title="Emergency Exit Executed",
            message=f"All positions closed immediately.\n\nReason: {reason}\nRealized P&L: ${pnl:.2f}",
            priority=AlertPriority.CRITICAL,
            details=extra
        )

    def naked_position(
        self,
        missing_leg: str,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send naked position warning (CRITICAL)."""
        extra = details or {}

        return self.send_alert(
            alert_type=AlertType.NAKED_POSITION,
            title="Naked Position Detected",
            message=f"RISK: Position has no protection!\n\nMissing: {missing_leg}\n\nEmergency close initiated.",
            priority=AlertPriority.CRITICAL,
            details=extra
        )

    def gap_warning(
        self,
        gap_percent: float,
        previous_close: float,
        current_price: float,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send pre-market gap warning (MEDIUM)."""
        extra = details or {}

        direction = "up" if gap_percent > 0 else "down"
        emoji = "📈" if gap_percent > 0 else "📉"

        return self.send_alert(
            alert_type=AlertType.GAP_WARNING,
            title=f"{emoji} Gap {direction.capitalize()} {abs(gap_percent):.1f}%",
            message=f"Pre-market gap detected.\n\nPrev close: ${previous_close:.2f}\nCurrent: ${current_price:.2f}\nGap: {gap_percent:+.1f}%\n\nEntry filters may block trading.",
            priority=AlertPriority.MEDIUM,
            details=extra
        )

    def vix_threshold(
        self,
        current_vix: float,
        threshold: float,
        action: str,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send VIX threshold alert (MEDIUM)."""
        extra = details or {}

        over_under = "above" if current_vix > threshold else "at"

        return self.send_alert(
            alert_type=AlertType.VIX_THRESHOLD,
            title=f"VIX {over_under.capitalize()} Threshold",
            message=f"VIX currently {over_under} entry threshold.\n\nVIX: {current_vix:.2f}\nThreshold: {threshold:.2f}\n\nAction: {action}",
            priority=AlertPriority.MEDIUM,
            details=extra
        )

    def roll_completed(
        self,
        roll_type: str,
        old_position: str,
        new_position: str,
        cost: float,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send roll completed alert (MEDIUM)."""
        extra = details or {}

        cost_label = "Credit" if cost > 0 else "Debit"

        return self.send_alert(
            alert_type=AlertType.ROLL_COMPLETED,
            title=f"{roll_type} Roll Complete",
            message=f"Successfully rolled position.\n\nClosed: {old_position}\nOpened: {new_position}\n{cost_label}: ${abs(cost):.2f}",
            priority=AlertPriority.MEDIUM,
            details=extra
        )

    def roll_failed(
        self,
        roll_type: str,
        reason: str,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send roll failed alert (HIGH)."""
        extra = details or {}

        return self.send_alert(
            alert_type=AlertType.ROLL_FAILED,
            title=f"{roll_type} Roll Failed",
            message=f"Unable to complete roll.\n\nReason: {reason}\n\nManual intervention may be required.",
            priority=AlertPriority.HIGH,
            details=extra
        )

    def bot_started(self, environment: str, details: Optional[Dict[str, Any]] = None) -> bool:
        """Send bot started notification (LOW)."""
        extra = details or {}
        extra["mode"] = environment

        return self.send_alert(
            alert_type=AlertType.BOT_STARTED,
            title="Bot Started",
            message=f"{self.bot_name} is now running.\n\nMode: {environment.upper()}",
            priority=AlertPriority.LOW,
            details=extra
        )

    def bot_stopped(self, reason: str, details: Optional[Dict[str, Any]] = None) -> bool:
        """Send bot stopped notification (LOW, or HIGH if unexpected)."""
        extra = details or {}

        # Unexpected stops are HIGH priority
        is_unexpected = any(word in reason.lower() for word in ["error", "crash", "exception", "fail"])
        priority = AlertPriority.HIGH if is_unexpected else AlertPriority.LOW
        title = "Bot Stopped Unexpectedly" if is_unexpected else "Bot Stopped"

        return self.send_alert(
            alert_type=AlertType.BOT_STOPPED,
            title=title,
            message=f"{self.bot_name} has stopped.\n\nReason: {reason}",
            priority=priority,
            details=extra
        )

    def daily_summary(
        self,
        trades_count: int,
        total_pnl: float,
        win_rate: float,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send end-of-day summary (LOW) - generic version."""
        extra = details or {}

        pnl_emoji = "📈" if total_pnl >= 0 else "📉"
        pnl_sign = "+" if total_pnl >= 0 else ""

        return self.send_alert(
            alert_type=AlertType.DAILY_SUMMARY,
            title=f"Daily Summary {pnl_emoji}",
            message=f"Today's trading complete.\n\nTrades: {trades_count}\nP&L: {pnl_sign}${total_pnl:.2f}\nWin rate: {win_rate:.0f}%",
            priority=AlertPriority.LOW,
            details=extra
        )

    def daily_summary_delta_neutral(
        self,
        summary: Dict[str, Any]
    ) -> bool:
        """
        Send comprehensive daily summary for Delta Neutral bot (LOW).

        Args:
            summary: Dictionary with daily summary data from log_daily_summary()
        """
        daily_pnl = summary.get("daily_pnl", 0)
        cumulative_pnl = summary.get("cumulative_pnl", 0)
        state = summary.get("state", "Unknown")
        spy_close = summary.get("spy_close", 0)
        vix_avg = summary.get("vix_avg", 0)
        net_theta = summary.get("total_theta", 0)
        roll_count = summary.get("roll_count", 0)
        recenter_count = summary.get("recenter_count", 0)
        rolled_today = summary.get("rolled_today", False)
        recentered_today = summary.get("recentered_today", False)
        dry_run = summary.get("dry_run", False)

        pnl_emoji = "📈" if daily_pnl >= 0 else "📉"
        pnl_sign = "+" if daily_pnl >= 0 else ""
        cum_sign = "+" if cumulative_pnl >= 0 else ""
        mode = "[DRY RUN] " if dry_run else "[LIVE] "

        # Build activity summary
        activities = []
        if rolled_today:
            activities.append("Shorts rolled")
        if recentered_today:
            activities.append("Position recentered")
        activity_str = ", ".join(activities) if activities else "No adjustments"

        message = (
            f"{mode}Delta Neutral - End of Day\n\n"
            f"State: {state}\n"
            f"SPY Close: ${spy_close:.2f}\n"
            f"VIX: {vix_avg:.2f}\n\n"
            f"Daily P&L: {pnl_sign}${daily_pnl:.2f}\n"
            f"Cumulative P&L: {cum_sign}${cumulative_pnl:.2f}\n"
            f"Net Theta: ${net_theta:.2f}/day\n\n"
            f"Today's Activity: {activity_str}\n"
            f"Total Rolls: {roll_count} | Recenters: {recenter_count}"
        )

        return self.send_alert(
            alert_type=AlertType.DAILY_SUMMARY,
            title=f"Delta Neutral Daily {pnl_emoji}",
            message=message,
            priority=AlertPriority.LOW,
            details=summary
        )

    def daily_summary_iron_fly(
        self,
        summary: Dict[str, Any]
    ) -> bool:
        """
        Send comprehensive daily summary for Iron Fly bot (LOW).

        Args:
            summary: Dictionary with daily summary data from log_daily_summary()
        """
        daily_pnl = summary.get("daily_pnl", 0)
        cumulative_pnl = summary.get("cumulative_pnl", 0)
        trades_today = summary.get("trades_today", 0)
        win_rate = summary.get("win_rate", 0)
        premium_collected = summary.get("premium_collected", 0)
        underlying_close = summary.get("underlying_close", 0)
        vix = summary.get("vix", 0)
        dry_run = summary.get("dry_run", False)
        notes = summary.get("notes", "")

        pnl_emoji = "📈" if daily_pnl >= 0 else "📉"
        pnl_sign = "+" if daily_pnl >= 0 else ""
        cum_sign = "+" if cumulative_pnl >= 0 else ""
        mode = "[DRY RUN] " if dry_run else "[LIVE] "

        # Determine trade outcome
        if trades_today == 0:
            outcome = "No trades (filters blocked or outside hours)"
        elif daily_pnl > 0:
            outcome = "Profit target hit"
        elif daily_pnl < 0:
            outcome = "Stop loss triggered"
        else:
            outcome = "Breakeven"

        message = (
            f"{mode}Iron Fly 0DTE - End of Day\n\n"
            f"SPX Close: ${underlying_close:.2f}\n"
            f"VIX: {vix:.2f}\n\n"
            f"Trades Today: {trades_today}\n"
            f"Outcome: {outcome}\n\n"
            f"Daily P&L: {pnl_sign}${daily_pnl:.2f}\n"
            f"Cumulative P&L: {cum_sign}${cumulative_pnl:.2f}\n"
            f"Premium Collected: ${premium_collected:.2f}\n"
            f"Win Rate: {win_rate:.0f}%"
        )

        return self.send_alert(
            alert_type=AlertType.DAILY_SUMMARY,
            title=f"Iron Fly Daily {pnl_emoji}",
            message=message,
            priority=AlertPriority.LOW,
            details=summary
        )

    def daily_summary_ic(
        self,
        summary: Dict[str, Any]
    ) -> bool:
        """
        Send comprehensive daily summary for iron condor bots (LOW).

        Args:
            summary: Dictionary with daily summary data from get_daily_summary()
        """
        total_pnl = summary.get("total_pnl", 0)
        cumulative_pnl = summary.get("cumulative_pnl", 0)
        entries_completed = summary.get("entries_completed", 0)
        entries_failed = summary.get("entries_failed", 0)
        entries_skipped = summary.get("entries_skipped", 0)
        total_credit = summary.get("total_credit", 0)
        call_stops = summary.get("call_stops", 0)
        put_stops = summary.get("put_stops", 0)
        double_stops = summary.get("double_stops", 0)
        spx_close = summary.get("spx_close", 0)
        vix_close = summary.get("vix_close", 0)
        dry_run = summary.get("dry_run", False)
        total_scheduled = summary.get("total_scheduled", 6)

        pnl_emoji = "📈" if total_pnl >= 0 else "📉"
        pnl_sign = "+" if total_pnl >= 0 else ""
        cum_sign = "+" if cumulative_pnl >= 0 else ""
        mode = "[DRY RUN] " if dry_run else "[LIVE] "

        # Calculate win rate (entries without double stops / completed entries)
        total_stops = call_stops + put_stops
        winning_entries = entries_completed - double_stops
        win_rate = (winning_entries / entries_completed * 100) if entries_completed > 0 else 0

        message = (
            f"{mode}{self.bot_name} - End of Day\n\n"
            f"SPX Close: ${spx_close:.2f}\n"
            f"VIX Close: {vix_close:.2f}\n\n"
            f"Entries: {entries_completed}/{total_scheduled} completed"
        )

        if entries_failed > 0:
            message += f" ({entries_failed} failed)"
        if entries_skipped > 0:
            message += f" ({entries_skipped} skipped)"

        # Commission tracking (display only)
        total_commission = summary.get("total_commission", 0)
        net_pnl = summary.get("net_pnl", total_pnl)
        net_sign = "+" if net_pnl >= 0 else ""

        message += (
            f"\nTotal Credit: ${total_credit:.2f}\n"
            f"Call Stops: {call_stops} | Put Stops: {put_stops}\n"
            f"Double Stops: {double_stops}\n\n"
            f"Daily P&L (gross): {pnl_sign}${total_pnl:.2f}\n"
            f"Commission: ${total_commission:.2f}\n"
            f"Daily P&L (net): {net_sign}${net_pnl:.2f}\n\n"
            f"Cumulative P&L: {cum_sign}${cumulative_pnl:.2f}\n"
            f"Win Rate: {win_rate:.0f}%"
        )

        return self.send_alert(
            alert_type=AlertType.DAILY_SUMMARY,
            title=f"{self.bot_name} Daily {pnl_emoji}",
            message=message,
            priority=AlertPriority.LOW,
            details=summary
        )

    def daily_summary_rolling_put_diagonal(
        self,
        summary: Dict[str, Any]
    ) -> bool:
        """
        Send comprehensive daily summary for Rolling Put Diagonal bot (LOW).

        Args:
            summary: Dictionary with daily summary data from log_daily_summary()
        """
        daily_pnl = summary.get("daily_pnl", 0)
        cumulative_pnl = summary.get("cumulative_pnl", 0)
        qqq_close = summary.get("qqq_close", 0)
        ema_9 = summary.get("ema_9", 0)
        macd_histogram = summary.get("macd_histogram", 0)
        cci = summary.get("cci", 0)
        roll_type = summary.get("roll_type", "")
        campaign_number = summary.get("campaign_number", 0)
        entry_conditions = summary.get("entry_conditions_met", "No")
        long_delta = summary.get("long_put_delta", 0)
        dry_run = summary.get("dry_run", False)
        notes = summary.get("notes", "")

        pnl_emoji = "📈" if daily_pnl >= 0 else "📉"
        pnl_sign = "+" if daily_pnl >= 0 else ""
        cum_sign = "+" if cumulative_pnl >= 0 else ""
        mode = "[DRY RUN] " if dry_run else "[LIVE] "

        # Activity description
        if roll_type:
            activity = f"Roll: {roll_type}"
        elif campaign_number > 0:
            activity = f"Campaign #{campaign_number} active"
        else:
            activity = "Waiting for entry"

        message = (
            f"{mode}Rolling Put Diagonal - End of Day\n\n"
            f"QQQ Close: ${qqq_close:.2f}\n"
            f"9 EMA: ${ema_9:.2f}\n"
            f"MACD Hist: {macd_histogram:.4f}\n"
            f"CCI: {cci:.1f}\n\n"
            f"Daily P&L: {pnl_sign}${daily_pnl:.2f}\n"
            f"Cumulative P&L: {cum_sign}${cumulative_pnl:.2f}\n\n"
            f"Activity: {activity}\n"
            f"Entry Conditions: {entry_conditions}\n"
            f"Long Put Delta: {long_delta:.2f}"
        )

        return self.send_alert(
            alert_type=AlertType.DAILY_SUMMARY,
            title=f"Rolling Put Diagonal Daily {pnl_emoji}",
            message=message,
            priority=AlertPriority.LOW,
            details=summary
        )

    # =========================================================================
    # MARKET STATUS ALERTS (Telegram only — none of these are CRITICAL, see _should_send_email)
    # =========================================================================

    def market_opening_soon(
        self,
        minutes_until_open: int,
        current_time: str,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        Send market opening countdown alert (LOW - Telegram only).

        Called at 1h, 30m, 15m before market open.
        """
        extra = details or {}

        if minutes_until_open >= 60:
            time_str = f"{minutes_until_open // 60} hour"
        else:
            time_str = f"{minutes_until_open} min"

        # Check if early close day
        is_early = extra.get("is_early_close", False)
        close_note = "\nNote: Early close today (1:00 PM)" if is_early else ""

        return self.send_alert(
            alert_type=AlertType.MARKET_OPENING_SOON,
            title=f"Market Opens in {time_str}",
            message=f"US markets open at 9:30 AM ET.{close_note}",
            priority=AlertPriority.LOW,
            details=extra
        )

    def market_open(
        self,
        current_time: str,
        vix_level: Optional[float] = None,
        spy_price: Optional[float] = None,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send market open notification (LOW - Telegram only)."""
        extra = details or {}
        if vix_level is not None:
            extra["vix"] = vix_level
        if spy_price is not None:
            extra["spy"] = spy_price

        # Check close time from details
        close_time = extra.get("close_time", "4:00 PM ET")

        return self.send_alert(
            alert_type=AlertType.MARKET_OPEN,
            title="Market Open",
            message=f"US markets are now open.\n\nClose: {close_time}",
            priority=AlertPriority.LOW,
            details=extra
        )

    def market_closed(
        self,
        current_time: str,
        spy_close: Optional[float] = None,
        day_change_pct: Optional[float] = None,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send market closed notification (LOW - Telegram only)."""
        extra = details or {}
        if spy_close is not None:
            extra["spy_close"] = spy_close
        if day_change_pct is not None:
            extra["day_change"] = f"{day_change_pct:+.2f}%"

        # Get next open from details
        next_open = extra.get("next_open", "Tomorrow 9:30 AM ET")
        close_type = extra.get("close_type", "Regular close")

        return self.send_alert(
            alert_type=AlertType.MARKET_CLOSED,
            title="Market Closed",
            message=f"US markets are now closed.\n\n{close_type}\nNext open: {next_open}",
            priority=AlertPriority.LOW,
            details=extra
        )

    def market_holiday(
        self,
        holiday_name: str,
        next_open_date: str,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send market holiday notification (LOW - Telegram only)."""
        extra = details or {}

        return self.send_alert(
            alert_type=AlertType.MARKET_HOLIDAY,
            title=f"Holiday: {holiday_name}",
            message=f"US markets closed today.\n\nNext open: {next_open_date}",
            priority=AlertPriority.LOW,
            details=extra
        )

    def market_early_close(
        self,
        reason: str,
        close_time: str,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """Send early close day warning (LOW - Telegram only)."""
        extra = details or {}

        return self.send_alert(
            alert_type=AlertType.MARKET_EARLY_CLOSE,
            title=f"Early Close: {close_time}",
            message=f"Markets close early today.\n\nClose time: {close_time} ET\nReason: {reason}",
            priority=AlertPriority.LOW,
            details=extra
        )

    def premarket_gap(
        self,
        symbol: str,
        gap_percent: float,
        previous_close: float,
        current_price: float,
        affected_positions: str,
        details: Optional[Dict[str, Any]] = None
    ) -> bool:
        """
        Send big pre-market gap alert (HIGH - Telegram only).

        This is for significant overnight/premarket moves that will affect positions.
        """
        extra = details or {}

        direction = "up" if gap_percent > 0 else "down"
        emoji = "🚀" if gap_percent > 0 else "📉"

        return self.send_alert(
            alert_type=AlertType.PREMARKET_GAP,
            title=f"{emoji} {symbol} Gap {direction.capitalize()} {abs(gap_percent):.1f}%",
            message=f"Large overnight move detected.\n\n{symbol}: ${previous_close:.2f} → ${current_price:.2f}\n\nAffected: {affected_positions}",
            priority=AlertPriority.HIGH,
            details=extra
        )


# Test function
if __name__ == "__main__":
    import sys

    print("=" * 60)
    print("ALERT SERVICE TEST")
    print("=" * 60)

    # Set dry run mode for testing
    os.environ["ALERT_DRY_RUN"] = "true"

    # Create mock config
    test_config = {
        "alerts": {
            "enabled": True,
            "phone_number": "+1234567890",
            "email": "test@example.com"
        }
    }

    alert_service = AlertService(test_config, "IRON_FLY")

    print("\nTesting alert methods...\n")

    # Test various alert types
    alert_service.circuit_breaker(
        reason="5 consecutive API failures",
        consecutive_failures=5,
        details={"last_error": "Connection timeout"}
    )

    alert_service.position_opened(
        position_summary="Iron Fly @ 6020 (wings: 5990/6050)",
        cost_or_credit=-245.50,
        details={"strike": 6020, "wings": [5990, 6050]}
    )

    alert_service.wing_breach(
        breached_wing="lower",
        current_price=5989.50,
        wing_strike=5990.00,
        pnl=-320.00,
        details={"exit_time": "10:45:30"}
    )

    alert_service.profit_target(
        target_amount=75.00,
        actual_pnl=78.50,
        details={"hold_time_minutes": 25}
    )

    alert_service.emergency_exit(
        reason="5% loss threshold exceeded",
        pnl=-523.00,
        details={"threshold_percent": 5.0}
    )

    alert_service.daily_summary(
        trades_count=3,
        total_pnl=125.50,
        win_rate=66.7,
        details={"best_trade": 78.50, "worst_trade": -45.00}
    )

    print("\n" + "=" * 60)
    print("All tests completed!")
    print("=" * 60)
