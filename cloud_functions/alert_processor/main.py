#!/usr/bin/env python3
"""
Cloud Function: Alert Processor

Processes trading alerts from Pub/Sub and sends notifications via:
- Telegram (Bot API) - Primary for ALL alerts (rich Markdown formatting, free, no expiry)
- Email (Gmail SMTP) - All alert levels (full HTML formatting, permanent record)

Timezone:
    All timestamps are displayed in US Eastern Time (ET) - the exchange timezone.
    Handles EST ↔ EDT transitions automatically via pytz.

Trigger: Pub/Sub topic "calypso-alerts"

Secrets (via Secret Manager):
    calypso-telegram-credentials: {
        "bot_token": "123456789:ABCdef...",
        "chat_id": "8016648738"
    }
    calypso-alert-config: {
        "phone_number": "...",      # Kept for reference
        "email": "...",
        "gmail_address": "...",
        "gmail_app_password": "...",
        "telegram_chat_id": "..."   # Override chat_id if needed
    }
"""

import base64
import json
import logging
import os
import re
import smtplib
import time
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, Optional

import functions_framework
import pytz
import requests

# US Eastern timezone (handles EST/EDT automatically)
US_EASTERN = pytz.timezone('America/New_York')

# Configure logging.
#
# ⚠️ `logging.basicConfig()` IS A NO-OP when the root logger already has a
# handler — and under functions_framework it always does, because the
# framework installs one before user code is imported. So the basicConfig
# call below silently failed to set the level, and EVERY INFO record this
# function emits has been discarded since deployment. Verified 2026-11-15:
# 60 days of Cloud Logging hold ZERO "Processing alert" lines — a record that
# fires on every single invocation — while alerts delivered daily.
#
# ERROR was never affected (it clears a WARNING root level), so this was
# blindness to every SUCCESSFUL invocation, not to failures. That is why the
# 2026-11-11 duplicate-email investigation could not confirm from the
# function's own side that it had been invoked twice, and had to be settled
# from the request log instead.
#
# basicConfig is KEPT for the case where root has no handler at all (local
# runs, unit tests); the levels are then set EXPLICITLY, which is correct
# either way. Do NOT replace this with `basicConfig(force=True)` — that tears
# out the platform's own handler and takes structured logging with it.
logging.basicConfig(level=logging.INFO)
logging.getLogger().setLevel(logging.INFO)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def get_secret(secret_name: str) -> Optional[str]:
    """Fetch secret from Secret Manager."""
    try:
        from google.cloud import secretmanager

        project_id = os.environ.get("GCP_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT")
        if not project_id:
            # Try metadata server
            response = requests.get(
                "http://metadata.google.internal/computeMetadata/v1/project/project-id",
                headers={"Metadata-Flavor": "Google"},
                timeout=2
            )
            if response.status_code == 200:
                project_id = response.text

        if not project_id:
            logger.error("Could not determine project ID")
            return None

        client = secretmanager.SecretManagerServiceClient()
        name = f"projects/{project_id}/secrets/{secret_name}/versions/latest"
        response = client.access_secret_version(request={"name": name})
        return response.payload.data.decode("UTF-8")

    except Exception as e:
        logger.warning(f"Could not fetch secret {secret_name}: {e}")
        return None


def get_telegram_credentials() -> Dict[str, str]:
    """Get Telegram bot credentials from Secret Manager or environment."""
    # Try Secret Manager first
    secret_value = get_secret("calypso-telegram-credentials")
    if secret_value:
        try:
            return json.loads(secret_value)
        except json.JSONDecodeError:
            pass

    # Fall back to environment variables
    return {
        "bot_token": os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        "chat_id": os.environ.get("TELEGRAM_CHAT_ID", "")
    }


