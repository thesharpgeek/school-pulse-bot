"""
AWS Lambda entry point: Sunday 7 PM weekly grade report.

Pulls each enrolled course's overall grade and sends a WhatsApp
message with the per-course breakdown via Twilio.
"""

from __future__ import annotations

import logging
import traceback

from common import build_weekly_report, load_config
from moodle_client import MoodleClient
from whatsapp_client import WhatsAppClient

log = logging.getLogger()


def handler(event, context):  # noqa: ARG001
    cfg = load_config()
    log.info("Weekly report starting for %s", cfg.student_first_name)

    moodle = MoodleClient(cfg.moodle_base_url)
    session = moodle.login(cfg.moodle_username, cfg.moodle_password)

    try:
        report = build_weekly_report(moodle, session, cfg)
    except Exception as e:
        log.error("Weekly report build failed:\n%s", traceback.format_exc())
        raise

    log.info("Weekly report body:\n%s", report.body)

    wa = WhatsAppClient(
        account_sid=cfg.twilio_account_sid,
        auth_token=cfg.twilio_auth_token,
        from_number=cfg.twilio_from_number,
    )
    wa.send_text(to=cfg.whatsapp_recipient, body=report.body)

    return {"ok": True, "courses": len(report.courses)}
