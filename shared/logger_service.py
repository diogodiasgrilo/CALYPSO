"""
logger_service.py - Logging and Trade Recording Service

This module handles all logging operations including:
- Local file logging using Python's logging module
- Google Sheets integration for trade logging
- Microsoft Excel/SharePoint integration for trade logging

Trade Log Format:
[Timestamp, Action, Strike, Price, Current Delta, Total Profit/Loss]

Author: Trading Bot Developer
Date: 2024
"""

import logging
import json
import math
import os
import smtplib
from datetime import datetime
from typing import Optional, Dict, List, Any
from pathlib import Path
import time

# How many days of rotated bot logs to keep. 7 until 2026-10-01, which was
# shorter than the questions asked of them — see the note at the handler.
# Overridable per host without a code change: a VM that is tight on disk can
# lower it, and a forensic push can raise it, without touching this file.
# Floored at 7 so a malformed value cannot silently shrink retention to zero.
try:
    LOG_RETENTION_DAYS = max(7, int(os.environ.get("CALYPSO_LOG_RETENTION_DAYS", "90")))
except (TypeError, ValueError):
    LOG_RETENTION_DAYS = 90
import threading
from queue import Queue
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

from shared.market_hours import get_us_market_time

# Configure module logger
logger = logging.getLogger(__name__)

def _fmt_risk_dollars(value) -> str:
    """Format a risk figure that may be INFINITE.

    Variant G's undefined-risk naked strangle returns ``inf`` for
    ``max_loss_catastrophic`` — its loss if the stops fail genuinely is
    unbounded. ``f"{inf:.2f}"`` renders the string ``"inf"``, so guard the
    handful of row-builders that format these columns. Sheets writes are
    disabled fleet-wide, so this is belt-and-braces rather than a live path.
    """
    try:
        f = float(value)
    except (TypeError, ValueError):
        return "0.00"
    if math.isinf(f):
        return "UNBOUNDED"
    if math.isnan(f):
        return ""
    return f"{f:.2f}"