def get_alert_config() -> Dict[str, str]:
    """Get alert configuration from Secret Manager or environment."""
    # Try Secret Manager first
    secret_value = get_secret("calypso-alert-config")
    if secret_value:
        try:
            return json.loads(secret_value)
        except json.JSONDecodeError:
            pass

    # Fall back to environment variables
    return {
        "phone_number": os.environ.get("DEFAULT_PHONE_NUMBER", ""),
        "email": os.environ.get("DEFAULT_EMAIL", ""),
        "gmail_address": os.environ.get("GMAIL_ADDRESS", ""),
        "gmail_app_password": os.environ.get("GMAIL_APP_PASSWORD", ""),
        "telegram_chat_id": os.environ.get("TELEGRAM_CHAT_ID", "")
    }


def _split_telegram_message(text, max_length=4096):
    """Split a long message into chunks that fit Telegram's 4096 char limit.

    Splits at paragraph boundaries (double newline), then line boundaries,
    then hard char split as last resort. Adds (1/N) headers for multi-part.
    """
    if len(text) <= max_length:
        return [text]

    parts = []
    remaining = text

    while remaining:
        if len(remaining) <= max_length:
            parts.append(remaining)
            break

        effective_max = max_length - 10  # Reserve space for part header
        chunk = remaining[:effective_max]

        # Try double newline (paragraph boundary)
        split_pos = chunk.rfind("\n\n")
        if split_pos > effective_max // 3:
            parts.append(remaining[:split_pos])
            remaining = remaining[split_pos + 2:]
            continue

        # Try single newline
        split_pos = chunk.rfind("\n")
        if split_pos > effective_max // 3:
            parts.append(remaining[:split_pos])
            remaining = remaining[split_pos + 1:]
            continue

        # Hard split
        parts.append(remaining[:effective_max])
        remaining = remaining[effective_max:]

    if len(parts) > 1:
        total = len(parts)
        parts = [f"({i + 1}/{total})\n{part}" for i, part in enumerate(parts)]

    return parts


def send_telegram(message: str, chat_id: str = None) -> bool:
    """
    Send message via Telegram Bot API.

    Args:
        message: Message text (supports Markdown formatting)
        chat_id: Override chat_id (defaults to credentials chat_id)

    Returns:
        bool: True if sent successfully
    """
    creds = get_telegram_credentials()
    bot_token = creds.get("bot_token", "")

    if not bot_token:
        logger.error("Telegram bot token not configured")
        return False

    target_chat_id = chat_id or creds.get("chat_id", "")
    if not target_chat_id:
        logger.error("Telegram chat_id not configured")
        return False

    # Split long messages instead of truncating
    parts = _split_telegram_message(message)

    # A PARTIAL chunk delivery must NOT report total failure (2026-12-17).
    #
    # `all_sent` was ANDed across chunks, so a long message whose first chunk
    # sent and second failed returned False. `process_alert` then raises
    # AlertDeliveryFailed when every REQUESTED channel failed, the push answers
    # non-2xx, and Pub/Sub redelivers — but a retry cannot resume mid-message.
    # It re-sends the WHOLE alert, including the chunk already delivered. That
    # is precisely the 2026-11-11 duplicate-alert defect, which is why the
    # raise is narrowed to total failure in the first place; this counter was
    # the one place that could still smuggle a partial in as a total.
    #
    # So: nothing through -> False (a retry is a clean re-attempt, no
    # duplication). Some through -> True, loudly, and the missing tail is
    # LOST rather than duplicated. A single-chunk message is unaffected —
    # sent==0 and failed==1 still returns False, which is the common case.
    sent_chunks = 0
    failed_chunks = 0
    for part in parts:
        try:
            url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
            payload = {
                "chat_id": target_chat_id,
                "text": part,
                "parse_mode": "Markdown"
            }

            response = requests.post(url, json=payload, timeout=10)

            if response.status_code == 200:
                logger.info("Telegram message sent successfully")
                sent_chunks += 1
            else:
                # If Markdown parsing fails, retry without parse_mode
                logger.warning(f"Telegram send failed with Markdown (status {response.status_code}), retrying as plain text")
                payload.pop("parse_mode")
                response = requests.post(url, json=payload, timeout=10)
                if response.status_code == 200:
                    logger.info("Telegram message sent successfully (plain text fallback)")
                    sent_chunks += 1
                else:
                    logger.error(f"Telegram send failed: {response.status_code} - {response.text}")
                    failed_chunks += 1

            if len(parts) > 1:
                time.sleep(0.3)

        except Exception as e:
            logger.error(f"Failed to send Telegram message: {e}")
            failed_chunks += 1

    if failed_chunks == 0:
        return True
    if sent_chunks == 0:
        # Nothing reached Telegram, so a retry re-sends nothing that landed.
        return False
    logger.error(
        "Telegram PARTIAL delivery: %d of %d chunk(s) sent, %d failed. "
        "Reporting SUCCESS deliberately — a retry redelivers the WHOLE "
        "message and would re-send the %d chunk(s) that already arrived "
        "(the 2026-11-11 duplicate-alert defect). The missing tail is LOST, "
        "not retried; read this line, not the return value.",
        sent_chunks, len(parts), failed_chunks, sent_chunks,
    )
    return True


