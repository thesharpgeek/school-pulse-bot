"""
AWS Lambda entry point: daily 7 AM report.

Runs once a day via EventBridge Scheduler. Pulls assignment completion %
over the last 2 weeks and any quizzes/tests/assignments due in the next
7 days, then sends a WhatsApp message via Twilio to the parent.
"""

from __future__ import annotations

import logging
import traceback

from common import build_daily_report, load_config
from moodle_client import MoodleClient
from whatsapp_client import WhatsAppClient, WhatsAppError

log = logging.getLogger()


def handler(event, context):  # noqa: ARG001 (Lambda signature)
    cfg = load_config()
    log.info("Daily report starting for %s", cfg.student_first_name)

    moodle = MoodleClient(cfg.moodle_base_url)
    try:
        session = moodle.login(cfg.moodle_username, cfg.moodle_password)
    except Exception as e:
        _alert_failure(cfg, f"Moodle login failed: {e}")
        raise

    try:
        report = build_daily_report(moodle, session, cfg)
    except Exception as e:
        log.error("Building daily report failed:\n%s", traceback.format_exc())
        _alert_failure(cfg, f"Couldn't build daily report: {e}")
        raise

    log.info("Daily report body:\n%s", report.body)

    wa = WhatsAppClient(
        account_sid=cfg.twilio_account_sid,
        auth_token=cfg.twilio_auth_token,
        from_number=cfg.twilio_from_number,
    )
    wa.send_text(to=cfg.whatsapp_recipient, body=report.body)

    return {
        "ok": True,
        "completion_pct": report.completion_pct,
        "due_today": len(report.due_today),
    }


def _alert_failure(cfg, message: str) -> None:
    """Best-effort: try to notify the parent that the bot itself broke."""
    try:
        wa = WhatsAppClient(
            account_sid=cfg.twilio_account_sid,
            auth_token=cfg.twilio_auth_token,
            from_number=cfg.twilio_from_number,
        )
        wa.send_text(
            to=cfg.whatsapp_recipient,
            body=f"⚠️ school-pulse error: {message[:500]}",
        )
    except WhatsAppError:
        log.exception("Failure-alert send itself failed")