class TradeRecord:
    """
    Represents a single trade record for logging.

    Attributes:
        timestamp: When the trade occurred
        action: Type of action (e.g., OPEN_LONG_STRADDLE, RECENTER)
        strike: Strike price(s) involved
        price: Execution price
        delta: Current delta of the position
        pnl: Profit/Loss for this trade or running total
        Additional optional fields for comprehensive tracking
    """

    def __init__(
        self,
        action: str,
        strike: Any,
        price: float,
        delta: float,
        pnl: float,
        timestamp: Optional[datetime] = None,
        currency: str = "USD",
        account_currency: Optional[str] = None,
        exchange_rate: Optional[float] = None,
        converted_pnl: Optional[float] = None,
        # Additional comprehensive tracking fields
        underlying_price: Optional[float] = None,
        vix: Optional[float] = None,
        option_type: Optional[str] = None,  # "Call", "Put", "Straddle", "Strangle"
        expiry_date: Optional[str] = None,
        dte: Optional[int] = None,
        quantity: Optional[int] = None,
        premium_received: Optional[float] = None,
        total_delta: Optional[float] = None,
        realized_pnl: Optional[float] = None,
        unrealized_pnl: Optional[float] = None,
        trade_reason: Optional[str] = None,  # "Entry", "Roll", "ITM Risk", "Fed Filter", etc.
        greeks: Optional[Dict[str, float]] = None,  # "delta", "gamma", "theta", "vega"
        call_credit: Optional[float] = None,  # Per-side credit for call spread
        put_credit: Optional[float] = None,  # Per-side credit for put spread
    ):
        self.timestamp = timestamp or get_us_market_time()
        self.action = action
        self.strike = strike
        self.price = price
        self.delta = delta
        self.pnl = pnl
        self.currency = currency
        self.account_currency = account_currency
        self.exchange_rate = exchange_rate
        self.converted_pnl = converted_pnl
        # Additional fields
        self.underlying_price = underlying_price
        self.vix = vix
        self.option_type = option_type
        self.expiry_date = expiry_date
        self.dte = dte
        self.quantity = quantity
        self.premium_received = premium_received
        self.total_delta = total_delta
        self.realized_pnl = realized_pnl
        self.unrealized_pnl = unrealized_pnl
        self.trade_reason = trade_reason
        self.greeks = greeks or {}
        self.call_credit = call_credit
        self.put_credit = put_credit

    def to_list(self) -> List[Any]:
        """Convert to simplified list format for spreadsheet row.

        Columns: Timestamp, Action, Type, Strike, Expiry, Days to Expiry, SPY Price, VIX,
                 Premium ($), P&L ($), P&L (EUR), Notes, Call Credit ($), Put Credit ($)
        """
        return [
            self.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
            self.action,
            self.option_type or "N/A",
            str(self.strike),
            self.expiry_date or "N/A",
            self.dte if self.dte is not None else "N/A",
            f"{self.underlying_price:.2f}" if self.underlying_price else "N/A",
            f"{self.vix:.2f}" if self.vix else "N/A",
            f"{self.premium_received:.2f}" if self.premium_received is not None else "N/A",
            f"{self.pnl:.2f}",
            f"{self.converted_pnl:.2f}" if self.converted_pnl is not None else "N/A",
            self.trade_reason or "",
            f"{self.call_credit:.2f}" if self.call_credit is not None else "",
            f"{self.put_credit:.2f}" if self.put_credit is not None else "",
        ]

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary format."""
        result = {
            "timestamp": self.timestamp.isoformat(),
            "action": self.action,
            "trade_reason": self.trade_reason,
            "strike": self.strike,
            "price": self.price,
            "delta": self.delta,
            "pnl_usd": self.pnl,
            "currency": self.currency
        }

        # Add all optional fields if available
        if self.underlying_price is not None:
            result["underlying_price"] = self.underlying_price
        if self.vix is not None:
            result["vix"] = self.vix
        if self.option_type:
            result["option_type"] = self.option_type
        if self.expiry_date:
            result["expiry_date"] = self.expiry_date
        if self.dte is not None:
            result["dte"] = self.dte
        if self.quantity is not None:
            result["quantity"] = self.quantity
        if self.premium_received is not None:
            result["premium_received"] = self.premium_received
        if self.total_delta is not None:
            result["total_delta"] = self.total_delta
        if self.realized_pnl is not None:
            result["realized_pnl"] = self.realized_pnl
        if self.unrealized_pnl is not None:
            result["unrealized_pnl"] = self.unrealized_pnl
        if self.greeks:
            result["greeks"] = self.greeks

        # Add conversion fields if available
        if self.exchange_rate:
            result["exchange_rate"] = self.exchange_rate
        if self.converted_pnl is not None:
            result["pnl_eur"] = self.converted_pnl

        return result


class GoogleSheetsLogger:
    """
    Comprehensive Google Sheets integration for delta neutral strategy logging.

    Creates and manages multiple worksheets:
    1. Trades - Every trade execution with full details
    2. Positions - Real-time snapshot of open positions
    3. Daily Summary - Daily performance metrics
    4. Safety Events - Fed filters, ITM warnings, emergency exits
    5. Greeks & Risk - Delta, gamma, theta tracking

    Attributes:
        enabled: Whether Google Sheets logging is enabled
        credentials_file: Path to Google service account credentials
        spreadsheet_name: Name of the spreadsheet to log to
        worksheets: Dictionary of worksheet names to worksheet objects
    """

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize comprehensive Google Sheets logger.

        Args:
            config: Configuration dictionary with Google Sheets settings
        """
        self.config = config.get("google_sheets", {})
        self.enabled = self.config.get("enabled", False)
        # RETIRED 2026-07-18: the Google Sheets WRITE path is decommissioned. The
        # agents (CLIO/HERMES/HOMER) and the dashboard now read
        # data/variant_c/backtesting.db; all variants run google_sheets.enabled=false.
        # Force-disable so the write path can NEVER execute regardless of config —
        # this short-circuits _initialize() below, and every log_* method already
        # guards on self.enabled. Kept as DORMANT code (symmetric with the retained
        # read-side shared/sheets_reader.py). Reversible: delete this override. See
        # docs/GOOGLE_SHEETS.md + memory agents_sheets_to_db_migration.
        if self.enabled:
            logger.info(
                "GoogleSheetsLogger: Sheets WRITE path is RETIRED (2026-07-18) — "
                "ignoring google_sheets.enabled=true; agents + dashboard read the DB."
            )
        self.enabled = False
        self.credentials_file = self.config.get("credentials_file", "config/google_credentials.json")
        self.spreadsheet_name = self.config.get("spreadsheet_name", "Trading_Bot_Log")

        # Strategy type determines column structure
        # "iron_fly" = Iron Fly 0DTE strategy (no theta tracking, different metrics)
        # "delta_neutral" = Delta Neutral strategy (straddle + strangle, theta tracking)
        # "meic" = Multiple Entry Iron Condors (Tammy Chambless strategy)
        # "hydra" = HYDRA (Multi-Entry Iron Condors + Smart Exits)
        self.strategy_type = self.config.get("strategy_type", "delta_neutral")

        # Optional worksheets - only created for specific strategies
        # Opening Range is only needed for Iron Fly 0DTE strategy
        self.include_opening_range = self.config.get("include_opening_range", False)

        self.client = None
        self.spreadsheet = None
        self.worksheets = {}  # Store all worksheets

        # Bot logs buffer for batch writing
        self._log_buffer = []
        self._log_buffer_lock = threading.Lock()
        self._last_log_flush = datetime.now()

        # Position-snapshot write throttle (audit 2026-06-02): the Positions tab
        # was rewritten on every ~10-15s heartbeat across 3 bots sharing ONE GCP
        # project's Sheets write quota → continuous HTTP 429 "write requests per
        # minute" rejections. A snapshot is a "current view"; ~60s freshness is
        # plenty. Configurable via google_sheets.position_snapshot_min_interval_s.
        self._pos_snapshot_min_interval = float(
            self.config.get("position_snapshot_min_interval_s", 60)
        )
        self._last_pos_snapshot_at = float("-inf")   # not 0.0 — monotonic's zero is BOOT
        # Same throttle for the per-heartbeat dashboard writes (performance
        # metrics + account-summary tabs). They were unthrottled and, with three
        # bots sharing one project's write quota, contributed to the 429/timeout
        # noise ("... update skipped due to timeout"). Separate timestamps because
        # the two are called as a pair each heartbeat.
        self._dashboard_write_min_interval = float(
            self.config.get("dashboard_write_min_interval_s", 60)
        )
        self._last_metrics_write_at = float("-inf")   # not 0.0 — monotonic's zero is BOOT
        self._last_summary_write_at = float("-inf")   # not 0.0 — monotonic's zero is BOOT

        if self.enabled:
            self._initialize()

    def _initialize(self) -> bool:
        """
        Initialize connection to Google Sheets and create all worksheets.

        Returns:
            bool: True if initialization successful, False otherwise.
        """
        try:
            import gspread
            from google.oauth2.service_account import Credentials

            # Define the scope for Google Sheets API
            scopes = [
                "https://www.googleapis.com/auth/spreadsheets",
                "https://www.googleapis.com/auth/drive"
            ]

            # Check if running on GCP - load credentials from Secret Manager
            from shared.secret_manager import is_running_on_gcp, get_google_sheets_credentials

            if is_running_on_gcp():
                logger.info("Loading Google Sheets credentials from Secret Manager")
                creds_data = get_google_sheets_credentials()
                if creds_data:
                    credentials = Credentials.from_service_account_info(
                        creds_data,
                        scopes=scopes
                    )
                else:
                    logger.error("Failed to load Google Sheets credentials from Secret Manager")
                    self.enabled = False
                    return False
            else:
                # Load credentials from service account file (local development)
                credentials = Credentials.from_service_account_file(
                    self.credentials_file,
                    scopes=scopes
                )

            # Authorize and create client
            self.client = gspread.authorize(credentials)

            # Run all Google Sheets setup in a thread with timeout protection.
            # If Google Sheets API is degraded during bot restart (mid-day with open
            # positions), startup could hang for minutes before stop monitoring begins.
            STARTUP_TIMEOUT = 30  # seconds - generous but bounded

            setup_error = [None]

            def _run_sheets_setup():
                try:
                    import gspread as _gspread
                    # Open or create spreadsheet
                    try:
                        self.spreadsheet = self.client.open(self.spreadsheet_name)
                        logger.info(f"Opened existing Google spreadsheet: {self.spreadsheet_name}")
                    except _gspread.SpreadsheetNotFound:
                        self.spreadsheet = self.client.create(self.spreadsheet_name)
                        logger.info(f"Created new Google spreadsheet: {self.spreadsheet_name}")

                    # Initialize all worksheets (7 tabs — legacy Google Sheets dashboard, RETIRED 2026-07-18)
                    self._setup_trades_worksheet()
                    self._setup_positions_worksheet()
                    self._setup_daily_summary_worksheet()
                    self._setup_safety_events_worksheet()
                    self._setup_bot_logs_worksheet()
                    self._setup_performance_metrics_worksheet()
                    self._setup_account_summary_worksheet()

                    # Optional: Strategy-specific worksheets
                    tab_count = 7
                    if self.include_opening_range:
                        self._setup_opening_range_worksheet()
                        tab_count = 8
                    elif self.strategy_type == "rolling_put_diagonal":
                        self._setup_campaigns_worksheet()
                        tab_count = 8

                    logger.info(f"All Google Sheets worksheets initialized successfully ({tab_count} tabs)")
                except Exception as e:
                    setup_error[0] = e

            setup_thread = threading.Thread(target=_run_sheets_setup, daemon=True)
            setup_thread.start()
            setup_thread.join(timeout=STARTUP_TIMEOUT)

            if setup_thread.is_alive():
                logger.error(f"Google Sheets initialization timed out after {STARTUP_TIMEOUT}s - continuing without Sheets")
                self.enabled = False
                return False

            if setup_error[0] is not None:
                raise setup_error[0]

            return True

        except ImportError:
            logger.error("gspread library not installed. Run: pip install gspread google-auth")
            self.enabled = False
            return False
        except FileNotFoundError:
            logger.error(f"Google credentials file not found: {self.credentials_file}")
            self.enabled = False
            return False
        except Exception as e:
            logger.error(f"Failed to initialize Google Sheets: {e}")
            self.enabled = False
            return False

    # Timeout for Google Sheets API calls (seconds)
    # Fix #64: Prevent bot freeze when Google Sheets API hangs
    SHEETS_API_TIMEOUT = 10

    def _sheets_call_with_timeout(self, func, *args, timeout: float = None, **kwargs):
        """
        Execute a Google Sheets API call with timeout protection.

        Fix #64: The bot froze for 3+ minutes on Feb 11, 2026 because a Google Sheets
        API call hung indefinitely (503 Service Unavailable). During this time,
        Entry #6's stop loss couldn't trigger, causing delayed execution.

        This wrapper runs the API call in a thread and enforces a timeout.
        If the call takes too long, we log a warning and return None instead
        of blocking the main trading loop.

        Args:
            func: The function to call (e.g., worksheet.append_row)
            *args: Positional arguments to pass to func
            timeout: Timeout in seconds (default: SHEETS_API_TIMEOUT)
            **kwargs: Keyword arguments to pass to func

        Returns:
            The result of func(*args, **kwargs), or None if timeout/error
        """
        if timeout is None:
            timeout = self.SHEETS_API_TIMEOUT

        # L-M1: track whether the LAST call timed out (ambiguous — the daemon
        # thread may still complete the write server-side) vs returned cleanly.
        # The trade-append retry loop reads this to avoid re-appending a row that
        # may have landed (a duplicate that would inflate logged credit/loss).
        self._last_sheets_timed_out = False

        result = [None]
        exception = [None]

        def target():
            try:
                result[0] = func(*args, **kwargs)
            except Exception as e:
                exception[0] = e

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        thread.join(timeout=timeout)

        if thread.is_alive():
            # Thread is still running - timeout occurred
            self._last_sheets_timed_out = True  # L-M1: ambiguous — may still land
            logger.warning(f"SHEETS-TIMEOUT: Google Sheets API call timed out after {timeout}s: {func.__name__ if hasattr(func, '__name__') else str(func)}")
            return None

        if exception[0] is not None:
            logger.warning(f"SHEETS-ERROR: Google Sheets API call failed: {exception[0]}")
            return None

        return result[0]

    def _setup_trades_worksheet(self):
        """Setup the Trades worksheet with essential columns only."""
        try:
            import gspread
            try:
                worksheet = self.spreadsheet.worksheet("Trades")
                # Migration: add per-side credit column headers if missing
                try:
                    headers = self._sheets_call_with_timeout(worksheet.row_values, 1, timeout=10)
                    if headers and "Call Credit ($)" not in headers:
                        next_col = len(headers) + 1
                        self._sheets_call_with_timeout(
                            worksheet.update_cell, 1, next_col, "Call Credit ($)", timeout=10
                        )
                        self._sheets_call_with_timeout(
                            worksheet.update_cell, 1, next_col + 1, "Put Credit ($)", timeout=10
                        )
                        logger.info(f"Migrated Trades worksheet: added Call/Put Credit columns at col {next_col}")
                except Exception as e:
                    logger.warning(f"Failed to migrate Trades headers (non-fatal): {e}")
            except gspread.WorksheetNotFound:
                worksheet = self.spreadsheet.add_worksheet(title="Trades", rows=10000, cols=15)
                # Essential trade headers - "Underlying Price" works for both SPY and SPX
                headers = [
                    "Timestamp", "Action", "Type", "Strike", "Expiry", "Days to Expiry",
                    "Underlying Price", "VIX", "Premium ($)", "P&L ($)", "P&L (EUR)", "Notes",
                    "Call Credit ($)", "Put Credit ($)"
                ]
                worksheet.append_row(headers)
                worksheet.format("A1:N1", {"textFormat": {"bold": True}})
                logger.info("Created Trades worksheet with essential headers")

            self.worksheets["Trades"] = worksheet
        except Exception as e:
            logger.error(f"Failed to setup Trades worksheet: {e}")

    def _setup_positions_worksheet(self):
        """Setup the Positions worksheet with essential columns only."""
        try:
            import gspread
            try:
                worksheet = self.spreadsheet.worksheet("Positions")
            except gspread.WorksheetNotFound:
                if self.strategy_type == "iron_fly":
                    # Iron Fly: No theta tracking, add hold time and distance to wing
                    worksheet = self.spreadsheet.add_worksheet(title="Positions", rows=100, cols=13)
                    headers = [
                        "Last Updated", "Type", "Strike", "Expiry", "Days to Expiry",
                        "Entry Credit", "Current Value", "P&L ($)", "P&L (EUR)",
                        "Hold Time (min)", "Distance to Wing ($)", "Status"
                    ]
                elif self.strategy_type == "rolling_put_diagonal":
                    # Rolling Put Diagonal: Long put protection + short put income
                    worksheet = self.spreadsheet.add_worksheet(title="Positions", rows=100, cols=14)
                    headers = [
                        "Last Updated", "Position Type", "Strike", "Expiry", "Days to Expiry",
                        "Delta", "Entry Price", "Current Price", "P&L ($)", "P&L (EUR)",
                        "Campaign #", "Premium Collected", "Status"
                    ]
                elif self.strategy_type in ("meic", "hydra"):
                    # MEIC/HYDRA: Multiple iron condors with 4 legs each
                    worksheet = self.spreadsheet.add_worksheet(title="Positions", rows=100, cols=17)
                    headers = [
                        "Last Updated", "Entry #", "Leg Type", "Strike", "Expiry",
                        "Entry Credit", "Current Value", "P&L ($)", "P&L (EUR)",
                        # "Stop Debit ($)" = the credit+buffer cost-to-close threshold (a
                        # DOLLAR debit, not a price level). Renamed from "Stop Level" 2026-06-10:
                        # sitting next to the price-level "Strike" column, "Stop Level" read as
                        # a nonsensical price (e.g. 5619.96 vs a 7290 put strike).
                        "Stop Debit ($)", "Distance to Stop ($)", "Stop Triggered",
                        "Side", "Spread Width", "Position ID", "Trend Signal", "Status"
                    ]
                else:
                    # Delta Neutral: Theta tracking for weekly positions
                    worksheet = self.spreadsheet.add_worksheet(title="Positions", rows=100, cols=13)
                    headers = [
                        "Last Updated", "Type", "Strike", "Expiry", "Days to Expiry",
                        "Entry Price", "Current Price", "P&L ($)", "P&L (EUR)",
                        "Theta/Day ($)", "Weekly Theta ($)", "Status"
                    ]
                worksheet.append_row(headers)
                worksheet.format("A1:N1", {"textFormat": {"bold": True}})
                logger.info(f"Created Positions worksheet ({self.strategy_type} format)")

            self.worksheets["Positions"] = worksheet
        except Exception as e:
            logger.error(f"Failed to setup Positions worksheet: {e}")

    def _setup_daily_summary_worksheet(self):
        """Setup the Daily Summary worksheet with essential metrics."""
        try:
            import gspread
            try:
                worksheet = self.spreadsheet.worksheet("Daily Summary")
            except gspread.WorksheetNotFound:
                if self.strategy_type == "iron_fly":
                    # Iron Fly: Premium-based tracking, no theta/roll concepts
                    worksheet = self.spreadsheet.add_worksheet(title="Daily Summary", rows=1000, cols=12)
                    headers = [
                        "Date", "Underlying Close", "VIX", "Premium Collected ($)",
                        "Trades Today", "Win Rate (%)",
                        "Daily P&L ($)", "Daily P&L (EUR)", "Cumulative P&L ($)",
                        "Total Trades", "Winning Trades", "Notes"
                    ]
                elif self.strategy_type == "rolling_put_diagonal":
                    # Rolling Put Diagonal: Daily income via short put rolls
                    worksheet = self.spreadsheet.add_worksheet(title="Daily Summary", rows=1000, cols=14)
                    headers = [
                        "Date", "QQQ Close", "9 EMA", "MACD Histogram", "CCI",
                        "Roll Type", "Short Premium ($)", "Campaign #",
                        "Daily P&L ($)", "Daily P&L (EUR)", "Cumulative P&L ($)",
                        "Long Put Delta", "Entry Conditions Met", "Notes"
                    ]
                elif self.strategy_type == "meic":
                    # MEIC: Multiple entry iron condors - track entries and stops
                    worksheet = self.spreadsheet.add_worksheet(title="Daily Summary", rows=1000, cols=16)
                    headers = [
                        "Date", "SPX Close", "VIX",
                        "Entries Completed", "Entries Skipped", "Total ICs",
                        "Total Credit ($)", "Call Stops", "Put Stops", "Double Stops",
                        "Daily P&L ($)", "Daily P&L (EUR)", "Cumulative P&L ($)",
                        "Win Rate (%)", "Breakeven Days", "Notes"
                    ]
                elif self.strategy_type == "hydra":
                    # HYDRA: MEIC with trend following - full OHLC, P&L breakdown, trend signals
                    # 42 cols total after Phase 2 D-4 (Contracts appended at end)
                    worksheet = self.spreadsheet.add_worksheet(title="Daily Summary", rows=1000, cols=42)
                    headers = [
                        # Market Context (9 cols)
                        "Date", "SPX Open", "SPX Close", "SPX High", "SPX Low",
                        "VIX Open", "VIX Close", "VIX High", "VIX Low",
                        # Bot Activity (7 cols)
                        "Entries Completed", "Entries Skipped",
                        "Full ICs", "One-Sided Entries",
                        "Bullish Signals", "Bearish Signals", "Neutral Signals",
                        # Position Outcomes (4 cols)
                        "Total Credit ($)", "Call Stops", "Put Stops", "Double Stops",
                        # P&L Breakdown (7 cols)
                        "Stop Loss Debits ($)", "Commission ($)", "Expired Credits ($)",
                        "Daily P&L ($)", "Daily P&L (EUR)",
                        "Cumulative P&L ($)", "Cumulative P&L (EUR)",
                        # Performance & Risk (6 cols)
                        "Win Rate (%)",
                        "Capital Deployed ($)", "Return on Capital (%)", "Sortino Ratio",
                        "Max Loss Stops ($)", "Max Loss Catastrophic ($)",
                        # MKT-018 Early Close (2 cols)
                        "Early Close", "Early Close Time",
                        # Other
                        "Notes",
                        # Cumulative ROC metrics (4 cols)
                        "Avg Capital Deployed ($)", "Cumulative ROC (%)",
                        "Avg Daily ROC (%)", "Annualized Return (%)",
                        # MKT-033: Long salvage (1 col)
                        "Long Salvage ($)",
                        # Phase 2 D-4: Contracts per entry for the day (blank / 1
                        # implicit for rows before this column existed)
                        "Contracts",
                    ]
                else:
                    # Delta Neutral: Theta tracking for weekly strategy
                    worksheet = self.spreadsheet.add_worksheet(title="Daily Summary", rows=1000, cols=12)
                    headers = [
                        "Date", "SPY Close", "VIX", "Net Theta ($)",
                        "Est. Theta Earned This Week ($)", "Cumulative Net Theta ($)",
                        "Daily P&L ($)", "Daily P&L (EUR)", "Cumulative P&L ($)",
                        "Rolled Today", "Recentered Today", "Notes"
                    ]
                worksheet.append_row(headers)
                worksheet.format("A1:AJ1", {"textFormat": {"bold": True}})
                logger.info(f"Created Daily Summary worksheet ({self.strategy_type} format, {len(headers)} cols)")

            # Check if existing HYDRA sheet needs new columns appended
            if self.strategy_type == "hydra":
                try:
                    header_row = self._sheets_call_with_timeout(worksheet.row_values, 1)
                    if header_row and len(header_row) < 42:
                        # Build list of missing headers to append. Append-only so
                        # pre-existing rows keep their column layout intact — empty
                        # cells appear under the new column for historical rows.
                        all_expected = [
                            "Avg Capital Deployed ($)", "Cumulative ROC (%)",
                            "Avg Daily ROC (%)", "Annualized Return (%)",
                            "Long Salvage ($)",  # MKT-033
                            "Contracts",  # Phase 2 D-4
                        ]
                        # Only add headers that don't already exist
                        existing_set = set(header_row)
                        new_headers = [h for h in all_expected if h not in existing_set]
                        if new_headers:
                            start_col = len(header_row) + 1
                            for i, h in enumerate(new_headers):
                                self._sheets_call_with_timeout(
                                    worksheet.update_cell, 1, start_col + i, h
                                )
                            target_cols = max(42, len(header_row) + len(new_headers))
                            if worksheet.col_count < target_cols:
                                self._sheets_call_with_timeout(worksheet.resize, cols=target_cols)
                            logger.info(f"Extended Daily Summary headers: added {len(new_headers)} new columns (total now {target_cols})")
                except Exception as e:
                    logger.warning(f"Failed to extend Daily Summary headers: {e}")

            self.worksheets["Daily Summary"] = worksheet
        except Exception as e:
            logger.error(f"Failed to setup Daily Summary worksheet: {e}")

    def _setup_safety_events_worksheet(self):
        """Setup the Safety Events worksheet for rolls, recenters, and emergencies."""
        try:
            import gspread
            try:
                worksheet = self.spreadsheet.worksheet("Safety Events")
            except gspread.WorksheetNotFound:
                worksheet = self.spreadsheet.add_worksheet(title="Safety Events", rows=1000, cols=7)
                # Essential safety/action events - generic column names
                headers = [
                    "Timestamp", "Event", "Underlying Price", "VIX",
                    "Position Details", "Description", "Result"
                ]
                worksheet.append_row(headers)
                worksheet.format("A1:G1", {"textFormat": {"bold": True}})
                logger.info("Created Safety Events worksheet")

            self.worksheets["Safety Events"] = worksheet
        except Exception as e:
            logger.error(f"Failed to setup Safety Events worksheet: {e}")

    def _setup_bot_logs_worksheet(self):
        """Setup the Bot Logs worksheet for live activity stream (Looker dashboard)."""
        try:
            import gspread
            try:
                worksheet = self.spreadsheet.worksheet("Bot Logs")
            except gspread.WorksheetNotFound:
                worksheet = self.spreadsheet.add_worksheet(title="Bot Logs", rows=10000, cols=6)
                # Live bot activity logs - generic column names
                headers = [
                    "Timestamp", "Level", "Component", "Message", "Underlying Price", "VIX"
                ]
                worksheet.append_row(headers)
                worksheet.format("A1:F1", {"textFormat": {"bold": True}})
                logger.info("Created Bot Logs worksheet")

            self.worksheets["Bot Logs"] = worksheet
        except Exception as e:
            logger.error(f"Failed to setup Bot Logs worksheet: {e}")

    def _setup_performance_metrics_worksheet(self):
        """Setup the Performance Metrics worksheet for strategy KPIs (Looker dashboard)."""
        try:
            import gspread
            try:
                worksheet = self.spreadsheet.worksheet("Performance Metrics")
            except gspread.WorksheetNotFound:
                if self.strategy_type == "iron_fly":
                    # Iron Fly: 0DTE metrics - no theta, no rolls, track hold time
                    worksheet = self.spreadsheet.add_worksheet(title="Performance Metrics", rows=1000, cols=18)
                    headers = [
                        # Meta
                        "Timestamp", "Period",
                        # P&L (Total)
                        "Total P&L ($)", "Total P&L (EUR)", "Total P&L (%)",
                        "Realized P&L ($)", "Unrealized P&L ($)",
                        # Premium Tracking (key KPI for iron fly)
                        "Premium Collected ($)", "Cumulative Premium ($)",
                        # Stats
                        "Win Rate (%)", "Max Drawdown ($)", "Max Drawdown (%)",
                        # Counts
                        "Trade Count", "Winning Trades", "Losing Trades",
                        # Time tracking
                        "Avg Hold Time (min)", "Best Trade ($)", "Worst Trade ($)"
                    ]
                elif self.strategy_type == "rolling_put_diagonal":
                    # Rolling Put Diagonal: Campaign-based tracking with daily rolls
                    worksheet = self.spreadsheet.add_worksheet(title="Performance Metrics", rows=1000, cols=20)
                    headers = [
                        # Meta
                        "Timestamp", "Period",
                        # P&L (Total)
                        "Total P&L ($)", "Total P&L (EUR)", "Total P&L (%)",
                        "Realized P&L ($)", "Unrealized P&L ($)",
                        # Premium Tracking (key KPI for RPD)
                        "Total Premium Collected ($)", "Avg Daily Premium ($)",
                        # Campaign Stats
                        "Campaigns Completed", "Avg Campaign P&L ($)", "Best Campaign ($)", "Worst Campaign ($)",
                        # Roll Stats
                        "Total Rolls", "Vertical Rolls", "Horizontal Rolls",
                        # Stats
                        "Win Rate (%)", "Max Drawdown ($)", "Avg Campaign Days"
                    ]
                elif self.strategy_type == "meic":
                    # MEIC: Multiple entry iron condors - track entries, stops, breakeven rate (21 columns)
                    worksheet = self.spreadsheet.add_worksheet(title="Performance Metrics", rows=1000, cols=21)
                    headers = [
                        # Meta
                        "Timestamp", "Period",
                        # P&L (Total)
                        "Total P&L ($)", "Total P&L (EUR)", "Total P&L (%)",
                        "Realized P&L ($)", "Unrealized P&L ($)",
                        # Credit Tracking (key KPI for MEIC)
                        "Total Credit Collected ($)", "Avg Credit per IC ($)",
                        # Entry Stats
                        "Total Entries", "Entries Completed", "Entries Skipped",
                        # Stop Stats (key MEIC metrics)
                        "Call Stops Triggered", "Put Stops Triggered", "Double Stops",
                        # Outcome Stats
                        "Win Rate (%)", "Breakeven Rate (%)", "Loss Rate (%)",
                        # Risk
                        "Max Drawdown ($)", "Max Drawdown (%)", "Avg Daily P&L ($)"
                    ]
                elif self.strategy_type == "hydra":
                    # HYDRA: MEIC with trend following - track trend signals and one-sided entries (32 columns)
                    worksheet = self.spreadsheet.add_worksheet(title="Performance Metrics", rows=1000, cols=32)
                    headers = [
                        # Meta
                        "Timestamp", "Period",
                        # P&L (Total)
                        "Total P&L ($)", "Total P&L (EUR)", "Total P&L (%)",
                        "Realized P&L ($)", "Unrealized P&L ($)",
                        # Credit Tracking
                        "Total Credit Collected ($)", "Avg Credit per IC ($)",
                        # Entry Stats
                        "Total Entries", "Entries Completed", "Entries Skipped",
                        "Full ICs", "One-Sided Entries",
                        # Stop Stats
                        "Call Stops Triggered", "Put Stops Triggered", "Double Stops",
                        # Outcome Stats
                        "Win Rate (%)", "Breakeven Rate (%)", "Loss Rate (%)",
                        # Trend Stats (HYDRA specific)
                        "Trend Overrides", "Credit Gate Skips",
                        # Risk
                        "Max Drawdown ($)", "Max Drawdown (%)", "Avg Daily P&L ($)",
                        # Risk & Return Metrics
                        "Max Loss Stops ($)", "Max Loss Catastrophic ($)",
                        "Capital Deployed ($)", "Return on Capital (%)",
                        # MKT-018 Early Close (2 cols)
                        "Early Close Triggered", "Early Close Time",
                        # MKT-033 Long Salvage
                        "Long Salvage Revenue ($)"
                    ]
                else:
                    # Delta Neutral: Weekly theta strategy - track theta, rolls
                    worksheet = self.spreadsheet.add_worksheet(title="Performance Metrics", rows=1000, cols=22)
                    headers = [
                        # Meta
                        "Timestamp", "Period",
                        # P&L (Total)
                        "Total P&L ($)", "Total P&L (EUR)", "Total P&L (%)",
                        "Realized P&L ($)", "Unrealized P&L ($)",
                        # Theta Tracking (key KPI)
                        "Daily Net Theta ($)", "Est. Theta Earned This Week ($)", "Cumulative Net Theta ($)",
                        # Position P&L
                        "Long Straddle P&L ($)", "Short Strangle P&L ($)", "Premium Collected ($)",
                        # Stats
                        "Win Rate (%)", "Max Drawdown ($)", "Max Drawdown (%)",
                        # Counts
                        "Trade Count", "Roll Count", "Recenter Count",
                        "Days Held", "Days to Expiry"
                    ]
                worksheet.append_row(headers)
                worksheet.format("A1:AE1", {"textFormat": {"bold": True}})
                logger.info(f"Created Performance Metrics worksheet ({self.strategy_type} format, {len(headers)} cols)")

            # Extend existing HYDRA Performance Metrics headers if needed (MKT-033)
            if self.strategy_type == "hydra":
                try:
                    header_row = self._sheets_call_with_timeout(worksheet.row_values, 1)
                    if header_row:
                        existing_set = set(header_row)
                        new_cols = ["Long Salvage Revenue ($)"]
                        missing = [h for h in new_cols if h not in existing_set]
                        if missing:
                            start_col = len(header_row) + 1
                            target_cols = max(32, start_col + len(missing) - 1)
                            if worksheet.col_count < target_cols:
                                self._sheets_call_with_timeout(worksheet.resize, cols=target_cols)
                            for i, h in enumerate(missing):
                                self._sheets_call_with_timeout(
                                    worksheet.update_cell, 1, start_col + i, h
                                )
                            logger.info(f"Extended Performance Metrics headers: appended {missing}")
                except Exception as e:
                    logger.warning(f"Failed to extend Performance Metrics headers: {e}")

            self.worksheets["Performance Metrics"] = worksheet
        except Exception as e:
            logger.error(f"Failed to setup Performance Metrics worksheet: {e}")

    def _setup_account_summary_worksheet(self):
        """Setup the Account Summary worksheet for strategy position snapshot (Looker dashboard)."""
        try:
            import gspread
            try:
                worksheet = self.spreadsheet.worksheet("Account Summary")
            except gspread.WorksheetNotFound:
                if self.strategy_type == "iron_fly":
                    # Iron Fly: Single position snapshot with strikes and P&L
                    worksheet = self.spreadsheet.add_worksheet(title="Account Summary", rows=1000, cols=15)
                    headers = [
                        # Market Data
                        "Timestamp", "Underlying Price", "VIX",
                        # Position Values
                        "Credit Received ($)", "Current Value ($)", "Unrealized P&L ($)",
                        # Strikes
                        "ATM Strike", "Lower Wing", "Upper Wing", "Wing Width",
                        # Position Status
                        "Distance to Wing ($)", "Hold Time (min)",
                        # Meta
                        "Exchange Rate", "Environment"
                    ]
                elif self.strategy_type == "rolling_put_diagonal":
                    # Rolling Put Diagonal: Put diagonal position snapshot
                    worksheet = self.spreadsheet.add_worksheet(title="Account Summary", rows=1000, cols=18)
                    headers = [
                        # Market Data
                        "Timestamp", "QQQ Price", "9 EMA", "MACD Histogram", "CCI",
                        # Long Put (Protection)
                        "Long Put Strike", "Long Put Expiry", "Long Put DTE", "Long Put Delta",
                        # Short Put (Income)
                        "Short Put Strike", "Short Put Expiry", "Short Premium ($)",
                        # Position Status
                        "Campaign #", "Total Premium Collected ($)", "Unrealized P&L ($)",
                        # Meta
                        "State", "Exchange Rate"
                    ]
                elif self.strategy_type == "meic":
                    # MEIC: Multiple Entry Iron Condors snapshot (15 columns)
                    worksheet = self.spreadsheet.add_worksheet(title="Account Summary", rows=1000, cols=15)
                    headers = [
                        # Market Data
                        "Timestamp", "SPX Price", "VIX",
                        # Entry Status
                        "Entries Completed", "Active ICs", "Entries Skipped",
                        # P&L
                        "Total Credit ($)", "Unrealized P&L ($)", "Realized P&L ($)",
                        # Stops
                        "Call Stops", "Put Stops",
                        # Risk
                        "Daily Loss Limit (%)", "Circuit Breaker",
                        # Meta
                        "State", "Environment"
                    ]
                elif self.strategy_type == "hydra":
                    # HYDRA: MEIC with trend following snapshot (20 columns)
                    worksheet = self.spreadsheet.add_worksheet(title="Account Summary", rows=1000, cols=20)
                    headers = [
                        # Market Data
                        "Timestamp", "SPX Price", "VIX",
                        # Entry Status
                        "Entries Completed", "Active ICs", "Entries Skipped",
                        # P&L
                        "Total Credit ($)", "Unrealized P&L ($)", "Realized P&L ($)",
                        # Stops
                        "Call Stops", "Put Stops",
                        # Trend (HYDRA specific)
                        "Current Trend", "EMA 20", "EMA 40",
                        # Risk
                        "Circuit Breaker",
                        # MKT-018 Early Close
                        "Early Close",
                        # MKT-033 Long Salvage
                        "Long Salvage Count", "Long Salvage Revenue ($)",
                        # Meta
                        "State", "Environment"
                    ]
                else:
                    # Delta Neutral: Straddle + Strangle position snapshot
                    worksheet = self.spreadsheet.add_worksheet(title="Account Summary", rows=1000, cols=17)
                    headers = [
                        # Market Data
                        "Timestamp", "SPY Price", "VIX",
                        # Position Values
                        "Long Straddle Value ($)", "Short Strangle Value ($)",
                        # Greeks
                        "Total Delta", "Short Call Delta", "Short Put Delta", "Daily Net Theta ($)",
                        # Strikes
                        "Long Call Strike", "Long Put Strike", "Short Call Strike", "Short Put Strike",
                        # Meta
                        "Exchange Rate", "Environment"
                    ]
                worksheet.append_row(headers)
                worksheet.format("A1:R1", {"textFormat": {"bold": True}})
                logger.info(f"Created Account Summary worksheet ({self.strategy_type} format)")

            # Extend existing HYDRA Account Summary headers if needed (MKT-033)
            if self.strategy_type == "hydra":
                try:
                    header_row = self._sheets_call_with_timeout(worksheet.row_values, 1)
                    if header_row and "Long Salvage Count" not in header_row:
                        # Expected 20-column header order with salvage before State/Environment
                        expected_headers = [
                            "Timestamp", "SPX Price", "VIX",
                            "Entries Completed", "Active ICs", "Entries Skipped",
                            "Total Credit ($)", "Unrealized P&L ($)", "Realized P&L ($)",
                            "Call Stops", "Put Stops",
                            "Current Trend", "EMA 20", "EMA 40",
                            "Circuit Breaker", "Early Close",
                            "Long Salvage Count", "Long Salvage Revenue ($)",
                            "State", "Environment"
                        ]
                        target_cols = len(expected_headers)
                        if worksheet.col_count < target_cols:
                            self._sheets_call_with_timeout(worksheet.resize, cols=target_cols)
                        # Overwrite entire header row with correct ordering
                        for i, h in enumerate(expected_headers):
                            self._sheets_call_with_timeout(
                                worksheet.update_cell, 1, i + 1, h
                            )
                        logger.info("Extended Account Summary headers: added Long Salvage columns (20 cols)")
                except Exception as e:
                    logger.warning(f"Failed to extend Account Summary headers: {e}")

            self.worksheets["Account Summary"] = worksheet
        except Exception as e:
            logger.error(f"Failed to setup Account Summary worksheet: {e}")

    def _setup_opening_range_worksheet(self):
        """Setup the Opening Range worksheet for Iron Fly 0DTE strategy monitoring."""
        try:
            import gspread
            try:
                worksheet = self.spreadsheet.worksheet("Opening Range")
            except gspread.WorksheetNotFound:
                worksheet = self.spreadsheet.add_worksheet(title="Opening Range", rows=1000, cols=18)
                # Headers for opening range tracking (Iron Fly 0DTE)
                headers = [
                    "Date", "Start Time (EST)", "End Time (EST)",
                    "Opening Price", "Range High", "Range Low", "Range Width",
                    "Current Price", "Price in Range",
                    "Opening VIX", "VIX High", "Current VIX", "VIX Spike %",
                    "Expected Move", "Entry Decision", "Reason",
                    "ATM Strike", "Wing Width"
                ]
                worksheet.append_row(headers)
                worksheet.format("A1:R1", {"textFormat": {"bold": True}})
                logger.info("Created Opening Range worksheet (Iron Fly 0DTE)")

            self.worksheets["Opening Range"] = worksheet
        except Exception as e:
            logger.error(f"Failed to setup Opening Range worksheet: {e}")

    def _setup_campaigns_worksheet(self):
        """Setup the Campaigns worksheet for Rolling Put Diagonal strategy campaign tracking."""
        try:
            import gspread
            try:
                worksheet = self.spreadsheet.worksheet("Campaigns")
            except gspread.WorksheetNotFound:
                worksheet = self.spreadsheet.add_worksheet(title="Campaigns", rows=1000, cols=16)
                # Headers for campaign tracking (Rolling Put Diagonal)
                headers = [
                    "Campaign #", "Start Date", "End Date", "Duration (Days)",
                    "Long Put Strike", "Long Put Entry", "Long Put Exit",
                    "Total Rolls", "Vertical Rolls", "Horizontal Rolls",
                    "Total Premium Collected ($)", "Long Put P&L ($)",
                    "Net Campaign P&L ($)", "Net Campaign P&L (EUR)",
                    "Close Reason", "Notes"
                ]
                worksheet.append_row(headers)
                worksheet.format("A1:P1", {"textFormat": {"bold": True}})
                logger.info("Created Campaigns worksheet (Rolling Put Diagonal)")

            self.worksheets["Campaigns"] = worksheet
        except Exception as e:
            logger.error(f"Failed to setup Campaigns worksheet: {e}")

    def log_campaign(self, data: Dict[str, Any]) -> bool:
        """
        Log a completed campaign for Rolling Put Diagonal strategy.

        Called when a campaign ends (long put expires, event risk close, etc.).

        Args:
            data: Dictionary containing campaign data:
                - campaign_number: Campaign identifier
                - start_date: When campaign started
                - end_date: When campaign ended
                - duration_days: Total days in campaign
                - long_put_strike: Strike of the long put
                - long_put_entry: Entry price of long put
                - long_put_exit: Exit price of long put
                - total_rolls: Total number of short put rolls
                - vertical_rolls: Number of vertical (ATM) rolls
                - horizontal_rolls: Number of horizontal (same strike) rolls
                - total_premium: Total premium collected from short puts
                - long_put_pnl: P&L from long put (usually negative)
                - net_pnl: Net campaign P&L (premium + long put P&L)
                - net_pnl_eur: Net P&L in EUR
                - close_reason: Why campaign ended (expiry, FOMC, earnings, etc.)
                - notes: Additional notes

        Returns:
            bool: True if logged successfully, False otherwise
        """
        if not self.enabled or "Campaigns" not in self.worksheets:
            return False

        try:
            row = [
                data.get("campaign_number", ""),
                data.get("start_date", ""),
                data.get("end_date", ""),
                data.get("duration_days", 0),
                data.get("long_put_strike", ""),
                data.get("long_put_entry", ""),
                data.get("long_put_exit", ""),
                data.get("total_rolls", 0),
                data.get("vertical_rolls", 0),
                data.get("horizontal_rolls", 0),
                data.get("total_premium", 0),
                data.get("long_put_pnl", 0),
                data.get("net_pnl", 0),
                data.get("net_pnl_eur", 0),
                data.get("close_reason", ""),
                data.get("notes", "")
            ]
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            result = self._sheets_call_with_timeout(
                self.worksheets["Campaigns"].append_row,
                row
            )
            if result is None:
                logger.warning(f"Campaign log skipped due to timeout: {data.get('campaign_number')}")
                return False
            logger.debug(f"Logged campaign {data.get('campaign_number')} to Google Sheets")
            return True
        except Exception as e:
            logger.error(f"Failed to log campaign to Google Sheets: {e}")
            return False

    def log_opening_range(self, data: Dict[str, Any]) -> bool:
        """
        Log opening range data for Iron Fly 0DTE strategy fact-checking.

        Called when the opening range period completes (10:00 AM EST) to record
        all the metrics used for entry decision.

        Args:
            data: Dictionary containing opening range metrics:
                - date: Trading date (YYYY-MM-DD)
                - start_time: When monitoring started (9:30 AM EST)
                - end_time: When monitoring ended (10:00 AM EST)
                - opening_price: Price at 9:30 AM
                - range_high: Highest price during opening range
                - range_low: Lowest price during opening range
                - range_width: High - Low
                - current_price: Price at 10:00 AM
                - price_in_range: Boolean - is current price within range
                - opening_vix: VIX at 9:30 AM
                - vix_high: Highest VIX during opening range
                - current_vix: VIX at 10:00 AM
                - vix_spike_percent: (vix_high - opening_vix) / opening_vix * 100
                - expected_move: Calculated expected move for wings
                - entry_decision: "ENTER" or "SKIP"
                - reason: Human-readable reason for decision
                - atm_strike: Selected ATM strike (if entering)
                - wing_width: Wing width (if entering)

        Returns:
            bool: True if logged successfully, False otherwise.
        """
        if not self.enabled or "Opening Range" not in self.worksheets:
            return False

        try:
            # Format price position: 0%=low, 50%=mid (ideal), 100%=high, <0/>100 = outside range
            price_pct = data.get('price_position_pct')
            price_pct_str = f"{price_pct:.0f}%" if price_pct is not None else ""

            row = [
                data.get("date", ""),
                data.get("start_time", ""),
                data.get("end_time", ""),
                f"{data.get('opening_price', 0):.2f}" if data.get('opening_price') else "",
                f"{data.get('range_high', 0):.2f}" if data.get('range_high') else "",
                f"{data.get('range_low', 0):.2f}" if data.get('range_low') else "",
                f"{data.get('range_width', 0):.2f}" if data.get('range_width') else "",
                f"{data.get('current_price', 0):.2f}" if data.get('current_price') else "",
                "Yes" if data.get("price_in_range") else "No",
                price_pct_str,  # NEW: Price position within range (0%=low, 50%=mid, 100%=high)
                f"{data.get('opening_vix', 0):.2f}" if data.get('opening_vix') else "",
                f"{data.get('vix_high', 0):.2f}" if data.get('vix_high') else "",
                f"{data.get('current_vix', 0):.2f}" if data.get('current_vix') else "",
                f"{data.get('vix_spike_percent', 0):.2f}%" if data.get('vix_spike_percent') is not None else "",
                f"{data.get('expected_move', 0):.2f}" if data.get('expected_move') else "",
                data.get("entry_decision", ""),
                data.get("reason", ""),
                f"{data.get('atm_strike', 0):.0f}" if data.get('atm_strike') else "",
                f"{data.get('wing_width', 0):.0f}" if data.get('wing_width') else ""
            ]

            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            result = self._sheets_call_with_timeout(
                self.worksheets["Opening Range"].append_row,
                row
            )
            if result is None:
                logger.warning(f"Opening range log skipped due to timeout")
                return False
            logger.debug(f"Opening range logged to Google Sheets: {data.get('entry_decision', 'N/A')}")
            return True
        except Exception as e:
            logger.error(f"Failed to log opening range to Google Sheets: {e}")
            return False

    def update_opening_range(self, data: Dict[str, Any]) -> bool:
        """
        Update opening range row for today (upsert - create if not exists, update if exists).

        Used for real-time monitoring during 9:30-10:00 AM period. Updates a single row
        for today's date instead of appending new rows, keeping the sheet clean.

        Args:
            data: Same dictionary format as log_opening_range()

        Returns:
            bool: True if updated successfully, False otherwise.
        """
        if not self.enabled or "Opening Range" not in self.worksheets:
            return False

        try:
            worksheet = self.worksheets["Opening Range"]
            today_date = data.get("date", "")

            # Format price position: 0%=low, 50%=mid (ideal), 100%=high, <0/>100 = outside range
            price_pct = data.get('price_position_pct')
            price_pct_str = f"{price_pct:.0f}%" if price_pct is not None else ""

            # Build the row data
            row = [
                today_date,
                data.get("start_time", ""),
                data.get("end_time", ""),
                f"{data.get('opening_price', 0):.2f}" if data.get('opening_price') else "",
                f"{data.get('range_high', 0):.2f}" if data.get('range_high') else "",
                f"{data.get('range_low', 0):.2f}" if data.get('range_low') else "",
                f"{data.get('range_width', 0):.2f}" if data.get('range_width') else "",
                f"{data.get('current_price', 0):.2f}" if data.get('current_price') else "",
                "Yes" if data.get("price_in_range") else "No",
                price_pct_str,  # NEW: Price position within range (0%=low, 50%=mid, 100%=high)
                f"{data.get('opening_vix', 0):.2f}" if data.get('opening_vix') else "",
                f"{data.get('vix_high', 0):.2f}" if data.get('vix_high') else "",
                f"{data.get('current_vix', 0):.2f}" if data.get('current_vix') else "",
                f"{data.get('vix_spike_percent', 0):.2f}%" if data.get('vix_spike_percent') is not None else "",
                f"{data.get('expected_move', 0):.2f}" if data.get('expected_move') else "",
                data.get("entry_decision", ""),
                data.get("reason", ""),
                f"{data.get('atm_strike', 0):.0f}" if data.get('atm_strike') else "",
                f"{data.get('wing_width', 0):.0f}" if data.get('wing_width') else ""
            ]

            # Find existing row for today's date (column A)
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            all_values = self._sheets_call_with_timeout(worksheet.get_all_values)
            if all_values is None:
                logger.warning("update_opening_range skipped due to timeout reading existing data")
                return False

            row_num = None
            for i, existing_row in enumerate(all_values):
                if i == 0:  # Skip header
                    continue
                if existing_row and existing_row[0] == today_date:
                    row_num = i + 1  # gspread is 1-indexed
                    break

            if row_num:
                # Update existing row
                col_range = f"A{row_num}:S{row_num}"  # 19 columns (A-S) - added price_position_pct
                result = self._sheets_call_with_timeout(worksheet.update, col_range, [row])
                if result is None:
                    logger.warning(f"Opening range update skipped due to timeout")
                    return False
                logger.debug(f"Opening range updated (row {row_num}): {data.get('entry_decision', 'N/A')}")
            else:
                # Append new row for today
                result = self._sheets_call_with_timeout(worksheet.append_row, row)
                if result is None:
                    logger.warning(f"Opening range append skipped due to timeout")
                    return False
                logger.debug(f"Opening range created: {data.get('entry_decision', 'N/A')}")

            return True
        except Exception as e:
            logger.error(f"Failed to update opening range to Google Sheets: {e}")
            return False

    def log_trade(self, trade: TradeRecord) -> bool:
        """
        Log a trade record to the Trades worksheet.

        Args:
            trade: TradeRecord object to log

        Returns:
            bool: True if logged successfully, False otherwise.
        """
        if not self.enabled or "Trades" not in self.worksheets:
            return False

        try:
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            result = self._sheets_call_with_timeout(
                self.worksheets["Trades"].append_row,
                trade.to_list()
            )
            if result is None:
                logger.warning(f"Trade log skipped due to timeout: {trade.action}")
                return False
            logger.debug(f"Trade logged to Google Sheets: {trade.action}")
            return True
        except Exception as e:
            logger.error(f"Failed to log trade to Google Sheets: {e}")
            return False

    def _normalize_expiry(self, expiry: str) -> str:
        """
        Normalize expiry date to YYYYMMDD format for comparison.

        Handles formats: YYYYMMDD, YYYY-MM-DD, YYYY/MM/DD

        Args:
            expiry: Expiry date string in various formats

        Returns:
            str: Normalized expiry in YYYYMMDD format, or original if parse fails
        """
        if not expiry or expiry == "N/A":
            return ""

        expiry_str = str(expiry).strip()

        # Already in YYYYMMDD format (8 digits)
        if len(expiry_str) == 8 and expiry_str.isdigit():
            return expiry_str

        # Try YYYY-MM-DD format
        if len(expiry_str) == 10 and "-" in expiry_str:
            return expiry_str.replace("-", "")

        # Try YYYY/MM/DD format
        if len(expiry_str) == 10 and "/" in expiry_str:
            return expiry_str.replace("/", "")

        return expiry_str

    def check_position_logged(self, position_type: str, strike: float, expiry: str) -> bool:
        """
        Check if a position has already been logged to Google Sheets.

        Args:
            position_type: Type of position (e.g., "LONG", "SHORT")
            strike: Strike price of the position
            expiry: Expiry date string (any format: YYYYMMDD, YYYY-MM-DD, etc.)

        Returns:
            bool: True if position is already logged, False otherwise
        """
        if not self.enabled or "Trades" not in self.worksheets:
            return False

        try:
            # Get all records from Trades worksheet
            worksheet = self.worksheets["Trades"]
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            records = self._sheets_call_with_timeout(worksheet.get_all_records)
            if records is None:
                logger.warning("is_position_already_logged skipped due to timeout")
                return False  # Assume not logged if we can't read

            # Normalize the expiry we're searching for
            normalized_expiry = self._normalize_expiry(expiry)

            # Look for an OPEN or RECOVERED action for this position
            # position_type can be "LONG" or "SHORT"
            # Action format in sheet: "[RECOVERED] OPEN_LONG_Call" or "OPEN_SHORT_Put"
            search_patterns = [
                f"OPEN_{position_type}",       # Matches "OPEN_LONG_Call", "OPEN_SHORT_Put"
                f"[RECOVERED] OPEN_{position_type}"  # Matches recovered positions
            ]

            for record in records:
                action = record.get("Action", "")
                record_strike = str(record.get("Strike", ""))
                record_expiry = str(record.get("Expiry", ""))

                # Check if this is an open trade for this position type
                if any(pattern in action for pattern in search_patterns):
                    # Check if strike matches (handle formatting differences)
                    try:
                        strike_val = float(record_strike)
                        if abs(strike_val - strike) < 0.01:
                            # Normalize record expiry and compare
                            normalized_record_expiry = self._normalize_expiry(record_expiry)
                            if normalized_expiry == normalized_record_expiry:
                                logger.debug(f"Found existing log for {position_type} @ ${strike} exp {expiry}")
                                return True
                    except (ValueError, TypeError):
                        continue

            return False

        except Exception as e:
            logger.warning(f"Error checking for existing position log: {e}")
            return False

    def check_recovery_logged_today(self) -> bool:
        """
        Check if a position recovery event was already logged today.

        This prevents duplicate POSITION_RECOVERY entries in Safety Events
        when the bot restarts multiple times in the same day.

        Returns:
            bool: True if recovery already logged today, False otherwise
        """
        if not self.enabled or "Safety Events" not in self.worksheets:
            return False

        try:
            worksheet = self.worksheets["Safety Events"]
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            records = self._sheets_call_with_timeout(worksheet.get_all_records)
            if records is None:
                logger.warning("check_recovery_logged_today skipped due to timeout")
                return False  # Assume not logged if we can't read

            today_str = get_us_market_time().strftime("%Y-%m-%d")

            for record in records:
                event_type = record.get("Event", "")
                timestamp = str(record.get("Timestamp", ""))

                # Check if this is a recovery event from today
                if event_type == "POSITION_RECOVERY" and today_str in timestamp:
                    logger.debug(f"Found existing recovery log for today: {timestamp}")
                    return True

            return False

        except Exception as e:
            logger.warning(f"Error checking for existing recovery log: {e}")
            return False

    def log_recovered_position(
        self,
        position_type: str,
        strike: Any,
        expiry: str,
        entry_price: float,
        current_price: float,
        quantity: int,
        option_type: str = None,
        call_strike: float = None,
        put_strike: float = None,
        underlying_price: float = None,
        vix: float = None,
        delta: float = None,
        dte: int = None
    ) -> bool:
        """
        Log a recovered position to Google Sheets.

        This is called when the bot recovers positions on startup.
        It logs the position with a [RECOVERED] prefix.

        Args:
            position_type: Type (e.g., "LONG_STRADDLE", "SHORT_STRANGLE")
            strike: Strike price(s)
            expiry: Expiry date
            entry_price: Entry price of the position
            current_price: Current price
            quantity: Number of contracts
            option_type: "Call", "Put", "Straddle", "Strangle"
            call_strike: For strangles, the call strike
            put_strike: For strangles, the put strike
            underlying_price: Current SPY price
            vix: Current VIX level
            delta: Position delta
            dte: Days to expiration

        Returns:
            bool: True if logged successfully
        """
        if not self.enabled or "Trades" not in self.worksheets:
            return False

        try:
            # Format strike display
            if call_strike and put_strike:
                strike_display = f"C{call_strike}/P{put_strike}"
            else:
                strike_display = str(strike)

            # Calculate DTE if not provided
            if dte is None and expiry:
                try:
                    from datetime import datetime
                    # Parse expiry (format: YYYYMMDD)
                    expiry_date = datetime.strptime(str(expiry), "%Y%m%d")
                    dte = (expiry_date - get_us_market_time().replace(tzinfo=None)).days
                except:
                    dte = None

            # Create trade record for recovery with all available fields
            trade = TradeRecord(
                action=f"[RECOVERED] OPEN_{position_type}",
                strike=strike_display,
                price=entry_price,
                delta=delta or 0.0,
                pnl=0.0,
                option_type=option_type or position_type,
                expiry_date=expiry,
                quantity=quantity,
                trade_reason="Position Recovery",
                underlying_price=underlying_price,
                vix=vix,
                dte=dte,
                total_delta=delta or 0.0,
                realized_pnl=0.0,
                unrealized_pnl=0.0,
                premium_received=entry_price * quantity * 100 if position_type == "SHORT_STRANGLE" else None
            )

            self._sheets_call_with_timeout(self.worksheets["Trades"].append_row, trade.to_list())
            logger.info(f"Logged recovered position to Google Sheets: {position_type} @ {strike_display}")
            return True

        except Exception as e:
            logger.error(f"Failed to log recovered position: {e}")
            return False

    def log_position_snapshot(self, positions: List[Dict[str, Any]], force: bool = False) -> bool:
        """
        Update the Positions worksheet with current position snapshot.

        Supports both delta_neutral and iron_fly strategies with different column structures.

        Args:
            positions: List of position dictionaries
            force: I-M1 — settlement callers pass True to bypass the intraday
                write throttle so the final post-settlement snapshot is never
                silently dropped (the Sheets daily record would otherwise be
                permanently absent for the day).

        Returns:
            bool: True if logged successfully
        """
        if not self.enabled or "Positions" not in self.worksheets:
            return False

        # Throttle (audit 2026-06-02): cap Positions-tab rewrites to ≥ the
        # configured interval to stay under the Sheets per-minute write quota.
        # A skipped snapshot is benign (the next one rewrites the full current
        # state), so return True — not an error.
        import time as _time
        if not force:  # I-M1: settlement bypasses the throttle
            _now = _time.monotonic()
            if _now - self._last_pos_snapshot_at < self._pos_snapshot_min_interval:
                return True
            self._last_pos_snapshot_at = _now

        try:
            # Clear existing data (keep headers)
            worksheet = self.worksheets["Positions"]
            # Only delete for APPEND-based layouts (iron_fly/delta_neutral/etc.).
            # The meic/hydra path below uses resize+update which overwrites AND
            # shrinks the sheet itself, so a delete-to-1-row here is redundant —
            # and was harmful: when the later resize was throttled/failed under
            # 429 pressure, the sheet was left at 1 row and the update/format hit
            # "Range exceeds grid limits. Max rows: 1" (audit 2026-06-02). Skip it.
            if self.strategy_type not in ("meic", "hydra") and worksheet.row_count > 1:
                # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
                self._sheets_call_with_timeout(worksheet.delete_rows, 2, worksheet.row_count)
                # Ignore failures - we'll overwrite anyway

            timestamp = get_us_market_time().strftime("%Y-%m-%d %H:%M:%S")

            if self.strategy_type == "iron_fly":
                # Iron Fly: No theta tracking, add hold time and distance to wing
                # Columns: Last Updated, Type, Strike, Expiry, Days to Expiry,
                #          Entry Credit, Current Value, P&L ($), P&L (EUR),
                #          Hold Time (min), Distance to Wing ($), Status
                for pos in positions:
                    row = [
                        timestamp,
                        pos.get("type", "N/A"),
                        pos.get("strike", "N/A"),
                        pos.get("expiry", "N/A"),
                        pos.get("dte", "N/A"),
                        f"{pos.get('entry_credit', 0) or pos.get('entry_price', 0):.4f}",
                        f"{pos.get('current_value', 0) or pos.get('current_price', 0):.4f}",
                        f"{pos.get('pnl', 0):.2f}",
                        f"{pos.get('pnl_eur', 0):.2f}",
                        f"{pos.get('hold_time', 0):.1f}",
                        f"{pos.get('distance_to_wing', 0):.2f}",
                        pos.get("status", "Active")
                    ]
                    # Fix #64: Use timeout wrapper to prevent freeze
                    self._sheets_call_with_timeout(worksheet.append_row, row)

                # Clear any bold formatting from data rows (row 2 onwards)
                if len(positions) > 0:
                    last_row = worksheet.row_count
                    if last_row > 1:
                        self._sheets_call_with_timeout(worksheet.format, f"A2:L{last_row}", {"textFormat": {"bold": False}})

            elif self.strategy_type == "rolling_put_diagonal":
                # Rolling Put Diagonal: Campaign-based tracking with premium collection
                # Columns: Last Updated, Position Type, Strike, Expiry, Days to Expiry, Delta,
                #          Entry Price, Current Price, P&L ($), P&L (EUR), Campaign #,
                #          Premium Collected, Status
                for pos in positions:
                    row = [
                        timestamp,
                        pos.get("type", "N/A"),
                        pos.get("strike", "N/A"),
                        pos.get("expiry", "N/A"),
                        pos.get("dte", "N/A"),
                        f"{pos.get('delta', 0):.4f}",
                        f"{pos.get('entry_price', 0):.4f}",
                        f"{pos.get('current_price', 0):.4f}",
                        f"{pos.get('pnl', 0):.2f}",
                        f"{pos.get('pnl_eur', pos.get('pnl', 0)):.2f}",  # P&L (EUR)
                        pos.get("campaign_number", "N/A"),
                        f"{pos.get('premium_collected', 0):.2f}",
                        pos.get("status", "Active")
                    ]
                    # Fix #64: Use timeout wrapper to prevent freeze
                    self._sheets_call_with_timeout(worksheet.append_row, row)

                # Clear any bold formatting from data rows (row 2 onwards)
                if len(positions) > 0:
                    last_row = worksheet.row_count
                    if last_row > 1:
                        self._sheets_call_with_timeout(worksheet.format, f"A2:M{last_row}", {"textFormat": {"bold": False}})

            elif self.strategy_type in ("meic", "hydra"):
                # MEIC/HYDRA: Multiple iron condors - one row per side (call/put) per entry
                # Columns: Last Updated, Entry #, Leg Type, Strike, Expiry,
                #          Entry Credit, Current Value, P&L ($), P&L (EUR),
                #          Stop Debit ($), Distance to Stop ($), Stop Triggered,
                #          Side, Spread Width, Position ID, Trend Signal, Status
                all_rows = []
                for pos in positions:
                    row = [
                        timestamp,
                        pos.get("entry_number", ""),
                        pos.get("leg_type", ""),
                        pos.get("strike", ""),
                        pos.get("expiry", ""),
                        f"{pos.get('entry_credit', 0):.2f}",
                        f"{pos.get('current_value', 0):.2f}",
                        f"{pos.get('pnl', 0):.2f}",
                        f"{pos.get('pnl_eur', 0):.2f}",
                        f"{pos.get('stop_level', 0):.2f}",
                        f"{pos.get('distance_to_stop', 0):.2f}",
                        pos.get("stop_triggered", "No"),
                        pos.get("side", ""),
                        pos.get("spread_width", ""),
                        pos.get("position_id", ""),
                        pos.get("trend_signal", ""),
                        pos.get("status", "ACTIVE")
                    ]
                    all_rows.append(row)

                # Batch write all rows at once. Minimize API calls (429-quota
                # fix 2026-06-02): just resize-to-exact + one update. resize
                # both grows AND shrinks to end_row (removing stale rows), so no
                # separate delete is needed; the per-snapshot bold-clear format
                # call was dropped (data rows written via update are not bold) —
                # 2 write calls/snapshot instead of 4.
                #
                # AUD5 C-2: the resize runs UNCONDITIONALLY (outside the
                # all_rows guard) so an empty snapshot — every position expired —
                # shrinks the sheet back to header-only (end_row=1) instead of
                # leaving the prior snapshot's stale rows on display. The update
                # is skipped when there are no data rows to write.
                end_row = 1 + len(all_rows)
                self._sheets_call_with_timeout(
                    worksheet.resize, end_row, 17
                )
                if all_rows:
                    self._sheets_call_with_timeout(
                        worksheet.update, f"A2:Q{end_row}", all_rows
                    )

            else:
                # Delta Neutral: Theta tracking for weekly positions
                # Columns: Last Updated, Type, Strike, Expiry, Days to Expiry, Entry Price, Current Price,
                #          P&L ($), P&L (EUR), Theta/Day ($), Weekly Theta ($), Status
                for pos in positions:
                    # Get theta value from Saxo (always negative from the API)
                    theta = pos.get("theta", 0)
                    position_type = pos.get("type", "").upper()

                    # For SHORT positions: flip the sign to show as positive (we GAIN from decay)
                    # For LONG positions: keep negative (we LOSE from decay)
                    # Multiply by 100 for contract multiplier
                    if "SHORT" in position_type:
                        daily_theta = abs(theta) * 100  # Positive = income
                    else:
                        daily_theta = theta * 100  # Negative = cost

                    # Weekly theta = daily theta × 5 trading days (Friday-to-Friday)
                    weekly_theta = daily_theta * 5

                    row = [
                        timestamp,
                        pos.get("type", "N/A"),
                        pos.get("strike", "N/A"),
                        pos.get("expiry", "N/A"),
                        pos.get("dte", "N/A"),
                        f"{pos.get('entry_price', 0):.4f}",
                        f"{pos.get('current_price', 0):.4f}",
                        f"{pos.get('pnl', 0):.2f}",
                        f"{pos.get('pnl_eur', 0):.2f}",
                        f"{daily_theta:.2f}",
                        f"{weekly_theta:.2f}",
                        pos.get("status", "Active")
                    ]
                    # Fix #64: Use timeout wrapper to prevent freeze
                    self._sheets_call_with_timeout(worksheet.append_row, row)

                # Clear any bold formatting from data rows (row 2 onwards)
                if len(positions) > 0:
                    last_row = worksheet.row_count
                    if last_row > 1:
                        self._sheets_call_with_timeout(worksheet.format, f"A2:L{last_row}", {"textFormat": {"bold": False}})

            logger.debug(f"Updated position snapshot: {len(positions)} positions")
            return True
        except Exception as e:
            logger.error(f"Failed to update position snapshot: {e}")
            return False

    def add_position(self, position: Dict[str, Any]) -> bool:
        """
        Add a single position to the Positions worksheet.

        Called when a new position is opened (straddle or strangle leg).

        Args:
            position: Position dictionary with fields:
                - type: Position type (e.g., "Long Call", "Short Put")
                - strike: Strike price
                - expiry: Expiration date
                - dte: Days to expiration
                - entry_price: Entry price per share
                - current_price: Current price per share
                - theta: Daily theta value
                - pnl: Current P&L
                - pnl_eur: P&L in EUR (optional)

        Returns:
            bool: True if added successfully
        """
        if not self.enabled or "Positions" not in self.worksheets:
            return False

        try:
            worksheet = self.worksheets["Positions"]
            timestamp = get_us_market_time().strftime("%Y-%m-%d %H:%M:%S")

            # Calculate theta display values
            theta = position.get("theta", 0)
            position_type = position.get("type", "").upper()

            # For SHORT positions: show positive theta (we gain from decay)
            # For LONG positions: show negative theta (we lose from decay)
            if "SHORT" in position_type:
                daily_theta = abs(theta) * 100
            else:
                daily_theta = theta * 100

            weekly_theta = daily_theta * 5

            row = [
                timestamp,
                position.get("type", "N/A"),
                position.get("strike", "N/A"),
                position.get("expiry", "N/A"),
                position.get("dte", "N/A"),
                f"{position.get('entry_price', 0):.4f}",
                f"{position.get('current_price', 0):.4f}",
                f"{position.get('pnl', 0):.2f}",
                f"{position.get('pnl_eur', 0):.2f}",
                f"{daily_theta:.2f}",
                f"{weekly_theta:.2f}",
                position.get("status", "Active")
            ]
            self._sheets_call_with_timeout(worksheet.append_row, row)
            logger.debug(f"Added position to Positions sheet: {position.get('type')} @ {position.get('strike')}")
            return True
        except Exception as e:
            logger.error(f"Failed to add position: {e}")
            return False

    def remove_position(self, position_type: str, strike: float) -> bool:
        """
        Remove a position from the Positions worksheet.

        Called when a position is closed.

        Args:
            position_type: Type of position (e.g., "Long Call", "Short Put")
            strike: Strike price of the position

        Returns:
            bool: True if removed successfully
        """
        if not self.enabled or "Positions" not in self.worksheets:
            return False

        try:
            worksheet = self.worksheets["Positions"]
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            records = self._sheets_call_with_timeout(worksheet.get_all_records)
            if records is None:
                logger.warning("remove_position skipped due to timeout")
                return False

            # Find rows to delete (search from bottom to preserve indices)
            rows_to_delete = []
            for i, record in enumerate(records):
                record_type = str(record.get("Type", "")).upper()
                record_strike = record.get("Strike", "")

                # Match position type and strike
                if position_type.upper() in record_type:
                    try:
                        if float(record_strike) == float(strike):
                            rows_to_delete.append(i + 2)  # +2 for header row and 0-indexing
                    except (ValueError, TypeError):
                        pass

            # Delete rows from bottom to top to preserve indices
            # Fix #64: Use timeout wrapper for delete operations too
            for row_num in sorted(rows_to_delete, reverse=True):
                result = self._sheets_call_with_timeout(worksheet.delete_rows, row_num)
                if result is None:
                    logger.warning(f"delete_rows skipped for row {row_num} due to timeout")
                    continue
                logger.debug(f"Removed position row {row_num}: {position_type} @ {strike}")

            if rows_to_delete:
                logger.info(f"Removed {len(rows_to_delete)} position(s) from Positions sheet: {position_type} @ {strike}")
                return True
            else:
                logger.debug(f"No matching position found to remove: {position_type} @ {strike}")
                return False
        except Exception as e:
            logger.error(f"Failed to remove position: {e}")
            return False

    def clear_all_positions(self) -> bool:
        """
        Clear all positions from the Positions worksheet.

        Called when exiting all positions or during cleanup.

        Returns:
            bool: True if cleared successfully
        """
        if not self.enabled or "Positions" not in self.worksheets:
            return False

        try:
            worksheet = self.worksheets["Positions"]
            # Delete all rows except header
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            if worksheet.row_count > 1:
                result = self._sheets_call_with_timeout(worksheet.delete_rows, 2, worksheet.row_count)
                if result is None:
                    logger.warning("clear_all_positions skipped due to timeout")
                    return False
                logger.info("Cleared all positions from Positions sheet")
            return True
        except Exception as e:
            logger.error(f"Failed to clear positions: {e}")
            return False

    def sync_positions_with_saxo(self, saxo_positions: List[Dict[str, Any]]) -> bool:
        """
        Sync the Positions worksheet with actual Saxo positions.

        Clears the sheet and repopulates with current Saxo positions.
        Called on bot startup to ensure consistency.

        Args:
            saxo_positions: List of position dictionaries from Saxo

        Returns:
            bool: True if synced successfully
        """
        if not self.enabled or "Positions" not in self.worksheets:
            return False

        try:
            # Clear existing positions
            self.clear_all_positions()

            # Add current Saxo positions
            if saxo_positions:
                for pos in saxo_positions:
                    self.add_position(pos)
                logger.info(f"Synced Positions sheet with {len(saxo_positions)} Saxo positions")
            else:
                logger.info("Synced Positions sheet - no active positions")

            return True
        except Exception as e:
            logger.error(f"Failed to sync positions with Saxo: {e}")
            return False

    def log_recovered_positions_full(
        self,
        individual_positions: List[Dict[str, Any]],
        underlying_price: float,
        vix: float,
        exchange_rate: float = None
    ) -> bool:
        """
        Log all recovered positions to ALL relevant worksheets.

        This logs:
        1. Each individual option leg to the Trades tab
        2. All positions to the Positions tab (current snapshot)
        3. Initial Greeks snapshot to Greeks & Risk tab
        4. Recovery event to Safety Events tab

        Args:
            individual_positions: List of individual option positions (4 legs typically)
            underlying_price: Current SPY price
            vix: Current VIX level
            exchange_rate: Optional USD/EUR exchange rate

        Returns:
            bool: True if all logging succeeded
        """
        if not self.enabled:
            return False

        success = True
        timestamp = get_us_market_time()

        try:
            # 1. Log each individual position to Trades tab
            for pos in individual_positions:
                # Calculate DTE and format expiry date
                dte = None
                expiry_formatted = pos.get("expiry", "N/A")
                if pos.get("expiry"):
                    expiry_str = str(pos["expiry"])
                    expiry_date = None

                    # Try multiple date formats
                    date_formats = [
                        "%Y%m%d",      # 20260331
                        "%Y-%m-%d",    # 2026-03-31
                        "%Y/%m/%d",    # 2026/03/31
                    ]

                    for fmt in date_formats:
                        try:
                            expiry_date = datetime.strptime(expiry_str[:10], fmt)
                            break
                        except ValueError:
                            continue

                    if expiry_date:
                        dte = (expiry_date - get_us_market_time().replace(tzinfo=None)).days
                        expiry_formatted = expiry_date.strftime("%Y-%m-%d")
                    else:
                        logger.warning(f"Could not parse expiry date: {expiry_str}")

                # Build descriptive action: e.g., "OPEN_LONG_Call" or "OPEN_SHORT_Put"
                position_type = pos.get("position_type", "UNKNOWN")  # LONG or SHORT
                option_type = pos.get("option_type", "Unknown")      # Call or Put
                action = f"[RECOVERED] OPEN_{position_type}_{option_type}"

                # Build full type description: "Long Call", "Short Put", etc.
                full_type = f"{position_type.capitalize()} {option_type}"

                # Calculate premium:
                # - LONG positions: premium PAID (DEBIT) = negative (money out)
                # - SHORT positions: premium RECEIVED (CREDIT) = positive (money in)
                # Formula: entry_price × qty × 100 (options are 100 shares per contract)
                entry_price = pos.get("entry_price", 0)
                current_price = pos.get("current_price", 0)
                quantity = pos.get("quantity", 1)

                base_premium = entry_price * quantity * 100
                if position_type == "LONG":
                    premium = -base_premium  # Debit (money paid out)
                else:
                    premium = base_premium   # Credit (money received)

                # Calculate unrealized P&L:
                # - LONG: profit when option price increases (current - entry)
                # - SHORT: profit when option price decreases (entry - current)
                # Multiply by quantity and 100 (contract multiplier)
                if position_type == "LONG":
                    unrealized_pnl = (current_price - entry_price) * quantity * 100
                else:
                    unrealized_pnl = (entry_price - current_price) * quantity * 100

                # Convert to account currency if exchange rate available
                converted_pnl = unrealized_pnl * exchange_rate if exchange_rate else None

                trade = TradeRecord(
                    action=action,
                    strike=pos.get("strike", 0),
                    price=entry_price,
                    delta=pos.get("delta", 0),
                    pnl=unrealized_pnl,  # Total P&L (at recovery, this is all unrealized)
                    option_type=full_type,  # "Long Call", "Short Put", etc.
                    expiry_date=expiry_formatted,  # YYYY-MM-DD format
                    quantity=None,  # Not needed - each position is on its own line
                    trade_reason="Position Recovery",
                    underlying_price=underlying_price,
                    vix=vix,
                    dte=dte,
                    total_delta=pos.get("delta", 0),
                    realized_pnl=0.0,  # No realized P&L at recovery (positions still open)
                    unrealized_pnl=unrealized_pnl,
                    premium_received=premium,
                    exchange_rate=exchange_rate,
                    converted_pnl=converted_pnl,
                    greeks={
                        "gamma": pos.get("gamma", 0),
                        "theta": pos.get("theta", 0),
                        "vega": pos.get("vega", 0)
                    }
                )

                if "Trades" in self.worksheets:
                    self._sheets_call_with_timeout(self.worksheets["Trades"].append_row, trade.to_list())
                    logger.info(f"Logged individual position to Trades: {position_type} {option_type} @ ${pos.get('strike')}")

            # 2. Update Positions tab with current snapshot
            positions_data = []
            for pos in individual_positions:
                dte = None
                expiry_formatted = pos.get("expiry", "N/A")
                if pos.get("expiry"):
                    try:
                        expiry_date = datetime.strptime(str(pos["expiry"]), "%Y%m%d")
                        dte = (expiry_date - get_us_market_time().replace(tzinfo=None)).days
                        expiry_formatted = expiry_date.strftime("%Y-%m-%d")
                    except:
                        pass

                # Format type as "Long Call", "Short Put", etc.
                position_type = pos.get("position_type", "")
                option_type = pos.get("option_type", "")
                full_type = f"{position_type.capitalize()} {option_type}"

                # Calculate unrealized P&L for Positions tab
                entry_price = pos.get("entry_price", 0)
                current_price = pos.get("current_price", 0)
                quantity = pos.get("quantity", 1)

                if position_type.upper() == "LONG":
                    pos_pnl = (current_price - entry_price) * quantity * 100
                else:
                    pos_pnl = (entry_price - current_price) * quantity * 100

                # Convert to EUR if exchange rate available
                pos_pnl_eur = pos_pnl * exchange_rate if exchange_rate else 0.0

                positions_data.append({
                    "type": full_type,
                    "strike": pos.get("strike", 0),
                    "expiry": expiry_formatted,
                    "dte": dte,
                    "entry_price": entry_price,
                    "current_price": current_price,
                    "delta": pos.get("delta", 0),
                    "gamma": pos.get("gamma", 0),
                    "theta": pos.get("theta", 0),
                    "vega": pos.get("vega", 0),
                    "pnl": pos_pnl,
                    "pnl_eur": pos_pnl_eur,
                    "status": "Recovered"
                })

            self.log_position_snapshot(positions_data)

            # 3. Log recovery event to Safety Events tab (if not already logged today)
            # This prevents duplicate recovery entries when bot restarts multiple times
            # Columns: Timestamp, Event, SPY Price, VIX, New Short Strikes, Premium ($), Description, Result
            if "Safety Events" in self.worksheets:
                # Check if we already logged a recovery event today
                if not self.check_recovery_logged_today():
                    # Find strangle strikes for display
                    short_call_strike = 0
                    short_put_strike = 0
                    for p in individual_positions:
                        if "SHORT" in p.get("position_type", ""):
                            if "CALL" in p.get("option_type", "").upper():
                                short_call_strike = p.get("strike", 0)
                            elif "PUT" in p.get("option_type", "").upper():
                                short_put_strike = p.get("strike", 0)

                    # Format short strikes
                    if short_call_strike and short_put_strike:
                        new_strikes = f"C{short_call_strike}/P{short_put_strike}"
                    else:
                        new_strikes = "N/A"

                    safety_row = [
                        timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                        "POSITION_RECOVERY",
                        f"{underlying_price:.2f}",
                        f"{vix:.2f}",
                        new_strikes,
                        f"Recovered {len(individual_positions)} option positions from Saxo",
                        "SUCCESS"
                    ]
                    self._sheets_call_with_timeout(self.worksheets["Safety Events"].append_row, safety_row)
                    logger.info("Logged recovery event to Safety Events")
                else:
                    logger.info("Recovery event already logged today - skipping Safety Events entry")

            return success

        except Exception as e:
            logger.error(f"Failed to log recovered positions to all sheets: {e}")
            return False

    def log_daily_summary(self, summary: Dict[str, Any]) -> bool:
        """
        Log daily summary to Daily Summary worksheet.

        For Iron Fly strategy:
            Columns: Date, Underlying Close, VIX, Premium Collected ($), Trades Today, Win Rate (%),
                     Daily P&L ($), Daily P&L (EUR), Cumulative P&L ($), Total Trades, Winning Trades, Notes

        For Rolling Put Diagonal strategy:
            Columns: Date, QQQ Close, 9 EMA, MACD Histogram, CCI, Roll Type, Short Premium ($),
                     Campaign #, Daily P&L ($), Daily P&L (EUR), Cumulative P&L ($),
                     Long Put Delta, Entry Conditions Met, Notes

        For Delta Neutral strategy:
            Columns: Date, SPY Close, VIX, Net Theta ($), Est. Theta Earned This Week ($),
                     Cumulative Net Theta ($), Daily P&L ($), Daily P&L (EUR),
                     Cumulative P&L ($), Rolled Today, Recentered Today, Notes

        Args:
            summary: Dictionary with daily metrics

        Returns:
            bool: True if logged successfully
        """
        if not self.enabled or "Daily Summary" not in self.worksheets:
            return False

        try:
            if self.strategy_type == "iron_fly":
                # Iron Fly: Premium-based tracking
                row = [
                    summary.get("date", get_us_market_time().strftime("%Y-%m-%d")),
                    f"{summary.get('underlying_close', summary.get('spy_close', 0)):.2f}",
                    f"{summary.get('vix', 0):.2f}",
                    f"{summary.get('premium_collected', 0):.2f}",
                    str(summary.get('trades_today', 0)),
                    f"{summary.get('win_rate', 0):.1f}",
                    f"{summary.get('daily_pnl', 0):.2f}",
                    f"{summary.get('daily_pnl_eur', 0):.2f}",
                    f"{summary.get('cumulative_pnl', 0):.2f}",
                    str(summary.get('total_trades', 0)),
                    str(summary.get('winning_trades', 0)),
                    summary.get("notes", "")
                ]
                logger.debug(f"Daily summary logged to Google Sheets (Premium: ${summary.get('premium_collected', 0):.2f})")
            elif self.strategy_type == "rolling_put_diagonal":
                # Rolling Put Diagonal: Campaign/roll-based tracking with technical indicators
                row = [
                    summary.get("date", get_us_market_time().strftime("%Y-%m-%d")),
                    f"{summary.get('qqq_close', 0):.2f}",
                    f"{summary.get('ema_9', 0):.2f}",
                    f"{summary.get('macd_histogram', 0):.4f}",
                    f"{summary.get('cci', 0):.2f}",
                    summary.get('roll_type', ''),
                    f"{summary.get('short_premium', 0):.2f}",
                    str(summary.get('campaign_number', 0)),
                    f"{summary.get('daily_pnl', 0):.2f}",
                    f"{summary.get('daily_pnl_eur', 0):.2f}",
                    f"{summary.get('cumulative_pnl', 0):.2f}",
                    f"{summary.get('long_put_delta', 0):.3f}",
                    summary.get('entry_conditions_met', 'No'),
                    summary.get("notes", "")
                ]
                logger.debug(f"Daily summary logged to Google Sheets (Campaign: #{summary.get('campaign_number', 0)})")
            elif self.strategy_type == "meic":
                # MEIC: Multiple entry iron condors - track entries and stops
                # Columns: Date, SPX Close, VIX, Entries Completed, Entries Skipped, Total ICs,
                #          Total Credit ($), Call Stops, Put Stops, Double Stops,
                #          Daily P&L ($), Daily P&L (EUR), Cumulative P&L ($),
                #          Win Rate (%), Breakeven Days, Notes
                entries_completed = summary.get('entries_completed', 0)
                call_stops = summary.get('call_stops', 0)
                put_stops = summary.get('put_stops', 0)
                double_stops = summary.get('double_stops', 0)

                # Calculate win rate: entries that didn't get stopped out on both sides
                # A "win" is an entry where at least one side expired worthless
                total_entries = entries_completed
                if total_entries > 0:
                    # Double stops are full losses, single-side stops are breakeven, no stops are wins
                    wins = total_entries - double_stops - (call_stops + put_stops - 2 * double_stops)
                    win_rate = (wins / total_entries) * 100 if total_entries > 0 else 0
                else:
                    win_rate = 0

                # Breakeven days: days where P&L is within ±$50 of zero
                daily_pnl = summary.get('daily_pnl', summary.get('total_pnl', 0))
                is_breakeven = 1 if abs(daily_pnl) <= 50 else 0

                row = [
                    summary.get("date", get_us_market_time().strftime("%Y-%m-%d")),
                    f"{summary.get('spx_close', summary.get('underlying_close', 0)):.2f}",
                    f"{summary.get('vix_close', summary.get('vix', 0)):.2f}",
                    str(entries_completed),
                    str(summary.get('entries_skipped', 0)),
                    str(total_entries),  # Total ICs = entries completed
                    f"{summary.get('total_credit', 0):.2f}",
                    str(call_stops),
                    str(put_stops),
                    str(double_stops),
                    f"{daily_pnl:.2f}",
                    f"{summary.get('daily_pnl_eur', 0):.2f}",
                    f"{summary.get('cumulative_pnl', 0):.2f}",
                    f"{win_rate:.1f}",
                    str(is_breakeven),
                    summary.get("notes", "")
                ]
                logger.debug(f"MEIC daily summary logged to Google Sheets (Entries: {entries_completed}, P&L: ${daily_pnl:.2f})")
            elif self.strategy_type == "hydra":
                # HYDRA: MEIC with trend following - track trend signals and one-sided entries
                # Columns: Date, SPX Close, VIX, Entries Completed, Entries Skipped,
                #          Full ICs, One-Sided Entries, Total Credit ($),
                #          Call Stops, Put Stops, Double Stops,
                #          Daily P&L ($), Daily P&L (EUR), Cumulative P&L ($),
                #          Win Rate (%),
                #          Bullish Signals, Bearish Signals, Neutral Signals, Notes
                entries_completed = summary.get('entries_completed', 0)
                call_stops = summary.get('call_stops', 0)
                put_stops = summary.get('put_stops', 0)
                double_stops = summary.get('double_stops', 0)

                # HYDRA specific: track full ICs vs one-sided entries
                full_ics = summary.get('full_ics', 0)
                one_sided = summary.get('one_sided_entries', 0)

                # Trend signal counts
                bullish_count = summary.get('bullish_signals', 0)
                bearish_count = summary.get('bearish_signals', 0)
                neutral_count = summary.get('neutral_signals', 0)

                # Calculate win rate
                total_entries = entries_completed
                if total_entries > 0:
                    wins = total_entries - double_stops - (call_stops + put_stops - 2 * double_stops)
                    win_rate = (wins / total_entries) * 100 if total_entries > 0 else 0
                else:
                    win_rate = 0

                daily_pnl = summary.get('daily_pnl', summary.get('total_pnl', 0))

                row = [
                    # Market Context (9 cols)
                    summary.get("date", get_us_market_time().strftime("%Y-%m-%d")),
                    f"{summary.get('spx_open', 0):.2f}",
                    f"{summary.get('spx_close', summary.get('underlying_close', 0)):.2f}",
                    f"{summary.get('spx_high', 0):.2f}",
                    f"{summary.get('spx_low', 0):.2f}",
                    f"{summary.get('vix_open', 0):.2f}",
                    f"{summary.get('vix_close', summary.get('vix', 0)):.2f}",
                    f"{summary.get('vix_high', 0):.2f}",
                    f"{summary.get('vix_low', 0):.2f}",
                    # Bot Activity (7 cols)
                    str(entries_completed),
                    str(summary.get('entries_skipped', 0)),
                    str(full_ics),
                    str(one_sided),
                    str(bullish_count),
                    str(bearish_count),
                    str(neutral_count),
                    # Position Outcomes (4 cols)
                    f"{summary.get('total_credit', 0):.2f}",
                    str(call_stops),
                    str(put_stops),
                    str(double_stops),
                    # P&L Breakdown (7 cols)
                    f"{summary.get('stop_loss_debits', 0):.2f}",
                    f"{summary.get('total_commission', 0):.2f}",
                    f"{summary.get('expired_credits', 0):.2f}",
                    f"{daily_pnl:.2f}",
                    f"{summary.get('daily_pnl_eur', 0):.2f}",
                    f"{summary.get('cumulative_pnl', 0):.2f}",
                    f"{summary.get('cumulative_pnl_eur', 0):.2f}",
                    # Performance & Risk (6 cols)
                    f"{win_rate:.1f}",
                    f"{summary.get('capital_deployed', 0):.2f}",
                    f"{summary.get('return_on_capital', 0):.2f}",
                    # sortino_ratio is Optional since 2026-09-17 (D3): None means
                    # "not enough return history", which must not format as 0.00.
                    (f"{summary['sortino_ratio']:.2f}"
                     if summary.get('sortino_ratio') is not None else ""),
                    f"{summary.get('max_loss_stops', 0):.2f}",
                    _fmt_risk_dollars(summary.get('max_loss_catastrophic', 0)),
                    # MKT-018 Early Close (2 cols)
                    summary.get("early_close", "No"),
                    summary.get("early_close_time", ""),
                    # Other
                    summary.get("notes", ""),
                    # Cumulative ROC metrics (4 cols)
                    f"{summary.get('avg_capital_deployed', 0):.2f}",
                    f"{summary.get('cumulative_roc', 0):.2f}",
                    f"{summary.get('avg_daily_roc', 0):.4f}",
                    f"{summary.get('annualized_return', 0):.1f}",
                    # MKT-033: Long salvage revenue (appended at end to avoid column shift)
                    f"{summary.get('long_salvage_revenue', 0):.2f}",
                    # Phase 2 D-4: Contracts per entry for the day. Null-safe `or 1`
                    # mirrors the Phase 1 recovery pattern so missing / None / 0
                    # fall back to 1 (historically correct for pre-Phase-1 days).
                    str(summary.get("contracts_per_entry") or 1),
                ]
                logger.debug(f"HYDRA daily summary logged to Google Sheets (Entries: {entries_completed}, P&L: ${daily_pnl:.2f}, Contracts: {summary.get('contracts_per_entry') or 1})")
            else:
                # Delta Neutral: Theta-based tracking
                net_theta = summary.get('total_theta', summary.get('net_theta', 0))
                rolled_today = "Yes" if summary.get("rolled_today", False) else "No"
                recentered_today = "Yes" if summary.get("recentered_today", False) else "No"

                row = [
                    summary.get("date", get_us_market_time().strftime("%Y-%m-%d")),
                    f"{summary.get('spy_close', 0):.2f}",
                    f"{summary.get('vix', summary.get('vix_avg', 0)):.2f}",
                    f"{net_theta:.2f}",
                    f"{summary.get('est_theta_earned_this_week', 0):.2f}",
                    f"{summary.get('cumulative_net_theta', 0):.2f}",
                    f"{summary.get('daily_pnl', 0):.2f}",
                    f"{summary.get('daily_pnl_eur', summary.get('pnl_eur', 0)):.2f}",
                    f"{summary.get('cumulative_pnl', 0):.2f}",
                    rolled_today,
                    recentered_today,
                    summary.get("notes", "")
                ]
                logger.debug(f"Daily summary logged to Google Sheets (Net Theta: ${net_theta:.2f})")

            # 06-04: IDEMPOTENT BY DATE. The daily summary can legitimately be
            # (re)written more than once for the same day — a mid-day restart, a
            # multi-pass settlement, or a manual correction. A blind append_row
            # left a SECOND row for the day (the duplicate Jun-2 row). Remove any
            # existing row(s) for this date first, then append the fresh one, so
            # there is exactly one row per day (also self-heals pre-existing dups).
            # Mirrors the DB path, where `date` is the PRIMARY KEY.
            # Fix #64: timeout wrapper to prevent freeze on a Google Sheets API hang.
            ws = self.worksheets["Daily Summary"]
            date_str = str(row[0])
            col_a = self._sheets_call_with_timeout(ws.col_values, 1)
            if col_a:
                # 1-based row indices of existing rows for this date (skip header)
                dup_rows = [i + 1 for i, d in enumerate(col_a) if i > 0 and d == date_str]
                for ridx in reversed(dup_rows):  # delete bottom-up so indices stay valid
                    self._sheets_call_with_timeout(ws.delete_rows, ridx)
            result = self._sheets_call_with_timeout(ws.append_row, row)
            if result is None:
                logger.warning(f"Daily summary log skipped due to timeout")
                return False
            return True
        except Exception as e:
            logger.error(f"Failed to log daily summary: {e}")
            return False

    def get_accumulated_theta_from_daily_summary(self, since_date: str = None) -> Optional[float]:
        """
        Calculate accumulated theta by summing actual daily net theta values from Daily Summary.

        This provides accurate theta tracking instead of estimates (net_theta × days_held).

        Args:
            since_date: Optional date string (YYYY-MM-DD) to start summing from.
                       If None, sums all available data.

        Returns:
            float: Sum of daily net theta values, or None if unable to read data
        """
        if not self.enabled or "Daily Summary" not in self.worksheets:
            return None

        try:
            worksheet = self.worksheets["Daily Summary"]
            # Get all data (Date is column A, Net Theta is column D)
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            all_data = self._sheets_call_with_timeout(worksheet.get_all_values)
            if all_data is None:
                logger.warning("get_accumulated_theta_from_daily_summary skipped due to timeout")
                return None

            if len(all_data) <= 1:  # Only headers or empty
                return None

            # Find column indices from header
            headers = all_data[0]
            date_col = headers.index("Date") if "Date" in headers else 0
            theta_col = headers.index("Net Theta ($)") if "Net Theta ($)" in headers else 3

            accumulated_theta = 0.0
            rows_counted = 0

            for row in all_data[1:]:  # Skip header
                if len(row) <= theta_col:
                    continue

                row_date = row[date_col] if date_col < len(row) else ""
                theta_str = row[theta_col] if theta_col < len(row) else "0"

                # Skip if before since_date
                if since_date and row_date < since_date:
                    continue

                # Parse theta value
                try:
                    theta_value = float(theta_str) if theta_str else 0.0
                    accumulated_theta += theta_value
                    rows_counted += 1
                except (ValueError, TypeError):
                    continue

            logger.debug(f"Accumulated theta from {rows_counted} daily records: ${accumulated_theta:.2f}")
            return accumulated_theta if rows_counted > 0 else None

        except Exception as e:
            logger.error(f"Failed to get accumulated theta from Daily Summary: {e}")
            return None

    def get_daily_summary_count(self, since_date: str = None) -> Optional[int]:
        """
        Count the number of Daily Summary entries since a given date.

        Used to calculate how many trading days have been logged, so we can
        estimate weekend theta (calendar days - trading days logged).

        Args:
            since_date: Optional date string (YYYY-MM-DD) to start counting from.

        Returns:
            int: Number of daily summary entries, or None if unable to read data
        """
        if not self.enabled or "Daily Summary" not in self.worksheets:
            return None

        try:
            worksheet = self.worksheets["Daily Summary"]
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            all_data = self._sheets_call_with_timeout(worksheet.get_all_values)
            if all_data is None:
                logger.warning("get_daily_summary_count skipped due to timeout")
                return None

            if len(all_data) <= 1:  # Only headers or empty
                return None

            # Find date column index from header
            headers = all_data[0]
            date_col = headers.index("Date") if "Date" in headers else 0

            count = 0
            for row in all_data[1:]:  # Skip header
                if len(row) <= date_col:
                    continue

                row_date = row[date_col] if date_col < len(row) else ""

                # Skip if before since_date
                if since_date and row_date < since_date:
                    continue

                count += 1

            return count if count > 0 else None

        except Exception as e:
            logger.error(f"Failed to get daily summary count: {e}")
            return None

    def get_last_daily_summary(self) -> Optional[Dict[str, Any]]:
        """
        Get the most recent Daily Summary row.

        Used to retrieve last known values for weekend/holiday logging,
        where we want to use Friday's values instead of recalculating.

        Returns:
            dict: Last Daily Summary row as a dictionary, or None if unavailable
        """
        if not self.enabled or "Daily Summary" not in self.worksheets:
            return None

        try:
            worksheet = self.worksheets["Daily Summary"]
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            all_data = self._sheets_call_with_timeout(worksheet.get_all_values)
            if all_data is None:
                logger.warning("get_last_daily_summary skipped due to timeout")
                return None

            if len(all_data) <= 1:  # Only headers or empty
                return None

            headers = all_data[0]
            last_row = all_data[-1]  # Get the last row

            result = self._row_to_dict(headers, last_row)

            logger.debug(f"Retrieved last Daily Summary row: date={result.get('Date')}")
            return result

        except Exception as e:
            logger.error(f"Failed to get last Daily Summary: {e}")
            return None

    def get_all_daily_summaries(self) -> Optional[list]:
        """
        Get ALL Daily Summary rows as a list of dictionaries.

        Used by /account Telegram command for lifetime performance aggregation.
        Each row is auto-converted: floats, ints, and strings.

        Returns:
            list: All Daily Summary rows as dicts, or None if unavailable/timeout
        """
        if not self.enabled or "Daily Summary" not in self.worksheets:
            return None

        try:
            worksheet = self.worksheets["Daily Summary"]
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            all_data = self._sheets_call_with_timeout(worksheet.get_all_values)
            if all_data is None:
                logger.warning("get_all_daily_summaries skipped due to timeout")
                return None

            if len(all_data) <= 1:  # Only headers or empty
                return None

            headers = all_data[0]
            results = []
            for row_data in all_data[1:]:
                results.append(self._row_to_dict(headers, row_data))

            logger.debug(f"Retrieved {len(results)} Daily Summary rows")
            return results if results else None

        except Exception as e:
            logger.error(f"Failed to get all daily summaries: {e}")
            return None

    @staticmethod
    def _row_to_dict(headers: list, row: list) -> dict:
        """Convert a Sheets row + headers into a dict with auto-converted numeric values."""
        result = {}
        for i, header in enumerate(headers):
            if i < len(row):
                value = row[i]
                try:
                    if '.' in value:
                        result[header] = float(value)
                    elif value.isdigit() or (value.startswith('-') and value[1:].isdigit()):
                        result[header] = int(value)
                    else:
                        result[header] = value
                except (ValueError, AttributeError):
                    result[header] = value
            else:
                result[header] = None
        return result

    def log_safety_event(self, event: Dict[str, Any]) -> bool:
        """
        Log safety event (Fed filter, ITM risk, emergency exit, roll, recenter).

        Columns: Timestamp, Event, SPY Price, VIX, New Short Strikes, Premium ($), Description, Result

        Args:
            event: Dictionary with safety event details

        Returns:
            bool: True if logged successfully
        """
        if not self.enabled or "Safety Events" not in self.worksheets:
            return False

        try:
            # Format new short strikes if available
            short_call = event.get("short_call_strike")
            short_put = event.get("short_put_strike")
            if short_call and short_put:
                new_strikes = f"C{short_call}/P{short_put}"
            elif short_call:
                new_strikes = f"C{short_call}"
            elif short_put:
                new_strikes = f"P{short_put}"
            else:
                new_strikes = "N/A"

            row = [
                event.get("timestamp", get_us_market_time().strftime("%Y-%m-%d %H:%M:%S")),
                event.get("event_type", "N/A"),
                f"{event.get('spy_price', 0):.2f}",
                f"{event.get('vix', 0):.2f}",
                new_strikes,
                event.get("description", ""),
                event.get("result", "Pending")
            ]
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            result = self._sheets_call_with_timeout(
                self.worksheets["Safety Events"].append_row,
                row
            )
            if result is None:
                logger.warning(f"Safety event log skipped due to timeout: {event.get('event_type')}")
                return False
            logger.info(f"Safety event logged: {event.get('event_type')}")
            return True
        except Exception as e:
            logger.error(f"Failed to log safety event: {e}")
            return False

    def log_bot_activity(
        self,
        level: str,
        component: str,
        message: str,
        spy_price: float = None,
        vix: float = None,
        flush_immediately: bool = False
    ) -> bool:
        """
        Log bot activity to the Bot Logs worksheet for live dashboard.

        Uses buffering to batch writes every 30 seconds or when buffer is full.

        Args:
            level: Log level (INFO, WARNING, ERROR, DEBUG)
            component: Component name (Strategy, SaxoClient, WebSocket, etc.)
            message: Log message
            spy_price: Optional current SPY price
            vix: Optional current VIX value
            flush_immediately: Force immediate write to sheet

        Returns:
            bool: True if logged/buffered successfully
        """
        if not self.enabled or "Bot Logs" not in self.worksheets:
            return False

        try:
            row = [
                get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                level,
                component,
                message[:500],  # Truncate long messages
                f"{spy_price:.2f}" if spy_price else "",
                f"{vix:.2f}" if vix else ""
            ]

            with self._log_buffer_lock:
                self._log_buffer.append(row)

                # Flush if buffer is large enough or enough time has passed
                should_flush = (
                    flush_immediately or
                    len(self._log_buffer) >= 20 or
                    (datetime.now() - self._last_log_flush).total_seconds() > 30
                )

                if should_flush:
                    self._flush_log_buffer()

            return True
        except Exception as e:
            logger.error(f"Failed to buffer bot log: {e}")
            return False

    def _flush_log_buffer(self):
        """Flush the log buffer to Google Sheets (must hold lock)."""
        if not self._log_buffer:
            return

        try:
            worksheet = self.worksheets.get("Bot Logs")
            if worksheet:
                # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
                # Batch append all buffered rows with timeout protection
                rows_written = 0
                for row in self._log_buffer:
                    result = self._sheets_call_with_timeout(worksheet.append_row, row)
                    if result is None:
                        logger.warning(f"Bot log flush skipped remaining {len(self._log_buffer) - rows_written} rows due to timeout")
                        break
                    rows_written += 1
                self._log_buffer.clear()
                self._last_log_flush = datetime.now()
        except Exception as e:
            logger.error(f"Failed to flush log buffer: {e}")

    def log_performance_metrics(
        self,
        period: str,
        metrics: Dict[str, Any],
        exchange_rate: float = None
    ) -> bool:
        """
        Log strategy performance metrics for Looker dashboard.

        Supports both delta_neutral and iron_fly strategies with different column structures.

        Args:
            period: Period label (e.g., "Daily", "Weekly", "Monthly", "All-Time", "End of Day")
            metrics: Dictionary with strategy metrics (varies by strategy_type)
            exchange_rate: Optional USD/EUR exchange rate

        Returns:
            bool: True if logged successfully
        """
        if not self.enabled or "Performance Metrics" not in self.worksheets:
            return False

        # Throttle the high-frequency intraday metrics writes (Sheets write
        # quota — 3 bots share it). EOD / All-Time / Weekly / Monthly / Final
        # periods are the important low-frequency settlement writes and are
        # NEVER throttled. A throttled intraday call returns True (benign —
        # the next one rewrites current state).
        import time as _time
        if not any(k in str(period) for k in ("End", "All", "Weekly", "Monthly", "Final")):
            _now = _time.monotonic()
            if _now - self._last_metrics_write_at < self._dashboard_write_min_interval:
                return True
            self._last_metrics_write_at = _now

        try:
            # Calculate EUR values if exchange rate provided
            total_pnl = metrics.get("total_pnl", 0)
            total_pnl_eur = total_pnl * exchange_rate if exchange_rate else 0

            # Use pre-calculated pnl_percent if provided, otherwise calculate from starting_capital
            # Value is decimal for Google Sheets percentage format (0.0404 = 4.04%)
            total_pnl_pct = metrics.get("pnl_percent", 0)
            if total_pnl_pct == 0:
                starting_capital = metrics.get("starting_capital", 0)
                total_pnl_pct = (total_pnl / starting_capital) if starting_capital else 0

            worksheet = self.worksheets["Performance Metrics"]

            if self.strategy_type == "iron_fly":
                # Iron Fly: 0DTE metrics - no theta, no rolls, track hold time
                # Columns: Timestamp, Period, Total P&L ($), Total P&L (EUR), Total P&L (%),
                #          Realized P&L ($), Unrealized P&L ($), Premium Collected ($), Cumulative Premium ($),
                #          Win Rate (%), Max Drawdown ($), Max Drawdown (%),
                #          Trade Count, Winning Trades, Losing Trades,
                #          Avg Hold Time (min), Best Trade ($), Worst Trade ($)
                row = [
                    # Meta
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    period,
                    # P&L (Total)
                    f"{total_pnl:.2f}",
                    f"{total_pnl_eur:.2f}",
                    f"{total_pnl_pct:.4f}",
                    f"{metrics.get('realized_pnl', 0):.2f}",
                    f"{metrics.get('unrealized_pnl', 0):.2f}",
                    # Premium Tracking
                    f"{metrics.get('premium_collected', 0):.2f}",
                    f"{metrics.get('cumulative_premium', 0):.2f}",
                    # Stats
                    f"{metrics.get('win_rate', 0):.4f}",
                    f"{metrics.get('max_drawdown', 0):.2f}",
                    f"{metrics.get('max_drawdown_pct', 0):.4f}",
                    # Counts
                    metrics.get("trade_count", 0),
                    metrics.get("winning_trades", 0),
                    metrics.get("losing_trades", 0),
                    # Time tracking
                    f"{metrics.get('avg_hold_time', 0):.1f}",
                    f"{metrics.get('best_trade', 0):.2f}",
                    f"{metrics.get('worst_trade', 0):.2f}"
                ]
                col_range = "A2:R2"  # 18 columns
            elif self.strategy_type == "rolling_put_diagonal":
                # Rolling Put Diagonal: Campaign-based tracking with daily rolls
                # Columns: Timestamp, Period, Total P&L ($), Total P&L (EUR), Total P&L (%),
                #          Realized P&L ($), Unrealized P&L ($), Total Premium Collected ($), Avg Daily Premium ($),
                #          Campaigns Completed, Avg Campaign P&L ($), Best Campaign ($), Worst Campaign ($),
                #          Total Rolls, Vertical Rolls, Horizontal Rolls,
                #          Win Rate (%), Max Drawdown ($), Avg Campaign Days
                row = [
                    # Meta
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    period,
                    # P&L (Total)
                    f"{total_pnl:.2f}",
                    f"{total_pnl_eur:.2f}",
                    f"{total_pnl_pct:.4f}",
                    f"{metrics.get('realized_pnl', 0):.2f}",
                    f"{metrics.get('unrealized_pnl', 0):.2f}",
                    # Premium Tracking
                    f"{metrics.get('total_premium_collected', 0):.2f}",
                    f"{metrics.get('avg_daily_premium', 0):.2f}",
                    # Campaign Stats
                    metrics.get("campaigns_completed", 0),
                    f"{metrics.get('avg_campaign_pnl', 0):.2f}",
                    f"{metrics.get('best_campaign', 0):.2f}",
                    f"{metrics.get('worst_campaign', 0):.2f}",
                    # Roll Stats
                    metrics.get("total_rolls", 0),
                    metrics.get("vertical_rolls", 0),
                    metrics.get("horizontal_rolls", 0),
                    # Stats
                    f"{metrics.get('win_rate', 0):.4f}",
                    f"{metrics.get('max_drawdown', 0):.2f}",
                    metrics.get("avg_campaign_days", 0)
                ]
                col_range = "A2:T2"  # 20 columns
            elif self.strategy_type == "meic":
                # MEIC: Multiple entry iron condors - track entries, stops, breakeven rate
                # Columns: Timestamp, Period, Total P&L ($), Total P&L (EUR), Total P&L (%),
                #          Realized P&L ($), Unrealized P&L ($), Total Credit Collected ($), Avg Credit per IC ($),
                #          Total Entries, Entries Completed, Entries Skipped,
                #          Call Stops Triggered, Put Stops Triggered, Double Stops,
                #          Win Rate (%), Breakeven Rate (%), Loss Rate (%),
                #          Max Drawdown ($), Max Drawdown (%), Avg Daily P&L ($)
                row = [
                    # Meta
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    period,
                    # P&L (Total)
                    f"{total_pnl:.2f}",
                    f"{total_pnl_eur:.2f}",
                    f"{total_pnl_pct:.4f}",
                    f"{metrics.get('realized_pnl', 0):.2f}",
                    f"{metrics.get('unrealized_pnl', 0):.2f}",
                    # Credit Tracking
                    f"{metrics.get('total_credit', 0):.2f}",
                    f"{metrics.get('avg_credit_per_ic', 0):.2f}",
                    # Entry Stats
                    metrics.get("total_entries", 0),
                    metrics.get("entries_completed", 0),
                    metrics.get("entries_skipped", 0),
                    # Stop Stats
                    metrics.get("call_stops", 0),
                    metrics.get("put_stops", 0),
                    metrics.get("double_stops", 0),
                    # Outcome Rates
                    f"{metrics.get('win_rate', 0):.2f}",
                    f"{metrics.get('breakeven_rate', 0):.2f}",
                    f"{metrics.get('loss_rate', 0):.2f}",
                    # Risk
                    f"{metrics.get('max_drawdown', 0):.2f}",
                    f"{metrics.get('max_drawdown_pct', 0):.4f}",
                    f"{metrics.get('avg_daily_pnl', 0):.2f}"
                ]
                col_range = "A2:U2"  # 21 columns
            elif self.strategy_type == "hydra":
                # HYDRA: MEIC with trend following - track entries, stops, trend overrides
                # Columns: Timestamp, Period, Total P&L ($), Total P&L (EUR), Total P&L (%),
                #          Realized P&L ($), Unrealized P&L ($), Total Credit ($), Avg Credit per IC ($),
                #          Total Entries, Entries Completed, Entries Skipped,
                #          Full ICs, One-Sided Entries,
                #          Call Stops, Put Stops, Double Stops,
                #          Win Rate (%), Breakeven Rate (%), Loss Rate (%),
                #          Trend Overrides, Credit Gate Skips,
                #          Max Drawdown ($), Max Drawdown (%), Avg Daily P&L ($),
                #          Max Loss Stops ($), Max Loss Catastrophic ($),
                #          Capital Deployed ($), Return on Capital (%),
                #          Early Close Triggered, Early Close Time
                row = [
                    # Meta
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    period,
                    # P&L (Total)
                    f"{total_pnl:.2f}",
                    f"{total_pnl_eur:.2f}",
                    f"{total_pnl_pct:.4f}",
                    f"{metrics.get('realized_pnl', 0):.2f}",
                    f"{metrics.get('unrealized_pnl', 0):.2f}",
                    # Credit Tracking
                    f"{metrics.get('total_credit', 0):.2f}",
                    f"{metrics.get('avg_credit_per_ic', 0):.2f}",
                    # Entry Stats
                    metrics.get("total_entries", 0),
                    metrics.get("entries_completed", 0),
                    metrics.get("entries_skipped", 0),
                    metrics.get("full_ics", 0),
                    metrics.get("one_sided_entries", 0),
                    # Stop Stats
                    metrics.get("call_stops", 0),
                    metrics.get("put_stops", 0),
                    metrics.get("double_stops", 0),
                    # Outcome Rates
                    f"{metrics.get('win_rate', 0):.2f}",
                    f"{metrics.get('breakeven_rate', 0):.2f}",
                    f"{metrics.get('loss_rate', 0):.2f}",
                    # Trend Stats (HYDRA specific)
                    metrics.get("trend_overrides", 0),
                    metrics.get("credit_gate_skips", 0),
                    # Risk
                    f"{metrics.get('max_drawdown', 0):.2f}",
                    f"{metrics.get('max_drawdown_pct', 0):.4f}",
                    f"{metrics.get('avg_daily_pnl', 0):.2f}",
                    # Risk & Return Metrics
                    f"{metrics.get('max_loss_stops', 0):.2f}",
                    _fmt_risk_dollars(metrics.get('max_loss_catastrophic', 0)),
                    f"{metrics.get('capital_deployed', 0):.2f}",
                    f"{metrics.get('return_on_capital', 0):.2f}",
                    # MKT-018 Early Close (2 cols)
                    "Yes" if metrics.get("early_close_triggered", False) else "No",
                    metrics.get("early_close_time", ""),
                    # MKT-033 Long Salvage
                    f"{metrics.get('long_salvage_revenue', 0):.2f}"
                ]
                col_range = "A2:AF2"  # 32 columns
            else:
                # Delta Neutral: Weekly theta strategy - track theta, rolls
                row = [
                    # Meta
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    period,
                    # P&L (Total)
                    f"{total_pnl:.2f}",
                    f"{total_pnl_eur:.2f}",
                    f"{total_pnl_pct:.4f}",
                    f"{metrics.get('realized_pnl', 0):.2f}",
                    f"{metrics.get('unrealized_pnl', 0):.2f}",
                    # Theta Tracking (key KPI)
                    f"{metrics.get('daily_net_theta', 0) or metrics.get('net_theta', 0):.2f}",
                    f"{metrics.get('estimated_theta_earned', 0):.2f}",
                    f"{metrics.get('cumulative_net_theta', 0):.2f}",
                    # Position P&L
                    f"{metrics.get('long_straddle_pnl', 0):.2f}",
                    f"{metrics.get('short_strangle_pnl', 0):.2f}",
                    f"{metrics.get('premium_collected', 0):.2f}",
                    # Stats
                    f"{metrics.get('win_rate', 0):.4f}",
                    f"{metrics.get('max_drawdown', 0):.2f}",
                    f"{metrics.get('max_drawdown_pct', 0):.4f}",
                    # Counts
                    metrics.get("trade_count", 0),
                    metrics.get("roll_count", 0),
                    metrics.get("recenter_count", 0),
                    metrics.get("days_held", 0),
                    metrics.get("days_to_expiry", 0)
                ]
                col_range = "A2:U2"  # 21 columns

            # Update row 2 (single row for current snapshot) instead of appending
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            if worksheet.row_count < 2:
                result = self._sheets_call_with_timeout(worksheet.append_row, row)
            else:
                result = self._sheets_call_with_timeout(worksheet.update, col_range, [row])

            if result is None:
                logger.warning(f"Performance metrics update skipped due to timeout/error")
                return False

            logger.debug(f"Strategy performance metrics updated for period: {period}")
            return True
        except Exception as e:
            logger.error(f"Failed to log performance metrics: {e}")
            return False

    def log_account_summary(
        self,
        strategy_data: Dict[str, Any],
        exchange_rate: float = None,
        environment: str = "LIVE",
        force: bool = False,
    ) -> bool:
        """
        Log strategy account summary for Looker dashboard.

        Supports both delta_neutral and iron_fly strategies with different column structures.

        Args:
            strategy_data: Strategy-specific data (varies by strategy_type)
            exchange_rate: Optional USD/EUR exchange rate
            environment: Trading environment (LIVE/SIM)
            force: I-M1 — settlement callers pass True to bypass the intraday
                write throttle so the final settled-state snapshot is never
                silently dropped.

        Returns:
            bool: True if logged successfully
        """
        if not self.enabled or "Account Summary" not in self.worksheets:
            return False

        # Throttle the high-frequency account-summary snapshot (Sheets write
        # quota). It's a current-state snapshot, so ~60s freshness is plenty and
        # the last write before EOD still reflects final state. Returns True when
        # throttled (benign — next snapshot rewrites current state).
        import time as _time
        if not force:  # I-M1: settlement bypasses the throttle
            _now = _time.monotonic()
            if _now - self._last_summary_write_at < self._dashboard_write_min_interval:
                return True
            self._last_summary_write_at = _now

        try:
            worksheet = self.worksheets["Account Summary"]

            if self.strategy_type == "iron_fly":
                # Iron Fly: Single position snapshot with strikes and P&L
                # Columns: Timestamp, Underlying Price, VIX, Credit Received ($), Current Value ($),
                #          Unrealized P&L ($), ATM Strike, Lower Wing, Upper Wing, Wing Width,
                #          Distance to Wing ($), Hold Time (min), Exchange Rate, Environment
                underlying_price = strategy_data.get("underlying_price", 0) or strategy_data.get("spy_price", 0)
                vix = strategy_data.get("vix", 0)
                credit_received = strategy_data.get("credit_received", 0)
                current_value = strategy_data.get("current_value", 0)
                unrealized_pnl = strategy_data.get("unrealized_pnl", 0)
                atm_strike = strategy_data.get("atm_strike", 0) or strategy_data.get("short_call_strike", 0)
                lower_wing = strategy_data.get("lower_wing", 0) or strategy_data.get("long_put_strike", 0)
                upper_wing = strategy_data.get("upper_wing", 0) or strategy_data.get("long_call_strike", 0)
                wing_width = strategy_data.get("wing_width", 0)
                distance_to_wing = strategy_data.get("distance_to_wing", 0)
                hold_time = strategy_data.get("hold_time", 0)

                row = [
                    # Market Data
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    f"{underlying_price:.2f}",
                    f"{vix:.2f}" if vix else "N/A",
                    # Position Values
                    f"{credit_received:.2f}",
                    f"{current_value:.2f}",
                    f"{unrealized_pnl:.2f}",
                    # Strikes
                    f"{atm_strike:.0f}" if atm_strike else "N/A",
                    f"{lower_wing:.0f}" if lower_wing else "N/A",
                    f"{upper_wing:.0f}" if upper_wing else "N/A",
                    f"{wing_width:.0f}" if wing_width else "N/A",
                    # Position Status
                    f"{distance_to_wing:.2f}" if distance_to_wing else "N/A",
                    f"{hold_time:.1f}" if hold_time else "0",
                    # Meta
                    f"{exchange_rate:.6f}" if exchange_rate else "N/A",
                    environment
                ]
                col_range = "A2:N2"  # 14 columns
            elif self.strategy_type == "rolling_put_diagonal":
                # Rolling Put Diagonal: Put diagonal position snapshot with technical indicators
                # Columns: Timestamp, QQQ Price, 9 EMA, MACD Histogram, CCI,
                #          Long Put Strike, Long Put Expiry, Long Put DTE, Long Put Delta,
                #          Short Put Strike, Short Put Expiry, Short Premium ($),
                #          Campaign #, Total Premium Collected ($), Unrealized P&L ($),
                #          State, Exchange Rate
                qqq_price = strategy_data.get("qqq_price", 0)
                ema_9 = strategy_data.get("ema_9", 0)
                macd = strategy_data.get("macd_histogram", 0)
                cci = strategy_data.get("cci", 0)
                long_put_strike = strategy_data.get("long_put_strike", 0)
                long_put_expiry = strategy_data.get("long_put_expiry", "")
                long_put_dte = strategy_data.get("long_put_dte", 0)
                long_put_delta = strategy_data.get("long_put_delta", 0)
                short_put_strike = strategy_data.get("short_put_strike", 0)
                short_put_expiry = strategy_data.get("short_put_expiry", "")
                short_premium = strategy_data.get("short_premium", 0)
                campaign_number = strategy_data.get("campaign_number", 0)
                total_premium = strategy_data.get("total_premium_collected", 0)
                unrealized_pnl = strategy_data.get("unrealized_pnl", 0)
                state = strategy_data.get("state", "Unknown")

                row = [
                    # Market Data + Indicators
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    f"{qqq_price:.2f}",
                    f"{ema_9:.2f}" if ema_9 else "N/A",
                    f"{macd:.4f}" if macd else "N/A",
                    f"{cci:.2f}" if cci else "N/A",
                    # Long Put (Protection)
                    f"{long_put_strike:.0f}" if long_put_strike else "N/A",
                    long_put_expiry[:10] if long_put_expiry else "N/A",
                    str(long_put_dte) if long_put_dte else "N/A",
                    f"{long_put_delta:.3f}" if long_put_delta else "N/A",
                    # Short Put (Income)
                    f"{short_put_strike:.0f}" if short_put_strike else "N/A",
                    short_put_expiry[:10] if short_put_expiry else "N/A",
                    f"{short_premium:.2f}",
                    # Position Status
                    str(campaign_number) if campaign_number else "0",
                    f"{total_premium:.2f}",
                    f"{unrealized_pnl:.2f}",
                    # Meta
                    state,
                    f"{exchange_rate:.6f}" if exchange_rate else "N/A"
                ]
                col_range = "A2:Q2"  # 17 columns
            elif self.strategy_type == "meic":
                # MEIC: Multiple Entry Iron Condors snapshot
                # Columns: Timestamp, SPX Price, VIX, Entries Completed, Active ICs, Entries Skipped,
                #          Total Credit ($), Unrealized P&L ($), Realized P&L ($),
                #          Call Stops, Put Stops, Daily Loss Limit (%), Circuit Breaker, State, Environment
                spx_price = strategy_data.get("spx_price", 0)
                vix = strategy_data.get("vix", 0)
                entries_completed = strategy_data.get("entries_completed", 0)
                active_ics = strategy_data.get("active_ics", 0)
                entries_skipped = strategy_data.get("entries_skipped", 0)
                total_credit = strategy_data.get("total_credit", 0)
                unrealized_pnl = strategy_data.get("unrealized_pnl", 0)
                realized_pnl = strategy_data.get("realized_pnl", 0)
                call_stops = strategy_data.get("call_stops", 0)
                put_stops = strategy_data.get("put_stops", 0)
                daily_loss_pct = strategy_data.get("daily_loss_percent", 0)
                circuit_breaker = strategy_data.get("circuit_breaker", False)
                state = strategy_data.get("state", "Unknown")

                row = [
                    # Market Data
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    f"{spx_price:.2f}",
                    f"{vix:.2f}" if vix else "N/A",
                    # Entry Status
                    str(entries_completed),
                    str(active_ics),
                    str(entries_skipped),
                    # P&L
                    f"{total_credit:.2f}",
                    f"{unrealized_pnl:.2f}",
                    f"{realized_pnl:.2f}",
                    # Stops
                    str(call_stops),
                    str(put_stops),
                    # Risk
                    f"{daily_loss_pct:.2f}",
                    "YES" if circuit_breaker else "NO",
                    # Meta
                    state,
                    environment
                ]
                col_range = "A2:O2"  # 15 columns
            elif self.strategy_type == "hydra":
                # HYDRA: MEIC with trend following snapshot
                # Columns: Timestamp, SPX Price, VIX, Entries Completed, Active ICs, Entries Skipped,
                #          Total Credit ($), Unrealized P&L ($), Realized P&L ($),
                #          Call Stops, Put Stops,
                #          Current Trend, EMA 20, EMA 40,
                #          Circuit Breaker, Early Close, State, Environment
                spx_price = strategy_data.get("spx_price", 0)
                vix = strategy_data.get("vix", 0)
                entries_completed = strategy_data.get("entries_completed", 0)
                active_ics = strategy_data.get("active_ics", 0)
                entries_skipped = strategy_data.get("entries_skipped", 0)
                total_credit = strategy_data.get("total_credit", 0)
                unrealized_pnl = strategy_data.get("unrealized_pnl", 0)
                realized_pnl = strategy_data.get("realized_pnl", 0)
                call_stops = strategy_data.get("call_stops", 0)
                put_stops = strategy_data.get("put_stops", 0)
                # HYDRA specific: trend data
                current_trend = strategy_data.get("current_trend", "NEUTRAL")
                ema_20 = strategy_data.get("ema_20", 0)
                ema_40 = strategy_data.get("ema_40", 0)
                circuit_breaker = strategy_data.get("circuit_breaker", False)
                state = strategy_data.get("state", "Unknown")

                row = [
                    # Market Data
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    f"{spx_price:.2f}",
                    f"{vix:.2f}" if vix else "N/A",
                    # Entry Status
                    str(entries_completed),
                    str(active_ics),
                    str(entries_skipped),
                    # P&L
                    f"{total_credit:.2f}",
                    f"{unrealized_pnl:.2f}",
                    f"{realized_pnl:.2f}",
                    # Stops
                    str(call_stops),
                    str(put_stops),
                    # Trend (HYDRA specific)
                    current_trend,
                    f"{ema_20:.2f}" if ema_20 else "N/A",
                    f"{ema_40:.2f}" if ema_40 else "N/A",
                    # Risk
                    "YES" if circuit_breaker else "NO",
                    # MKT-018 Early Close
                    strategy_data.get("early_close", ""),
                    # MKT-033 Long Salvage
                    str(strategy_data.get("long_salvage_count", 0)),
                    f"{strategy_data.get('long_salvage_revenue', 0):.2f}",
                    # Meta
                    state,
                    environment
                ]
                col_range = "A2:T2"  # 20 columns
            else:
                # Delta Neutral: Straddle + Strangle position snapshot
                spy_price = strategy_data.get("spy_price", 0)
                vix = strategy_data.get("vix", 0)
                long_straddle_value = strategy_data.get("long_straddle_value", 0)
                short_strangle_value = strategy_data.get("short_strangle_value", 0)
                total_delta = strategy_data.get("total_delta", 0)
                short_call_delta = strategy_data.get("short_call_delta", 0)
                short_put_delta = strategy_data.get("short_put_delta", 0)
                daily_net_theta = strategy_data.get("daily_net_theta", 0) or strategy_data.get("net_theta", 0)

                long_call_strike = strategy_data.get("long_call_strike", 0)
                long_put_strike = strategy_data.get("long_put_strike", 0)
                short_call_strike = strategy_data.get("short_call_strike", 0)
                short_put_strike = strategy_data.get("short_put_strike", 0)

                # Cushion consumption (adaptive roll trigger)
                call_cushion = strategy_data.get("call_cushion_consumed_pct", 0) or 0
                put_cushion = strategy_data.get("put_cushion_consumed_pct", 0) or 0
                call_dist = strategy_data.get("call_distance_to_strike", 0) or 0
                put_dist = strategy_data.get("put_distance_to_strike", 0) or 0

                row = [
                    # Market Data
                    get_us_market_time().strftime("%Y-%m-%d %H:%M:%S"),
                    f"{spy_price:.2f}",
                    f"{vix:.2f}" if vix else "N/A",
                    # Position Values
                    f"{long_straddle_value:.2f}",
                    f"{short_strangle_value:.2f}",
                    # Greeks
                    f"{total_delta:.4f}",
                    f"{short_call_delta:.4f}",
                    f"{short_put_delta:.4f}",
                    f"{daily_net_theta:.2f}",
                    # Strikes
                    f"{long_call_strike:.0f}" if long_call_strike else "N/A",
                    f"{long_put_strike:.0f}" if long_put_strike else "N/A",
                    f"{short_call_strike:.0f}" if short_call_strike else "N/A",
                    f"{short_put_strike:.0f}" if short_put_strike else "N/A",
                    # Cushion (adaptive roll trigger — roll at 75%)
                    f"{call_cushion:.1f}" if short_call_strike else "N/A",
                    f"{put_cushion:.1f}" if short_put_strike else "N/A",
                    f"{call_dist:.2f}" if short_call_strike else "N/A",
                    f"{put_dist:.2f}" if short_put_strike else "N/A",
                    # Meta
                    f"{exchange_rate:.6f}" if exchange_rate else "N/A",
                    environment
                ]
                col_range = "A2:S2"  # 19 columns (was 15, added 4 cushion columns)

            # Update row 2 (single row for current snapshot) instead of appending
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            if worksheet.row_count < 2:
                result = self._sheets_call_with_timeout(worksheet.append_row, row)
            else:
                result = self._sheets_call_with_timeout(worksheet.update, col_range, [row])

            if result is None:
                logger.warning(f"Account summary update skipped due to timeout/error")
                return False

            logger.debug("Strategy account summary updated")
            return True
        except Exception as e:
            logger.error(f"Failed to log account summary: {e}")
            return False

    def should_log_initial_metrics(self, stale_minutes: int = 30) -> bool:
        """
        Check if initial metrics should be logged on startup.

        Returns True if:
        1. Account Summary worksheet is empty (no data rows), OR
        2. The most recent entry is older than stale_minutes

        Args:
            stale_minutes: Number of minutes after which data is considered stale

        Returns:
            bool: True if initial metrics should be logged
        """
        if not self.enabled or "Account Summary" not in self.worksheets:
            return False

        try:
            worksheet = self.worksheets["Account Summary"]
            # Fix #64: Use timeout wrapper to prevent freeze on Google Sheets API hang
            all_values = self._sheets_call_with_timeout(worksheet.get_all_values)
            if all_values is None:
                return True  # Assume stale if we can't read, safer to log fresh data

            # If only header row exists (or empty), we need to log
            if len(all_values) <= 1:
                logger.info("Account Summary is empty - will log initial metrics")
                return True

            # Get the last row's timestamp (first column)
            last_row = all_values[-1]
            last_timestamp_str = last_row[0] if last_row else None

            if not last_timestamp_str:
                logger.info("No timestamp found in last row - will log initial metrics")
                return True

            # Parse the timestamp
            try:
                last_timestamp = datetime.strptime(last_timestamp_str, "%Y-%m-%d %H:%M:%S")
                age_minutes = (get_us_market_time().replace(tzinfo=None) - last_timestamp).total_seconds() / 60

                if age_minutes > stale_minutes:
                    logger.info(f"Last Account Summary entry is {age_minutes:.1f} minutes old (stale threshold: {stale_minutes}min) - will log initial metrics")
                    return True
                else:
                    logger.info(f"Last Account Summary entry is {age_minutes:.1f} minutes old - data is fresh")
                    return False
            except ValueError as e:
                logger.warning(f"Could not parse timestamp '{last_timestamp_str}': {e} - will log initial metrics")
                return True

        except Exception as e:
            logger.error(f"Error checking if initial metrics needed: {e}")
            return True  # Log on error to be safe

    def flush_all_buffers(self):
        """Flush all pending log buffers (call on shutdown)."""
        with self._log_buffer_lock:
            self._flush_log_buffer()