def send_email(to_email: str, subject: str, body_html: str, body_text: str) -> bool:
    """
    Send email via Gmail SMTP.

    Args:
        to_email: Recipient email address
        subject: Email subject
        body_html: HTML body
        body_text: Plain text body (fallback)

    Returns:
        bool: True if sent successfully
    """
    config = get_alert_config()

    gmail_address = config.get("gmail_address", "")
    gmail_password = config.get("gmail_app_password", "")

    if not all([gmail_address, gmail_password]):
        logger.error("Gmail credentials not configured")
        return False

    if not to_email:
        logger.error("No recipient email provided")
        return False

    try:
        # Create message
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"CALYPSO Trading Bot <{gmail_address}>"
        msg["To"] = to_email

        # Attach both plain text and HTML versions
        part1 = MIMEText(body_text, "plain")
        part2 = MIMEText(body_html, "html")
        msg.attach(part1)
        msg.attach(part2)

        # Send via Gmail SMTP
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_address, gmail_password)
            server.sendmail(gmail_address, to_email, msg.as_string())

        logger.info(f"Email sent successfully to {to_email}")
        return True

    except Exception as e:
        logger.error(f"Failed to send email: {e}")
        return False


def _variant_letter(bot_name: str) -> str:
    """Derive the single variant LETTER from the frozen alert-wire bot_name.

    bot_name is the dedup partition key (FROZEN): "HYDRA" (variant A, no suffix),
    "HYDRA_B"/"HYDRA_C"/"DCTM_D"/"SPYDC_E" (suffixed). The trailing token after
    the last underscore is the letter; a bare base (no underscore) is variant A.
    This keeps the letter in the Telegram title + email subject so existing
    email filters survive (audit AUD-1-H1 — the letter never leaves the wire).
    """
    if not bot_name:
        return ""
    tail = bot_name.rsplit("_", 1)[-1]
    if len(tail) == 1 and tail.isalpha():
        return tail.upper()
    # Bare base like "HYDRA"/"CALYPSO" — the legacy single-bot is variant A.
    return "A" if bot_name.upper() in ("HYDRA", "DCTM", "SPYDC") else ""


def _display_label(alert: Dict[str, Any]) -> str:
    """Header/subject label, PREFERRING the additive `display_name` (+ letter)
    and FALLING BACK to the frozen `bot_name` (older payloads / other bots).

    The Cloud Function is a standalone GCP deploy and CANNOT import
    shared/strategy_taxonomy (audit AUD-4-secondary) — it reads the fields the
    AlertService put on the wire and nothing else.
    """
    bot_name = alert.get("bot_name", "CALYPSO")
    display_name = alert.get("display_name")
    if not display_name:
        return bot_name  # fallback: unchanged behavior
    letter = _variant_letter(bot_name)
    return f"{display_name} ({letter})" if letter else display_name


def _md_escape(text) -> str:
    """Escape Telegram legacy-Markdown special chars in DYNAMIC alert content
    so an unbalanced _ / * / ` / [ (e.g. snake_case fields like
    ``min_call_credit``) can't 400 the send and force the plain-text fallback.
    The function's own *bold* / _italic_ markup is applied OUTSIDE this on the
    already-escaped values, so structure renders while content stays literal."""
    return re.sub(r"([_*`\[])", r"\\\1", str(text))


def format_telegram_message(alert: Dict[str, Any]) -> str:
    """
    Format alert for Telegram (rich Markdown formatting).

    Telegram supports:
    - *bold* for emphasis
    - _italic_ for secondary info
    - `monospace` for code/data
    - ```pre``` for code blocks

    Design principles:
    - No redundant information (don't repeat what's in the message)
    - Concise but complete
    - Action-oriented for urgent alerts
    """
    priority = alert.get("priority", "medium").upper()
    title = alert.get("title", "Alert")
    message = alert.get("message", "")
    timestamp = alert.get("timestamp", "")
    details = alert.get("details") or {}

    # Prefer the additive display label (e.g. "Brandon Narrow (live) (C)") and
    # fall back to the frozen bot_name. group_label rides as a secondary tag.
    header_label = _display_label(alert)
    group_label = alert.get("group_label")

    # Priority emoji
    priority_emoji = {
        "CRITICAL": "🚨",
        "HIGH": "⚠️",
        "MEDIUM": "📊",
        "LOW": "ℹ️"
    }
    emoji = priority_emoji.get(priority, "📊")

    # Format timestamp to readable ET format
    time_str = ""
    try:
        if timestamp:
            dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            dt_et = dt.astimezone(US_EASTERN)
            time_str = dt_et.strftime("%I:%M %p ET")
    except Exception:
        pass

    # Build Telegram message
    lines = []

    # Compact header: emoji + display label (+ group) + title (values escaped;
    # *bold* kept). Falls back to bot_name inside _display_label.
    if group_label:
        lines.append(
            f"{emoji} *{_md_escape(header_label)}* · {_md_escape(group_label)} "
            f"| {_md_escape(title)}"
        )
    else:
        lines.append(f"{emoji} *{_md_escape(header_label)}* | {_md_escape(title)}")
    lines.append("")

    # Main message (already contains the key info)
    lines.append(_md_escape(message))

    # Add supplementary details (only info NOT already in message)
    message_lower = message.lower()
    filtered_details = {}

    for key, value in details.items():
        # Skip internal keys
        if key.startswith("_"):
            continue

        # Skip boolean False values
        if isinstance(value, bool) and not value:
            continue

        # Skip if this info is likely already in the message
        key_lower = key.lower()
        skip_keys = ["reason", "pnl", "trigger_price", "cost_or_credit"]
        if key_lower in skip_keys:
            if isinstance(value, (int, float)):
                if f"{value:.2f}" in message or str(int(value)) in message:
                    continue
            elif str(value).lower() in message_lower:
                continue

        filtered_details[key] = value

    # Only show details section if we have non-redundant info
    if filtered_details:
        lines.append("")

        for key, value in filtered_details.items():
            key_lower = key.lower()

            # Format key nicely
            if key_lower == "is_early_close":
                display_key = "Early close today"
            else:
                display_key = key.replace("_", " ").title()

            # Format value based on type
            if isinstance(value, float):
                if any(word in key_lower for word in ["pnl", "cost", "credit", "price"]):
                    value_str = f"${value:+.2f}" if "pnl" in key_lower else f"${value:.2f}"
                elif any(word in key_lower for word in ["percent", "rate", "gap"]):
                    value_str = f"{value:+.1f}%" if "gap" in key_lower else f"{value:.1f}%"
                else:
                    value_str = f"{value:.2f}"
            elif isinstance(value, bool):
                value_str = "Yes"
            elif isinstance(value, (list, dict)):
                value_str = str(value)[:80]
            else:
                value_str = str(value)

            lines.append(f"• {_md_escape(display_key)}: {_md_escape(value_str)}")

    # Minimal footer with timestamp only
    if time_str:
        lines.append("")
        lines.append(f"_{_md_escape(time_str)}_")

    return "\n".join(lines)