class MicrosoftSheetsLogger:
    """
    Microsoft Excel/SharePoint integration for trade logging.

    Uses the Office365-REST-Python-Client library to write trade records
    to an Excel file stored in SharePoint/OneDrive.

    Attributes:
        enabled: Whether Microsoft logging is enabled
        client_id: Azure AD application client ID
        client_secret: Azure AD application client secret
        tenant_id: Azure AD tenant ID
        site_url: SharePoint site URL
        workbook_name: Name of the Excel workbook
        worksheet_name: Name of the worksheet
    """

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize Microsoft Sheets logger.

        Args:
            config: Configuration dictionary with Microsoft settings
        """
        self.config = config.get("microsoft_sheets", {})
        self.enabled = self.config.get("enabled", False)
        self.client_id = self.config.get("client_id", "")
        self.client_secret = self.config.get("client_secret", "")
        self.tenant_id = self.config.get("tenant_id", "")
        self.site_url = self.config.get("site_url", "")
        self.workbook_name = self.config.get("workbook_name", "Trading_Bot_Log.xlsx")
        self.worksheet_name = self.config.get("worksheet_name", "Trades")

        self.ctx = None
        self.workbook = None

        if self.enabled:
            self._initialize()

    def _initialize(self) -> bool:
        """
        Initialize connection to Microsoft SharePoint/Excel.

        Returns:
            bool: True if initialization successful, False otherwise.
        """
        try:
            from office365.runtime.auth.client_credential import ClientCredential
            from office365.sharepoint.client_context import ClientContext

            # Create client credentials
            credentials = ClientCredential(self.client_id, self.client_secret)

            # Create SharePoint context
            self.ctx = ClientContext(self.site_url).with_credentials(credentials)

            logger.info(f"Microsoft SharePoint context initialized for: {self.site_url}")
            return True

        except ImportError:
            logger.error(
                "Office365-REST-Python-Client not installed. "
                "Run: pip install Office365-REST-Python-Client"
            )
            self.enabled = False
            return False
        except Exception as e:
            logger.error(f"Failed to initialize Microsoft connection: {e}")
            self.enabled = False
            return False

    def log_trade(self, trade: TradeRecord) -> bool:
        """
        Log a trade record to Microsoft Excel.

        Args:
            trade: TradeRecord object to log

        Returns:
            bool: True if logged successfully, False otherwise.
        """
        if not self.enabled or not self.ctx:
            return False

        try:
            # Use Microsoft Graph API to append row to Excel
            # This is a simplified implementation - full implementation would
            # use the Excel REST API through Microsoft Graph

            from office365.graph_client import GraphClient

            def acquire_token():
                from office365.runtime.auth.authentication_context import AuthenticationContext
                authority_url = f"https://login.microsoftonline.com/{self.tenant_id}"
                auth_ctx = AuthenticationContext(authority_url)
                token = auth_ctx.acquire_token_for_app(
                    f"https://graph.microsoft.com/.default",
                    self.client_id,
                    self.client_secret
                )
                return token

            client = GraphClient(acquire_token)

            # Get the workbook and add row
            # Note: This requires the workbook to already exist in SharePoint/OneDrive
            workbook_path = f"/drives/root:/{self.workbook_name}"

            # Add row to the worksheet
            row_data = {
                "values": [trade.to_list()]
            }

            # Append row using Graph API
            # endpoint: /me/drive/root:/{item-path}:/workbook/worksheets/{worksheet-name}/tables/{table-name}/rows/add
            # This is simplified - actual implementation depends on your Excel structure

            logger.debug(f"Trade logged to Microsoft Excel: {trade.action}")
            return True

        except Exception as e:
            logger.error(f"Failed to log trade to Microsoft Excel: {e}")
            return False


class LocalFileLogger:
    """
    Local file logging for trade records and system events.

    Uses Python's logging module to write to a local log file.

    Attributes:
        log_file: Path to the log file
        trade_log_file: Separate file for trade records in JSON format
    """

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize local file logger.

        Args:
            config: Configuration dictionary with logging settings
        """
        self.config = config.get("logging", {})
        self.log_level = self.config.get("log_level", "INFO")
        self.console_output = self.config.get("console_output", True)

        # Resolve a PER-VARIANT log file so the three concurrently-running HYDRA
        # variants (A/B/C) do not all write the same file. They share
        # WorkingDirectory=/opt/calypso, so a single relative default would
        # resolve to one identical absolute path for every process, interleaving
        # their lines and racing TimedRotatingFileHandler rollovers/trades.json.
        #
        # Precedence:
        #   1. explicit `log_file` config key (back-compat / overrides)
        #   2. `log_dir` config key -> <log_dir>/bot.log  (what the variant
        #      configs set: logs/hydra, logs/hydra_variant_b, logs/hydra_variant_c;
        #      filename "bot.log" matches the per-variant paths the dashboard
        #      backend tails, e.g. /opt/calypso/logs/hydra/bot.log)
        #   3. HYDRA_VARIANT_ID env var -> logs/hydra_variant_<id>/bot.log
        #      (variant A / unset -> logs/hydra/bot.log)
        log_file = self.config.get("log_file")
        if not log_file:
            log_dir_cfg = self.config.get("log_dir")
            if log_dir_cfg:
                log_file = str(Path(log_dir_cfg) / "bot.log")
            else:
                variant_id = (os.environ.get("HYDRA_VARIANT_ID", "") or "").strip().lower()
                if variant_id:
                    log_file = f"logs/hydra_variant_{variant_id}/bot.log"
                else:
                    log_file = "logs/hydra/bot.log"
        self.log_file = log_file

        # Ensure log directory exists
        log_dir = Path(self.log_file).parent
        log_dir.mkdir(parents=True, exist_ok=True)

        # Separate file for trade records in JSON format. Lives alongside the
        # per-variant log file, so each variant gets its own trades.json and the
        # full read-modify-write in log_trade() cannot clobber another variant.
        self.trade_log_file = str(log_dir / "trades.json")

        self._setup_logging()

    def _setup_logging(self):
        """Configure the Python logging module with Eastern Time timestamps."""
        # Get the root logger
        root_logger = logging.getLogger()
        root_logger.setLevel(getattr(logging, self.log_level))

        # Clear existing handlers
        root_logger.handlers.clear()

        # Create custom formatter that uses Eastern Time (NYSE standard)
        class ETFormatter(logging.Formatter):
            """Custom formatter that uses Eastern Time for all timestamps."""
            def formatTime(self, record, datefmt=None):
                # Convert to Eastern Time
                et_time = get_us_market_time()
                if datefmt:
                    return et_time.strftime(datefmt)
                return et_time.strftime("%Y-%m-%d %H:%M:%S")

        formatter = ETFormatter(
            "%(asctime)s | %(levelname)-8s | %(name)-20s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )

        # File handler (TimedRotatingFileHandler: rotate at midnight ET, keep
        # LOG_RETENTION_DAYS days)
        # Rotated files: bot.log.2026-03-16, bot.log.2026-03-15, etc.
        #
        # Rotation is aligned to Eastern Time (the same zone every in-line
        # timestamp is forced to via ETFormatter). The stock handler computes its
        # rollover boundary and dated-file suffix from time.localtime(), i.e. the
        # VM's system zone (commonly UTC on GCE) -- that would rotate at ~20:00 ET
        # mid-overnight session and stamp evening logs with the next calendar
        # day's date, splitting one ET trading day across two files. _ETMidnight*
        # below feeds the handler an epoch shifted by the current ET UTC-offset so
        # that its internal localtime() math lands exactly on ET midnight.
        from logging.handlers import TimedRotatingFileHandler

        class ETMidnightRotatingFileHandler(TimedRotatingFileHandler):
            """TimedRotatingFileHandler whose midnight boundary tracks US/Eastern.

            The base class derives its next-rollover instant from the process's
            local timezone. We can't rely on the VM being set to
            America/New_York, so we shift the timestamps fed into the base-class
            rollover math by ET's current UTC offset, making its localtime()
            midnight calculation resolve to Eastern wall-clock time regardless of
            system TZ. The dated backup suffix (bot.log.YYYY-MM-DD) is still
            generated by the base class from system local time; since rollover
            now fires at ET midnight the suffix is at most an hours-level label
            difference and never splits an ET trading day across two files.
            """

            @staticmethod
            def _et_offset_seconds():
                # Seconds to add so the base class's localtime() math lands on ET
                # wall clock. Computed as (ET UTC offset - system local UTC
                # offset): on a UTC VM this is just ET's offset; on a VM already
                # set to America/New_York it is 0 (no double-count); handles
                # EST/EDT automatically via get_us_market_time().
                import time as _time
                et_off = get_us_market_time().utcoffset()
                et_off = et_off.total_seconds() if et_off is not None else 0.0
                # tm_gmtoff is the system local zone's offset from UTC, in seconds.
                local_off = _time.localtime().tm_gmtoff
                if local_off is None:
                    local_off = 0
                return et_off - local_off

            def computeRollover(self, currentTime):
                # Shift into "ET epoch" so the base class's localtime() midnight
                # math is ET-relative, then shift the result back to real epoch.
                off = self._et_offset_seconds()
                return super().computeRollover(currentTime + off) - off

        # RETENTION: 7 -> 90 days (2026-10-01). Seven days is shorter than the
        # questions asked of these logs. On 2026-09-30 an investigation into
        # unwound partial-fill legs could see only five sessions, and the one
        # piece of evidence that mattered survived purely because the incident
        # happened that week; a drift investigation the same day hit the same
        # wall. A log that cannot answer "did this happen before?" is not much
        # of a record.
        #
        # Affordable, and measured rather than assumed: these files run ~1 MB
        # per variant per day, so 90 days across the fleet is roughly +850 MB
        # against 7.0 GB free (2026-10-01: 20 GB disk, 63% used). The databases
        # grow into the same space, which is why this is 90 and not 365.
        #
        # journald is deliberately NOT raised to match. It is already at its
        # 10%-of-disk default (2.0 GB, about three weeks); 90 days there would
        # need ~6 GB and take most of the remaining headroom. These files carry
        # the ET-stamped detail that forensics actually use, so the depth
        # belongs here.
        file_handler = ETMidnightRotatingFileHandler(
            self.log_file, when="midnight",
            backupCount=LOG_RETENTION_DAYS, encoding="utf-8"
        )
        file_handler.setLevel(getattr(logging, self.log_level))
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

        # Console handler (optional)
        if self.console_output:
            console_handler = logging.StreamHandler()
            console_handler.setLevel(getattr(logging, self.log_level))
            console_handler.setFormatter(formatter)
            root_logger.addHandler(console_handler)

        logger.info(f"Logging initialized. File: {self.log_file}, Level: {self.log_level}")

    def log_trade(self, trade: TradeRecord) -> bool:
        """
        Log a trade record to the local JSON trade log.

        Args:
            trade: TradeRecord object to log

        Returns:
            bool: True if logged successfully, False otherwise.
        """
        try:
            # Load existing trades
            trades = []
            if Path(self.trade_log_file).exists():
                with open(self.trade_log_file, "r") as f:
                    try:
                        trades = json.load(f)
                    except json.JSONDecodeError:
                        trades = []

            # Append new trade
            trades.append(trade.to_dict())

            # Write back to file
            with open(self.trade_log_file, "w") as f:
                json.dump(trades, f, indent=2)

            logger.info(f"Trade logged: {trade.action} | Strike: {trade.strike} | P&L: ${trade.pnl:.2f}")
            return True

        except Exception as e:
            logger.error(f"Failed to log trade to local file: {e}")
            return False


class EmailAlerter:
    """
    Email alerting for critical safety events.

    Uses SMTP to send email alerts when safety events occur.
    Supports both simple SMTP and Gmail with app passwords.

    Configuration (in email_alerts section of config):
        enabled: bool - Enable/disable email alerts
        smtp_server: str - SMTP server hostname
        smtp_port: int - SMTP port (usually 587 for TLS)
        sender_email: str - From email address
        sender_password: str - SMTP password or app password
        recipients: list[str] - List of recipient emails
        use_tls: bool - Whether to use TLS (default True)
    """

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize email alerter.

        Args:
            config: Full configuration dictionary
        """
        self.config = config.get("email_alerts", {})
        self.enabled = self.config.get("enabled", False)

        if self.enabled:
            self.smtp_server = self.config.get("smtp_server", "smtp.gmail.com")
            self.smtp_port = self.config.get("smtp_port", 587)
            self.sender_email = self.config.get("sender_email")
            self.sender_password = self.config.get("sender_password")
            self.recipients = self.config.get("recipients", [])
            self.use_tls = self.config.get("use_tls", True)

            if not self.sender_email or not self.sender_password:
                logger.error("Email alerter: Missing sender credentials - disabling")
                self.enabled = False
            elif not self.recipients:
                logger.error("Email alerter: No recipients configured - disabling")
                self.enabled = False
            else:
                logger.info(f"Email alerter initialized: {len(self.recipients)} recipient(s)")

    def send_alert(self, subject: str, body: str, severity: str = "WARNING") -> bool:
        """
        Send an email alert.

        Args:
            subject: Email subject line
            body: Email body (plain text)
            severity: Alert severity for subject prefix

        Returns:
            bool: True if sent successfully
        """
        if not self.enabled:
            return False

        try:
            # Create message
            msg = MIMEMultipart()
            msg["From"] = self.sender_email
            msg["To"] = ", ".join(self.recipients)
            msg["Subject"] = f"[CALYPSO {severity}] {subject}"

            # Add timestamp and severity to body
            full_body = f"""
CALYPSO TRADING BOT ALERT
========================
Severity: {severity}
Time: {get_us_market_time().strftime('%Y-%m-%d %H:%M:%S')} ET

{body}

---
This is an automated alert from the Calypso Trading Bot.
            """.strip()

            msg.attach(MIMEText(full_body, "plain"))

            # Connect and send
            with smtplib.SMTP(self.smtp_server, self.smtp_port) as server:
                if self.use_tls:
                    server.starttls()
                server.login(self.sender_email, self.sender_password)
                server.send_message(msg)

            logger.info(f"Email alert sent: {subject}")
            return True

        except Exception as e:
            logger.error(f"Failed to send email alert: {e}")
            return False

    def send_safety_event_alert(self, event: Dict[str, Any]) -> bool:
        """
        Send alert for a safety event.

        Args:
            event: Safety event dictionary

        Returns:
            bool: True if sent successfully
        """
        event_type = event.get("event_type", "Unknown Event")
        severity = event.get("severity", "WARNING")

        subject = f"{event_type}"

        body = f"""
Safety Event Detected
---------------------
Event Type: {event_type}
Severity: {severity}

Market Data:
- SPY Price: ${event.get('spy_price', 0):.2f}
- VIX: {event.get('vix', 0):.2f}
- Initial Strike: ${event.get('initial_strike', 0):.2f}
- Distance: {event.get('distance_pct', 0):.2f}%

Action Taken: {event.get('action_taken', 'N/A')}

Description: {event.get('description', 'No details available')}

Short Positions:
- Call Strike: {event.get('short_call_strike', 'N/A')}
- Put Strike: {event.get('short_put_strike', 'N/A')}
        """.strip()

        return self.send_alert(subject, body, severity)

    def send_daily_summary(self, summary: Dict[str, Any]) -> bool:
        """
        Send daily P&L summary email.

        Args:
            summary: Daily summary data

        Returns:
            bool: True if sent successfully
        """
        subject = f"Daily Summary - P&L: ${summary.get('total_pnl', 0):.2f}"

        body = f"""
Daily Trading Summary
=====================

Date: {summary.get('date', get_us_market_time().strftime('%Y-%m-%d'))}

Performance:
- Total P&L: ${summary.get('total_pnl', 0):.2f}
- Realized P&L: ${summary.get('realized_pnl', 0):.2f}
- Unrealized P&L: ${summary.get('unrealized_pnl', 0):.2f}

Positions:
- Long Straddle Value: ${summary.get('long_straddle_value', 0):.2f}
- Short Strangle Value: ${summary.get('short_strangle_value', 0):.2f}

Activity:
- Trades Today: {summary.get('trade_count', 0)}
- Rolls: {summary.get('roll_count', 0)}
- Recenters: {summary.get('recenter_count', 0)}

Market:
- SPY Close: ${summary.get('spy_close', 0):.2f}
- VIX Close: {summary.get('vix_close', 0):.2f}
        """.strip()

        return self.send_alert(subject, body, "INFO")


class TradeLoggerService:
    """
    Main trade logging service that aggregates all logging destinations.

    This service manages logging to multiple destinations:
    - Local file (always enabled)
    - Google Sheets (optional)
    - Microsoft Excel (optional)

    It uses an asynchronous queue to prevent logging from blocking
    the main trading thread.

    Attributes:
        local_logger: LocalFileLogger instance
        google_logger: GoogleSheetsLogger instance (if enabled)
        microsoft_logger: MicrosoftSheetsLogger instance (if enabled)
        log_queue: Queue for asynchronous logging
    """

    def __init__(self, config: Dict[str, Any], bot_name: Optional[str] = None):
        """
        Initialize the trade logging service.

        Args:
            config: Full configuration dictionary
            bot_name: Name of the bot for monitor log identification (e.g., "DELTA_NEUTRAL")
        """
        self.config = config
        self.bot_name = bot_name or "UNKNOWN"

        # Currency configuration
        self.currency_config = config.get("currency", {})
        self._currency_requested = self.currency_config.get("enabled", False)
        self.base_currency = self.currency_config.get("base_currency", "USD")
        self.account_currency = self.currency_config.get("account_currency", "USD")

        # Initialize local logger (always enabled)
        self.local_logger = LocalFileLogger(config)

        # Initialize Google Sheets logger (optional)
        self.google_logger = GoogleSheetsLogger(config)

        # CURRENCY CONVERSION REQUIRES A SINK (2026-09-25). Every consumer of the
        # converted value builds a Google Sheets COLUMN — `pnl_eur`,
        # `cumulative_pnl_eur`, `pos_pnl_eur`. Sheets has been off on every
        # variant since the 2026-07-17 DB migration, but `currency.enabled` is a
        # SEPARATE config block, so the conversion kept running for a sink that
        # discards it.
        #
        # That is not free: each conversion is a live `iserver/exchangerate`
        # round-trip, and `log_account_summary` runs every status tick. Measured
        # at market open on 2026-09-25 — AFTER a first fix that only guarded the
        # position-snapshot call site — it was still **265 calls per 10 minutes,
        # 9% of the whole fleet's IBKR request budget**, on a gate running 95%
        # saturated. Guarding call sites one at a time missed three of the four
        # (log_trade, log_recovered_positions_full, log_performance_metrics,
        # log_account_summary); gating the capability kills all of them at once
        # and cannot drift per-variant.
        #
        # It is also a NO-OP conversion on this account: base currency is USD
        # (verified against the live ledger, `ib_client.get_balance`, and by
        # `scripts/verify_broker_contract`).
        #
        # Re-enabling Sheets restores the old behaviour exactly.
        self.currency_enabled = bool(
            self._currency_requested and self.google_logger.enabled
        )

        # Initialize Microsoft logger (optional)
        self.microsoft_logger = MicrosoftSheetsLogger(config)

        # Initialize Email Alerter (optional)
        self.email_alerter = EmailAlerter(config)

        # Initialize shared monitor log file (for multi-bot monitoring).
        # This file is intentionally SHARED across all bots/variants (each line is
        # tagged with bot_name) so `tail -f logs/monitor.log` shows a combined
        # stream. Because multiple processes append to it, we cannot hand it to a
        # stdlib RotatingFileHandler (that holds an open fd and would reintroduce
        # the cross-process rename race); instead log_monitor() does a size-capped
        # roll under the same append flow so the file cannot grow without bound.
        self.monitor_log_file = Path("logs/monitor.log")
        self.monitor_log_file.parent.mkdir(parents=True, exist_ok=True)
        # Size cap / retention for the shared monitor log (fix: was unbounded).
        self.monitor_log_max_bytes = 10 * 1024 * 1024  # 10 MB
        self.monitor_log_backup_count = 5

        # Asynchronous logging queue
        self.log_queue: Queue = Queue()
        self._stop_logging = False
        self._log_thread: Optional[threading.Thread] = None

        # Start the logging thread
        self._start_log_thread()

        logger.info("TradeLoggerService initialized")
        logger.info(f"  - Local logging: ENABLED")
        logger.info(f"  - Google Sheets: {'ENABLED' if self.google_logger.enabled else 'DISABLED'}")
        logger.info(f"  - Microsoft Excel: {'ENABLED' if self.microsoft_logger.enabled else 'DISABLED'}")
        logger.info(f"  - Email Alerts: {'ENABLED' if self.email_alerter.enabled else 'DISABLED'}")
        _cur_why = ""
        if self._currency_requested and not self.currency_enabled:
            _cur_why = " [requested, but suppressed — no Sheets sink to consume it]"
        logger.info(
            f"  - Currency Conversion: "
            f"{'ENABLED' if self.currency_enabled else 'DISABLED'} "
            f"({self.base_currency} -> {self.account_currency}){_cur_why}"
        )
        logger.info(f"  - Monitor Log: ENABLED (logs/monitor.log)")

        # Log bot startup to monitor log
        self.log_monitor("STARTED", "Bot initialized")

    def _start_log_thread(self):
        """Start the background logging thread."""
        self._log_thread = threading.Thread(target=self._process_log_queue, daemon=True)
        self._log_thread.start()
        logger.debug("Logging thread started")

    def log_monitor(self, status: str, message: str, metrics: Optional[Dict[str, Any]] = None):
        """
        Write a condensed status line to the shared monitor log.

        This log is designed for monitoring all bots at once via:
            tail -f logs/monitor.log

        Format: TIMESTAMP | BOT_NAME | STATUS | MESSAGE | METRICS

        Args:
            status: Short status code (e.g., "STARTED", "HEARTBEAT", "TRADE", "ERROR", "STOPPED")
            message: Brief description
            metrics: Optional dict of key metrics to display (e.g., {"P&L": 17.00, "Theta": 14.50})
        """
        try:
            # Use Eastern Time for all timestamps (NYSE standard)
            timestamp = get_us_market_time().strftime("%Y-%m-%d %H:%M:%S ET")

            # Format metrics if provided
            metrics_str = ""
            if metrics:
                metrics_str = " | " + " | ".join(f"{k}: {v}" for k, v in metrics.items())

            # Build log line
            log_line = f"{timestamp} | {self.bot_name:<20} | {status:<10} | {message}{metrics_str}\n"

            # Roll the file before appending if it has hit the size cap, so the
            # shared monitor log cannot grow without bound.
            self._roll_monitor_log_if_needed()

            # Append to monitor log file (thread-safe via file system)
            with open(self.monitor_log_file, "a", encoding="utf-8") as f:
                f.write(log_line)

        except Exception as e:
            logger.error(f"Failed to write to monitor log: {e}")

    def _roll_monitor_log_if_needed(self):
        """Size-cap the shared monitor log with simple numbered rotation.

        Rotates monitor.log -> monitor.log.1 -> ... -> monitor.log.N when it
        exceeds monitor_log_max_bytes, dropping the oldest backup. Uses
        os.replace (atomic rename) under the same append flow rather than a
        stdlib RotatingFileHandler, because multiple bot processes share this
        file and an open-fd handler would reintroduce the cross-process rename
        race. A best-effort, non-fatal hygiene step: any failure is swallowed so
        monitoring writes never break the caller.
        """
        try:
            if self.monitor_log_max_bytes <= 0:
                return
            if not self.monitor_log_file.exists():
                return
            if self.monitor_log_file.stat().st_size < self.monitor_log_max_bytes:
                return

            base = str(self.monitor_log_file)
            backup_count = max(1, self.monitor_log_backup_count)
            # Drop the oldest, then shift each backup up by one.
            oldest = f"{base}.{backup_count}"
            if os.path.exists(oldest):
                os.remove(oldest)
            for i in range(backup_count - 1, 0, -1):
                src = f"{base}.{i}"
                if os.path.exists(src):
                    os.replace(src, f"{base}.{i + 1}")
            os.replace(base, f"{base}.1")
        except Exception as e:
            logger.debug(f"Monitor log rotation skipped (non-fatal): {e}")

    def _auto_forward_to_monitor(self, message: str, level: str = "INFO"):
        """
        Automatically forward important events to the shared monitor log.

        This method parses log messages and extracts key events to display
        in the combined monitor log. It detects:
        - HEARTBEAT messages (with state, prices)
        - Market status (OPEN/CLOSED)
        - Trade actions (ACTION:, [DRY RUN] ACTION:)
        - Position recovery
        - Errors and warnings
        - Shutdown events

        Args:
            message: The log message to check
            level: Log level (used to detect errors/warnings)
        """
        msg_upper = message.upper()

        # Skip debug-level noise
        if level.upper() == "DEBUG":
            return

        # HEARTBEAT messages - extract key info
        if "HEARTBEAT" in msg_upper:
            # Parse heartbeat: "HEARTBEAT | State: FullPosition | SPY: $593.21 | VIX: 15.2 | Next check in 60s"
            # or: "HEARTBEAT | Market closed (weekend) - sleeping for 15m"
            if "MARKET CLOSED" in msg_upper:
                # Market closed heartbeat
                self.log_monitor("HEARTBEAT", message.split("HEARTBEAT |")[-1].strip() if "HEARTBEAT |" in message else message)
            else:
                # Active trading heartbeat - extract metrics
                metrics = {}
                parts = message.split("|")
                for part in parts:
                    part = part.strip()
                    if part.startswith("State:"):
                        state = part.replace("State:", "").strip()
                        metrics["State"] = state
                    elif part.startswith("SPY:") or part.startswith("$"):
                        metrics["SPY"] = part.replace("SPY:", "").strip()
                    elif part.startswith("VIX:"):
                        metrics["VIX"] = part.replace("VIX:", "").strip()
                    # Handle US500/QQQ for other bots
                    elif "US500" in part.upper() or "QQQ" in part.upper():
                        metrics["Price"] = part.strip()

                if metrics:
                    self.log_monitor("HEARTBEAT", "Active", metrics)

        # Market status messages
        elif "MARKET CLOSED" in msg_upper or "🔴" in message:
            # Extract just the key part: "🔴 Market CLOSED (Pre-market) | Opens in 4h 8m"
            self.log_monitor("MARKET", message[:80])

        elif "MARKET OPEN" in msg_upper or "🟢" in message:
            self.log_monitor("MARKET", message[:80])

        # Trade actions
        elif "ACTION:" in msg_upper:
            # Parse: "ACTION: Sold weekly strangle" or "[DRY RUN] ACTION: Would sell..."
            action_part = message.split("ACTION:")[-1].strip() if "ACTION:" in message else message
            status = "DRY_RUN" if "[DRY RUN]" in message else "TRADE"
            self.log_monitor(status, action_part[:60])

        # Position recovery
        elif "POSITION RECOVERY" in msg_upper or "RECOVERED" in msg_upper:
            self.log_monitor("RECOVERY", message[:60])

        # Daily summary logging
        elif "DAILY SUMMARY" in msg_upper or "PERFORMANCE METRICS" in msg_upper:
            self.log_monitor("SUMMARY", message[:60])

        # Errors and warnings (always forward)
        elif level.upper() in ("ERROR", "CRITICAL"):
            self.log_monitor("ERROR", message[:80])

        elif level.upper() == "WARNING":
            self.log_monitor("WARNING", message[:80])

        # Shutdown events
        elif "SHUTDOWN" in msg_upper or "SHUTTING DOWN" in msg_upper:
            self.log_monitor("SHUTDOWN", message[:60])

        # Bot starting
        elif "BOT STARTING" in msg_upper or "TRADING BOT STARTING" in msg_upper:
            self.log_monitor("STARTED", message[:60])

    # Max retries for failed Google Sheets writes before giving up
    SHEETS_WRITE_MAX_RETRIES = 3
    SHEETS_WRITE_RETRY_DELAY = 2.0  # seconds between retries

    def _process_log_queue(self):
        """Process trades from the logging queue."""
        while not self._stop_logging:
            try:
                # Wait for a trade record (with timeout to check stop flag)
                trade = self.log_queue.get(timeout=1.0)

                # Log to all enabled destinations
                self.local_logger.log_trade(trade)

                if self.google_logger.enabled:
                    # Retry on failure to prevent silent data loss
                    success = False
                    for attempt in range(1, self.SHEETS_WRITE_MAX_RETRIES + 1):
                        if self.google_logger.log_trade(trade):
                            success = True
                            break
                        # L-M1: if the failed attempt TIMED OUT, the append may
                        # have landed server-side (the daemon thread keeps
                        # running). Re-appending would create a DUPLICATE row
                        # that inflates the logged credit/loss totals HOMER and
                        # /lastday read. Treat a timeout as ambiguous: do NOT
                        # retry. The DB remains the authoritative record, so at
                        # worst we lose one Sheets row (recoverable) rather than
                        # double-count it.
                        if getattr(self.google_logger, "_last_sheets_timed_out", False):
                            logger.warning(
                                f"SHEETS-AMBIGUOUS: append for {trade.action} timed "
                                f"out — it may have landed; NOT retrying to avoid a "
                                f"duplicate row (DB stays authoritative)."
                            )
                            break
                        if attempt < self.SHEETS_WRITE_MAX_RETRIES:
                            logger.warning(
                                f"SHEETS-RETRY: Attempt {attempt}/{self.SHEETS_WRITE_MAX_RETRIES} "
                                f"failed for {trade.action}, retrying in {self.SHEETS_WRITE_RETRY_DELAY}s..."
                            )
                            time.sleep(self.SHEETS_WRITE_RETRY_DELAY)
                    if not success:
                        logger.error(
                            f"SHEETS-LOST: Failed to write after {self.SHEETS_WRITE_MAX_RETRIES} "
                            f"attempts: {trade.action} | P&L: {trade.pnl} | "
                            f"Strike: {trade.strike} — DATA LOST from Sheets"
                        )

                if self.microsoft_logger.enabled:
                    self.microsoft_logger.log_trade(trade)

                self.log_queue.task_done()

            except Exception:
                # Queue.get timeout - just continue loop
                pass

    def log_trade(
        self,
        action: str,
        strike: Any,
        price: float,
        delta: float,
        pnl: float,
        saxo_client=None,
        # Additional comprehensive tracking fields
        underlying_price: Optional[float] = None,
        vix: Optional[float] = None,
        option_type: Optional[str] = None,
        expiry_date: Optional[str] = None,
        dte: Optional[int] = None,
        premium_received: Optional[float] = None,
        trade_reason: Optional[str] = None,
        call_credit: Optional[float] = None,
        put_credit: Optional[float] = None,
    ):
        """
        Log a trade record to all enabled destinations with automatic currency conversion.

        This method is non-blocking - it adds the trade to a queue
        for asynchronous processing.

        Args:
            action: Type of action (e.g., "OPEN_LONG_STRADDLE")
            strike: Strike price(s) involved
            price: Execution price
            delta: Current delta
            pnl: Profit/Loss
            saxo_client: Optional SaxoClient instance for fetching FX rates
            underlying_price: Current SPY price
            vix: Current VIX level
            option_type: Type of option (Call, Put, Straddle, Strangle)
            expiry_date: Option expiration date
            dte: Days to expiration
            premium_received: Premium collected (for short positions)
            trade_reason: Reason for trade (e.g., "5-Point Recenter", "Weekly Roll", "Exit")
            call_credit: Per-side credit for call spread (iron condors)
            put_credit: Per-side credit for put spread (iron condors)
        """
        # Get exchange rate and convert if enabled
        exchange_rate = None
        converted_pnl = None

        if self.currency_enabled and saxo_client:
            try:
                # Fetch real-time rate from Saxo
                exchange_rate = saxo_client.get_fx_rate(
                    self.base_currency,
                    self.account_currency
                )

                if exchange_rate:
                    converted_pnl = pnl * exchange_rate
                    logger.debug(
                        f"Converted ${pnl:.2f} {self.base_currency} to "
                        f"€{converted_pnl:.2f} {self.account_currency} at rate {exchange_rate:.6f}"
                    )
            except Exception as e:
                logger.warning(f"Currency conversion failed: {e}")

        trade = TradeRecord(
            action=action,
            strike=strike,
            price=price,
            delta=delta,
            pnl=pnl,
            currency=self.base_currency,
            account_currency=self.account_currency if self.currency_enabled else None,
            exchange_rate=exchange_rate,
            converted_pnl=converted_pnl,
            # Additional tracking fields
            underlying_price=underlying_price,
            vix=vix,
            option_type=option_type,
            expiry_date=expiry_date,
            dte=dte,
            premium_received=premium_received,
            trade_reason=trade_reason,
            call_credit=call_credit,
            put_credit=put_credit,
        )

        # Add to queue for async processing
        self.log_queue.put(trade)

        # Forward trade to monitor log for combined visibility
        self._forward_trade_to_monitor(action, strike, price, pnl, premium_received, option_type)

    def _forward_trade_to_monitor(
        self,
        action: str,
        strike: Any,
        price: float,
        pnl: float,
        premium_received: Optional[float],
        option_type: Optional[str]
    ):
        """
        Forward trade events to the shared monitor log.

        Creates a concise summary of the trade for the combined log.

        Args:
            action: Trade action (e.g., "OPEN_LONG_STRADDLE")
            strike: Strike price(s)
            price: Execution price
            pnl: Profit/Loss
            premium_received: Premium collected (for shorts)
            option_type: Type of option
        """
        try:
            # Format strike - can be float, int, or string like "684/700"
            if isinstance(strike, (int, float)):
                strike_str = f"${strike:.0f}"
            else:
                strike_str = str(strike)

            # Build metrics dict
            metrics = {"Strike": strike_str}

            if price and price > 0:
                metrics["Price"] = f"${price:.2f}"

            if premium_received and premium_received > 0:
                metrics["Premium"] = f"${premium_received:.2f}"

            if pnl != 0:
                metrics["P&L"] = f"${pnl:.2f}"

            # Determine status based on action
            if "[SIMULATED]" in action or "[DRY RUN]" in action:
                status = "DRY_RUN"
                action_clean = action.replace("[SIMULATED]", "").replace("[DRY RUN]", "").strip()
            else:
                status = "TRADE"
                action_clean = action

            # Create human-readable message
            if option_type:
                message = f"{action_clean} - {option_type}"
            else:
                message = action_clean

            self.log_monitor(status, message[:50], metrics)

        except Exception as e:
            logger.debug(f"Failed to forward trade to monitor log: {e}")

    def log_event(self, message: str, level: str = "INFO"):
        """
        Log a general event message.

        Automatically forwards important events to the shared monitor log
        based on keywords in the message.

        Args:
            message: The message to log
            level: Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
        """
        log_func = getattr(logger, level.lower(), logger.info)
        log_func(message)

        # Auto-forward important events to monitor log
        # This allows `tail -f logs/monitor.log` to show key events from all bots
        self._auto_forward_to_monitor(message, level)

    def log_error(self, message: str, exception: Optional[Exception] = None):
        """
        Log an error message.

        Automatically forwards to the shared monitor log.

        Args:
            message: Error description
            exception: Optional exception object for stack trace
        """
        if exception:
            logger.error(f"{message}: {exception}", exc_info=True)
            self.log_monitor("ERROR", f"{message}: {exception}"[:80])
        else:
            logger.error(message)
            self.log_monitor("ERROR", message[:80])

    def log_status(self, status: Dict[str, Any]):
        """
        Log current strategy status.

        Args:
            status: Status dictionary from strategy
        """
        logger.info("=" * 60)
        env_label = "SIMULATION" if status.get('is_simulation') else "LIVE"
        logger.info(f"STRATEGY STATUS [{env_label}]")
        logger.info("=" * 60)
        logger.info(f"  State: {status.get('state', 'Unknown')}")
        logger.info(f"  Environment: {status.get('environment', 'unknown').upper()}")
        logger.info(f"  {status.get('underlying_symbol', 'SPY')} Price: ${status.get('underlying_price', 0):.2f}")

        # Display VIX value
        vix_value = status.get('vix', 0)
        if isinstance(vix_value, (int, float)) and vix_value > 0:
            logger.info(f"  VIX: {vix_value:.2f}")
        else:
            logger.info(f"  VIX: {vix_value} (no data)")

        logger.info(f"  Initial Strike: ${status.get('initial_strike', 0):.2f}")
        logger.info(f"  Distance from Strike: ${status.get('price_from_strike', 0):.2f}")
        logger.info(f"  Long Straddle: {'Active' if status.get('has_long_straddle') else 'None'}")

        # Short strangle with cushion detail
        if status.get('has_short_strangle'):
            call_strike = status.get('short_call_strike', 0)
            put_strike = status.get('short_put_strike', 0)
            call_consumed = status.get('call_cushion_consumed_pct')
            put_consumed = status.get('put_cushion_consumed_pct')
            call_dist = status.get('call_distance', 0)
            put_dist = status.get('put_distance', 0)

            logger.info(f"  Short Strangle: Active (Put ${put_strike:.0f} / Call ${call_strike:.0f})")
            if call_consumed is not None:
                # Adaptive cushion info available
                logger.info(f"    Call cushion: {call_consumed:.1f}% consumed (${call_dist:.2f} remaining) — roll at 75%")
                logger.info(f"    Put cushion:  {put_consumed:.1f}% consumed (${put_dist:.2f} remaining) — roll at 75%")
            else:
                # No entry price — show distance only
                logger.info(f"    Call distance: ${call_dist:.2f} from strike")
                logger.info(f"    Put distance:  ${put_dist:.2f} from strike")
        else:
            logger.info(f"  Short Strangle: None")

        logger.info(f"  Total Delta: {status.get('total_delta', 0):.4f}")
        logger.info(f"  Total P&L: ${status.get('total_pnl', 0):.2f}")
        logger.info(f"  Realized P&L: ${status.get('realized_pnl', 0):.2f}")
        logger.info(f"  Unrealized P&L: ${status.get('unrealized_pnl', 0):.2f}")
        logger.info(f"  Premium Collected: ${status.get('premium_collected', 0):.2f}")

        # Show EUR conversion if enabled
        if self.currency_enabled and "exchange_rate" in status:
            logger.info(f"  Exchange Rate ({self.base_currency}/{self.account_currency}): {status['exchange_rate']:.6f}")
            logger.info(f"  Total P&L ({self.account_currency}): €{status.get('total_pnl_eur', 0):.2f}")
            logger.info(f"  Realized P&L ({self.account_currency}): €{status.get('realized_pnl_eur', 0):.2f}")

        logger.info(f"  Recenter Count: {status.get('recenter_count', 0)}")
        logger.info(f"  Roll Count: {status.get('roll_count', 0)}")
        logger.info("=" * 60)

    @property
    def position_snapshot_enabled(self) -> bool:
        """Whether a position snapshot has any sink at all.

        Google Sheets is the ONLY sink for position snapshots —
        :meth:`log_position_snapshot` below is gated entirely on
        ``google_logger.enabled`` — and Sheets writes were retired repo-wide
        in the 2026-07-17 DB migration, so every variant ships
        ``google_sheets.enabled: false``.

        Callers use this to skip BUILDING a snapshot that nothing consumes.
        That matters because HYDRA's builder
        (``HydraStrategy.log_position_snapshot``) makes a live IBKR FX
        round-trip per call, and the broker's shared rate gate
        (``CALYPSO_IBKR_MAX_RPS``) is the binding constraint on stop-detection
        latency — measured 2026-09-24 at 85% saturation, with those FX calls
        alone consuming 13% of the whole fleet's request budget to produce a
        value the sink discarded on its first line.

        Fails OPEN: an unreadable flag returns True so we keep doing exactly
        what we do today. Silently disabling a live sink is the worse error.
        """
        try:
            return bool(self.google_logger.enabled)
        except Exception:  # noqa: BLE001 — a telemetry predicate is never fatal
            return True

    def log_position_snapshot(self, positions: List[Dict[str, Any]], force: bool = False):
        """
        Log current position snapshot to Google Sheets.

        Args:
            positions: List of position dictionaries with all details
            force: I-M1 — settlement callers pass True to bypass the write throttle.
        """
        if self.google_logger.enabled:
            self.google_logger.log_position_snapshot(positions, force=force)

    def add_position(self, position: Dict[str, Any]):
        """
        Add a single position to the Positions sheet.

        Called when opening a new position (straddle/strangle leg).

        Args:
            position: Position dictionary with type, strike, expiry, etc.
        """
        if self.google_logger.enabled:
            self.google_logger.add_position(position)

    def remove_position(self, position_type: str, strike: float):
        """
        Remove a position from the Positions sheet.

        Called when closing a position.

        Args:
            position_type: Type of position (e.g., "Long Call", "Short Put")
            strike: Strike price of the position
        """
        if self.google_logger.enabled:
            self.google_logger.remove_position(position_type, strike)

    def clear_all_positions(self):
        """
        Clear all positions from the Positions sheet.

        Called when exiting all positions.
        """
        if self.google_logger.enabled:
            self.google_logger.clear_all_positions()

    def sync_positions_with_saxo(self, saxo_positions: List[Dict[str, Any]]):
        """
        Sync Positions sheet with actual Saxo positions.

        Clears and repopulates with current positions.
        Called on bot startup.

        Args:
            saxo_positions: List of position dictionaries from Saxo
        """
        if self.google_logger.enabled:
            self.google_logger.sync_positions_with_saxo(saxo_positions)

    def log_daily_summary(self, summary: Dict[str, Any]) -> bool:
        """
        Log daily summary metrics to Google Sheets.

        Args:
            summary: Dictionary with daily performance metrics

        Returns:
            bool: True if actually logged to Sheets, False if disabled (this used
            to return None either way, silently discarding the real success signal
            GoogleSheetsLogger.log_daily_summary already reports -- found 2026-09-03
            via a caller that needs to know whether the write really happened).
        """
        if self.google_logger.enabled:
            return self.google_logger.log_daily_summary(summary)
        return False

    def get_accumulated_theta_from_daily_summary(self, since_date: str = None) -> Optional[float]:
        """
        Get accumulated theta from Daily Summary worksheet.

        Args:
            since_date: Optional date string (YYYY-MM-DD) to start summing from

        Returns:
            float: Sum of daily net theta values, or None if unavailable
        """
        if self.google_logger.enabled:
            return self.google_logger.get_accumulated_theta_from_daily_summary(since_date)
        return None

    def get_daily_summary_count(self, since_date: str = None) -> Optional[int]:
        """
        Get count of Daily Summary entries since a given date.

        Args:
            since_date: Optional date string (YYYY-MM-DD) to start counting from

        Returns:
            int: Number of daily summary entries, or None if unavailable
        """
        if self.google_logger.enabled:
            return self.google_logger.get_daily_summary_count(since_date)
        return None

    def get_last_daily_summary(self) -> Optional[Dict[str, Any]]:
        """
        Get the most recent Daily Summary row.

        Used to retrieve last known values for weekend/holiday logging.

        Returns:
            dict: Last Daily Summary row as a dictionary, or None if unavailable
        """
        if self.google_logger.enabled:
            return self.google_logger.get_last_daily_summary()
        return None

    def get_all_daily_summaries(self) -> Optional[list]:
        """
        Get ALL Daily Summary rows as a list of dictionaries.

        Used by /account Telegram command for lifetime performance aggregation.

        Returns:
            list: All rows as dicts, or None if unavailable
        """
        if self.google_logger.enabled:
            return self.google_logger.get_all_daily_summaries()
        return None

    def log_opening_range(self, data: Dict[str, Any]):
        """
        Log opening range data for Iron Fly 0DTE strategy fact-checking.

        Called when the opening range period completes (10:00 AM EST) to record
        all the metrics used for entry decision.

        Args:
            data: Dictionary containing opening range metrics:
                - date: Trading date (YYYY-MM-DD)
                - start_time: When monitoring started (9:30 AM EST)
                - end_time: When monitoring ended (10:00 AM EST)
                - opening_price: Price at 9:30 AM
                - range_high: Highest price during opening range
                - range_low: Lowest price during opening range
                - range_width: High - Low
                - current_price: Price at 10:00 AM
                - price_in_range: Boolean - is current price within range
                - opening_vix: VIX at 9:30 AM
                - vix_high: Highest VIX during opening range
                - current_vix: VIX at 10:00 AM
                - vix_spike_percent: (vix_high - opening_vix) / opening_vix * 100
                - expected_move: Calculated expected move for wings
                - entry_decision: "ENTER" or "SKIP"
                - reason: Human-readable reason for decision
                - atm_strike: Selected ATM strike (if entering)
                - wing_width: Wing width (if entering)
        """
        if self.google_logger.enabled:
            self.google_logger.log_opening_range(data)

        # Also log to console for visibility
        logger.info(
            f"OPENING RANGE: {data.get('entry_decision', 'N/A')} - "
            f"Range: {data.get('range_low', 0):.2f}-{data.get('range_high', 0):.2f}, "
            f"VIX: {data.get('current_vix', 0):.2f}, "
            f"Reason: {data.get('reason', 'N/A')}"
        )

    def update_opening_range(self, data: Dict[str, Any]):
        """
        Update opening range row for today (upsert - create if not exists, update if exists).

        Used for real-time monitoring during 9:30-10:00 AM period. Updates a single row
        for today's date instead of appending new rows, keeping the sheet clean.

        Args:
            data: Same dictionary format as log_opening_range()
        """
        if self.google_logger.enabled:
            self.google_logger.update_opening_range(data)

    def log_campaign(self, data: Dict[str, Any]):
        """
        Log a completed campaign for Rolling Put Diagonal strategy.

        Called when a campaign ends (long put expires, event risk close, etc.).

        Args:
            data: Dictionary containing campaign data:
                - campaign_number: Campaign identifier
                - start_date: When campaign started
                - end_date: When campaign ended
                - duration_days: Total days in campaign
                - long_put_strike: Strike of the long put
                - long_put_entry: Entry price of long put
                - long_put_exit: Exit price of long put
                - total_rolls: Total number of short put rolls
                - vertical_rolls: Number of vertical (ATM) rolls
                - horizontal_rolls: Number of horizontal (same strike) rolls
                - total_premium: Total premium collected from short puts
                - long_put_pnl: P&L from long put (usually negative)
                - net_pnl: Net campaign P&L (premium + long put P&L)
                - close_reason: Why campaign ended
        """
        if self.google_logger.enabled:
            self.google_logger.log_campaign(data)

        # Also log to console for visibility
        logger.info(
            f"CAMPAIGN CLOSED: #{data.get('campaign_number', 'N/A')} - "
            f"Rolls: {data.get('total_rolls', 0)}, "
            f"Premium: ${data.get('total_premium', 0):.2f}, "
            f"Net P&L: ${data.get('net_pnl', 0):.2f}, "
            f"Reason: {data.get('close_reason', 'N/A')}"
        )

    def log_safety_event(self, event: Dict[str, Any]):
        """
        Log safety event (Fed filter, ITM risk, emergency exit).

        Logs to:
        - Google Sheets (if enabled)
        - Email alert (if enabled)
        - Console (always)

        Args:
            event: Dictionary with safety event details
        """
        # Log to Google Sheets
        if self.google_logger.enabled:
            self.google_logger.log_safety_event(event)

        # Send email alert for critical events
        if self.email_alerter.enabled:
            self.email_alerter.send_safety_event_alert(event)

        # Also log to console for visibility
        logger.warning(
            f"SAFETY EVENT: {event.get('event_type')} - {event.get('description')}"
        )

    def check_position_logged(self, position_type: str, strike: float, expiry: str) -> bool:
        """
        Check if a position has already been logged to Google Sheets.

        Args:
            position_type: Type of position (e.g., "LONG", "SHORT")
            strike: Strike price of the position
            expiry: Expiry date string (any format: YYYYMMDD, YYYY-MM-DD, etc.)

        Returns:
            bool: True if position is already logged, False otherwise
        """
        if self.google_logger.enabled:
            return self.google_logger.check_position_logged(position_type, strike, expiry)
        return False

    def check_recovery_logged_today(self) -> bool:
        """
        Check if a position recovery event was already logged today.

        This prevents duplicate POSITION_RECOVERY entries when
        the bot restarts multiple times in the same day.

        Returns:
            bool: True if recovery already logged today, False otherwise
        """
        if self.google_logger.enabled:
            return self.google_logger.check_recovery_logged_today()
        return False

    def log_recovered_position(
        self,
        position_type: str,
        strike: Any,
        expiry: str,
        entry_price: float,
        current_price: float,
        quantity: int,
        option_type: str = None,
        call_strike: float = None,
        put_strike: float = None,
        underlying_price: float = None,
        vix: float = None,
        delta: float = None,
        dte: int = None
    ) -> bool:
        """
        Log a recovered position to all enabled logging destinations.

        This is called when the bot recovers positions on startup.
        It logs the position with a [RECOVERED] prefix.

        Args:
            position_type: Type (e.g., "LONG_STRADDLE", "SHORT_STRANGLE")
            strike: Strike price(s)
            expiry: Expiry date
            entry_price: Entry price of the position
            current_price: Current price
            quantity: Number of contracts
            option_type: "Call", "Put", "Straddle", "Strangle"
            call_strike: For strangles, the call strike
            put_strike: For strangles, the put strike
            underlying_price: Current SPY price
            vix: Current VIX level
            delta: Position delta
            dte: Days to expiration

        Returns:
            bool: True if logged successfully
        """
        success = True

        # Log to Google Sheets
        if self.google_logger.enabled:
            gs_success = self.google_logger.log_recovered_position(
                position_type=position_type,
                strike=strike,
                expiry=expiry,
                entry_price=entry_price,
                current_price=current_price,
                quantity=quantity,
                option_type=option_type,
                call_strike=call_strike,
                put_strike=put_strike,
                underlying_price=underlying_price,
                vix=vix,
                delta=delta,
                dte=dte
            )
            success = success and gs_success

        # Log to local file as well
        logger.info(
            f"[RECOVERED] Position logged: {position_type} @ {strike}, "
            f"Expiry: {expiry}, Qty: {quantity}"
        )

        return success

    def log_recovered_positions_full(
        self,
        individual_positions: List[Dict[str, Any]],
        underlying_price: float,
        vix: float,
        saxo_client=None
    ) -> bool:
        """
        Log all recovered positions to ALL relevant worksheets.

        This logs each individual option leg (4 typically) to:
        - Trades tab: Each leg as separate trade entry
        - Positions tab: Current snapshot of all legs
        - Greeks & Risk tab: Delta summary
        - Safety Events tab: Recovery event

        Args:
            individual_positions: List of individual option positions
            underlying_price: Current SPY price
            vix: Current VIX level
            saxo_client: Optional SaxoClient for fetching FX rate

        Returns:
            bool: True if logging succeeded
        """
        # Fetch exchange rate if currency conversion is enabled
        exchange_rate = None
        if self.currency_enabled and saxo_client:
            try:
                exchange_rate = saxo_client.get_fx_rate(
                    self.base_currency,
                    self.account_currency
                )
                if exchange_rate:
                    logger.info(f"Fetched FX rate for recovery logging: {self.base_currency}/{self.account_currency} = {exchange_rate:.6f}")
            except Exception as e:
                logger.warning(f"Could not fetch FX rate for recovery logging: {e}")

        if self.google_logger.enabled:
            return self.google_logger.log_recovered_positions_full(
                individual_positions=individual_positions,
                underlying_price=underlying_price,
                vix=vix,
                exchange_rate=exchange_rate
            )
        return False

    def log_bot_activity(
        self,
        level: str,
        component: str,
        message: str,
        spy_price: float = None,
        vix: float = None,
        flush: bool = False
    ):
        """
        Log bot activity for the live dashboard.

        Args:
            level: Log level (INFO, WARNING, ERROR, DEBUG)
            component: Component name (Strategy, SaxoClient, etc.)
            message: Log message
            spy_price: Optional current SPY price
            vix: Optional current VIX value
            flush: Force immediate write
        """
        if self.google_logger.enabled:
            self.google_logger.log_bot_activity(
                level=level,
                component=component,
                message=message,
                spy_price=spy_price,
                vix=vix,
                flush_immediately=flush
            )

    def log_performance_metrics(
        self,
        period: str,
        metrics: Dict[str, Any],
        saxo_client=None
    ):
        """
        Log calculated performance metrics for the dashboard.

        Args:
            period: Period label (Daily, Weekly, Monthly, All-Time)
            metrics: Performance metrics dictionary
            saxo_client: Optional SaxoClient for FX rate
        """
        exchange_rate = None
        if self.currency_enabled and saxo_client:
            try:
                exchange_rate = saxo_client.get_fx_rate(
                    self.base_currency,
                    self.account_currency
                )
            except Exception:
                pass

        if self.google_logger.enabled:
            self.google_logger.log_performance_metrics(
                period=period,
                metrics=metrics,
                exchange_rate=exchange_rate
            )

    def log_account_summary(
        self,
        strategy_data: Dict[str, Any],
        saxo_client=None,
        environment: str = "LIVE",
        force: bool = False,
    ):
        """
        Log SPY strategy account summary for the dashboard.

        This logs ONLY SPY strategy data, not the full Saxo account balance.

        Args:
            strategy_data: Dictionary with SPY strategy-specific metrics:
                - spy_price: Current SPY price
                - vix: Current VIX value
                - unrealized_pnl: Strategy unrealized P&L
                - long_straddle_value: Long straddle current value
                - short_strangle_value: Short strangle current value
                - strategy_margin: Margin used by SPY positions
                - total_delta: Total delta
                - total_theta: Total theta (daily)
                - position_count: Number of SPY positions
                - long_call_strike, long_put_strike: Long strikes
                - short_call_strike, short_put_strike: Short strikes
            saxo_client: Optional SaxoClient for FX rate
            environment: Trading environment (LIVE/SIM)
        """
        if not self.google_logger.enabled:
            return

        try:
            # Get exchange rate if currency conversion enabled
            exchange_rate = None
            if self.currency_enabled and saxo_client:
                try:
                    exchange_rate = saxo_client.get_fx_rate(
                        self.base_currency,
                        self.account_currency
                    )
                except Exception:
                    pass

            self.google_logger.log_account_summary(
                strategy_data=strategy_data,
                exchange_rate=exchange_rate,
                environment=environment,
                force=force,
            )
        except Exception as e:
            logger.error(f"Failed to log account summary: {e}")

    def should_log_initial_metrics(self, stale_minutes: int = 30) -> bool:
        """
        Check if initial dashboard metrics should be logged on startup.

        Delegates to GoogleSheetsLogger to check if Account Summary
        is empty or has stale data.

        Args:
            stale_minutes: Number of minutes after which data is considered stale

        Returns:
            bool: True if initial metrics should be logged
        """
        if self.google_logger.enabled:
            return self.google_logger.should_log_initial_metrics(stale_minutes)
        return False

    def shutdown(self):
        """Shutdown the logging service gracefully."""
        logger.info("Shutting down trade logger service...")

        # Flush any pending bot logs
        if self.google_logger.enabled:
            self.google_logger.flush_all_buffers()

        # Stop the logging thread
        self._stop_logging = True

        # Wait for queue to empty — BOUNDED (2026-09-06). Queue.join() blocks
        # until every task_done() lands, with no timeout: if the consumer
        # thread has already died (unhandled exception) or is wedged on a
        # Sheets/network call, this blocks the SHUTDOWN PATH forever. The
        # thread join immediately below already uses a 5s bound, so an
        # unbounded wait here was the inconsistent one. Poll instead, and
        # proceed on timeout — pending log lines are best-effort by
        # definition, and losing a few is strictly better than never exiting.
        # (Distinct from the grpc-core finalization stall main.py._hard_exit
        # handles; this one would block BEFORE we ever reach that.)
        _join_deadline = time.time() + 5.0
        while time.time() < _join_deadline:
            if self.log_queue.unfinished_tasks == 0:
                break
            time.sleep(0.05)
        else:
            logger.warning(
                "Trade logger shutdown: log queue still had %d unfinished "
                "task(s) after 5s — proceeding (pending lines dropped)",
                self.log_queue.unfinished_tasks,
            )

        # Wait for thread to finish
        if self._log_thread:
            self._log_thread.join(timeout=5.0)

        logger.info("Trade logger service shutdown complete")


# Convenience function for quick logging setup
def setup_logging(config: Dict[str, Any], bot_name: Optional[str] = None) -> TradeLoggerService:
    """
    Quick setup function for the trade logging service.

    Args:
        config: Configuration dictionary
        bot_name: Name of the bot for monitor log identification (e.g., "DELTA_NEUTRAL")

    Returns:
        TradeLoggerService: Initialized logging service
    """
    return TradeLoggerService(config, bot_name=bot_name)