def format_email_subject(alert: Dict[str, Any]) -> str:
    """Format email subject line.

    PREFERS the additive display label — e.g. ``[HIGH] SPY Double Calendar (E): <title>``
    — and FALLS BACK to the frozen ``bot_name`` (``[HIGH] HYDRA_C: <title>``) for
    older payloads / other bots. The variant LETTER stays in the subject so the
    user's existing email filters keep matching (audit AUD-1-H1 / §2c).
    """
    priority = alert.get("priority", "medium").upper()
    title = alert.get("title", "Alert")
    label = _display_label(alert)  # "DisplayName (Letter)" or bot_name fallback

    prefix_map = {
        "CRITICAL": "[CRITICAL]",
        "HIGH": "[HIGH]",
        "MEDIUM": "",
        "LOW": "[INFO]"
    }
    prefix = prefix_map.get(priority, "")

    if prefix:
        return f"{prefix} {label}: {title}"
    return f"{label}: {title}"


def format_email_body(alert: Dict[str, Any]) -> tuple:
    """
    Format alert for email (detailed HTML + plain text).

    Returns:
        tuple: (html_body, text_body)
    """
    priority = alert.get("priority", "medium").upper()
    title = alert.get("title", "Alert")
    message = alert.get("message", "")
    timestamp = alert.get("timestamp", "")
    details = alert.get("details") or {}

    # Prefer the additive display label (+ group) over the frozen bot_name.
    header_label = _display_label(alert)
    group_label = alert.get("group_label")
    header_meta = f"{header_label} • {group_label}" if group_label else header_label

    # Format timestamp to human-readable ET
    time_display = ""
    try:
        if timestamp:
            dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            dt_et = dt.astimezone(US_EASTERN)
            time_display = dt_et.strftime("%B %d, %Y at %I:%M %p ET")
        else:
            dt_et = datetime.now(US_EASTERN)
            time_display = dt_et.strftime("%B %d, %Y at %I:%M %p ET")
    except Exception:
        time_display = timestamp[:19] if timestamp else ""

    # Priority colors
    color_map = {
        "CRITICAL": "#dc3545",  # Red
        "HIGH": "#fd7e14",      # Orange
        "MEDIUM": "#0d6efd",    # Blue
        "LOW": "#6c757d"        # Gray
    }
    color = color_map.get(priority, "#0d6efd")

    # Filter details to remove redundant info already in message
    message_lower = message.lower()
    filtered_details = {}

    for key, value in details.items():
        if key.startswith("_"):
            continue

        if isinstance(value, bool) and not value:
            continue

        key_lower = key.lower()
        value_str = ""

        if isinstance(value, float):
            value_str = f"{value:.2f}"
            if value_str in message or f"${value_str}" in message:
                continue
        elif isinstance(value, bool):
            value_str = "Yes"
        elif isinstance(value, (list, dict)):
            value_str = str(value)[:100]
        else:
            value_str = str(value)
            if value_str.lower() in message_lower:
                continue

        if key_lower == "is_early_close":
            display_key = "Early close today"
        else:
            display_key = key.replace("_", " ").title()

        if isinstance(value, float):
            if any(word in key_lower for word in ["pnl", "cost", "credit", "price"]):
                value_str = f"${value:,.2f}"
            elif any(word in key_lower for word in ["percent", "rate", "gap"]):
                value_str = f"{value:.1f}%"

        filtered_details[display_key] = value_str

    # Build details HTML table
    details_html = ""
    details_text = ""
    if filtered_details:
        for key, value in filtered_details.items():
            details_html += f"<tr><td style='padding: 8px 12px; border-bottom: 1px solid #eee; color: #666;'>{key}</td><td style='padding: 8px 12px; border-bottom: 1px solid #eee; font-weight: 500;'>{value}</td></tr>"
            details_text += f"  {key}: {value}\n"

    # HTML body
    html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; margin: 0; padding: 20px; background: #f5f5f5;">
    <div style="max-width: 600px; margin: 0 auto; background: white; border-radius: 8px; overflow: hidden; box-shadow: 0 2px 8px rgba(0,0,0,0.1);">
        <div style="background: {color}; color: white; padding: 24px;">
            <div style="font-size: 13px; opacity: 0.9; margin-bottom: 8px;">{header_meta} • {priority}</div>
            <h1 style="margin: 0; font-size: 22px; font-weight: 600;">{title}</h1>
        </div>
        <div style="padding: 24px;">
            <div style="font-size: 16px; line-height: 1.6; color: #333; white-space: pre-line;">{message}</div>
            {f'<div style="margin-top: 24px;"><table style="width: 100%; border-collapse: collapse; background: #fafafa; border-radius: 6px;">{details_html}</table></div>' if details_html else ''}
        </div>
        <div style="padding: 16px 24px; background: #f8f9fa; font-size: 13px; color: #6c757d; border-top: 1px solid #eee;">
            {time_display}
        </div>
    </div>
</body>
</html>"""

    # Plain text body
    text = f"""{header_meta} | {priority}
{'=' * 50}
{title}
{'=' * 50}

{message}
{f'''
Details:
{details_text}''' if details_text else ''}
---
{time_display}
"""

    return html, text


class AlertDeliveryFailed(RuntimeError):
    """Every channel this alert ASKED for failed to deliver.

    Raised so functions_framework answers the Pub/Sub push non-2xx, which is the
    only way the subscription's retry (10s-600s backoff) and its 50-attempt
    dead-letter policy can ever engage. Established 2026-11-15: because
    `process_alert` wrapped its whole body in `except Exception` and returned
    normally on every input, the push was ALWAYS acked, `deliveryAttempt` never
    left 1, and an alert lost to a Telegram or Gmail outage was dropped with only
    a log line. Probed: one invocation, no retry, DLQ empty.

    ONLY total failure raises. A partial failure (one channel delivered, the
    other did not) must NOT raise: the retry would redeliver the whole message
    and re-send the channel that already succeeded, which is the duplicate-alert
    defect of 2026-11-11. Non-retriable inputs (empty message, bad JSON) must not
    raise either -- a retry cannot fix malformed data.
    """


@functions_framework.cloud_event
def process_alert(cloud_event):
    """
    Cloud Function entry point - processes Pub/Sub messages.

    Sends alerts via Telegram + Email. Supports both legacy "sms" key
    and new "telegram" key in delivery payload for backwards compatibility.

    Raises:
        AlertDeliveryFailed: every requested channel failed -- see that class.
    """
    # Initialised HERE, outside the try, for two reasons: the catch-all below
    # must not be able to swallow the decision to retry, and the post-try check
    # must not be able to read an unbound name on an early exception path.
    total_delivery_failure = False
    failure_detail = ""
    try:
        # Decode the Pub/Sub message
        pubsub_message = cloud_event.data.get("message", {})
        message_data = pubsub_message.get("data", "")

        if message_data:
            decoded = base64.b64decode(message_data).decode("utf-8")
            alert = json.loads(decoded)
        else:
            logger.error("Empty message received")
            return

        logger.info(f"Processing alert: {alert.get('alert_type')} from {alert.get('bot_name')}")

        # Get delivery preferences from message or use defaults
        delivery = alert.get("delivery", {})
        config = get_alert_config()

        email_address = delivery.get("email_address") or config.get("email", "")

        # Support both "telegram" (new) and "sms" (legacy) keys for backwards compatibility
        send_telegram_flag = delivery.get("telegram", False) or delivery.get("sms", False)
        send_email_flag = delivery.get("email", True)

        # Override chat_id from config if available
        telegram_chat_id = config.get("telegram_chat_id", "")

        results = {"telegram": None, "email": None}

        # Send Telegram if requested (isolated — failure doesn't block email)
        if send_telegram_flag:
            try:
                telegram_message = format_telegram_message(alert)
                results["telegram"] = send_telegram(telegram_message, chat_id=telegram_chat_id or None)
                logger.info(f"Telegram delivery: {'success' if results['telegram'] else 'failed'}")
            except Exception as e:
                logger.error(f"Telegram delivery exception: {e}")
                results["telegram"] = False

        # Send email if requested and configured (isolated — failure doesn't block Telegram)
        if send_email_flag and not email_address:
            # Requested but unconfigured was previously INVISIBLE: no attempt,
            # no log, results["email"] left None. A CRITICAL asking for email
            # and silently not getting one must leave a trace.
            logger.warning(
                "Email requested but no recipient configured - not attempted")
        if send_email_flag and email_address:
            try:
                subject = format_email_subject(alert)
                html_body, text_body = format_email_body(alert)
                results["email"] = send_email(email_address, subject, html_body, text_body)
                logger.info(f"Email delivery: {'success' if results['email'] else 'failed'}")
            except Exception as e:
                logger.error(f"Email delivery exception: {e}")
                results["email"] = False

        # Did EVERY channel we actually attempted fail? `results` holds None for
        # a channel that was never requested, so filtering None is what makes
        # this "all REQUESTED channels" rather than "all channels".
        attempted = {k: v for k, v in results.items() if v is not None}
        if attempted and not any(attempted.values()):
            total_delivery_failure = True
            failure_detail = ", ".join(sorted(attempted))

        # Log final result
        logger.info(f"Alert processed: {json.dumps(results)}")

    except json.JSONDecodeError as e:
        logger.error(f"Failed to parse alert JSON: {e}")
    except Exception as e:
        logger.error(f"Error processing alert: {e}")

    # OUTSIDE the try/except ON PURPOSE. Raising inside it would be caught by
    # the catch-all above and silently acked -- which is the very defect this
    # fixes, so the placement is load-bearing, not stylistic.
    if total_delivery_failure:
        logger.error(
            f"ALERT DELIVERY FAILED on every requested channel "
            f"({failure_detail}) - raising so Pub/Sub retries")
        raise AlertDeliveryFailed(failure_detail)


# For local testing
if __name__ == "__main__":
    print("=" * 60)
    print("ALERT PROCESSOR LOCAL TEST")
    print("=" * 60)

    # Sample alert message (using ET timestamp)
    test_alert = {
        "bot_name": "HYDRA",
        "alert_type": "circuit_breaker",
        "priority": "critical",
        "title": "Circuit Breaker Triggered",
        "message": "5 consecutive API failures detected.\nTrading halted for safety.",
        "timestamp": datetime.now(US_EASTERN).isoformat(),
        "details": {
            "consecutive_failures": 5,
            "last_error": "Connection timeout",
            "spx_price": 6025.50
        },
        "delivery": {
            "telegram": True,
            "email": True
        }
    }

    print("\nFormatted Telegram Message:")
    print("-" * 40)
    print(format_telegram_message(test_alert))

    print("\n" + "-" * 40)
    print("\nFormatted Email Subject:")
    print("-" * 40)
    print(format_email_subject(test_alert))

    print("\nFormatted Email Body (text):")
    print("-" * 40)
    html, text = format_email_body(test_alert)
    print(text)

    print("\n" + "=" * 60)
    print("To test actual sending, set environment variables:")
    print("  TELEGRAM_BOT_TOKEN: Bot token from @BotFather")
    print("  TELEGRAM_CHAT_ID: Your Telegram chat ID")
    print("  GMAIL_ADDRESS, GMAIL_APP_PASSWORD")
    print("  DEFAULT_EMAIL")
    print("=" * 60)
