"""
AWS Lambda entry point: Twilio inbound-message webhook.

Wired to an API Gateway HTTP API. Twilio POSTs here whenever an
inbound WhatsApp message arrives on the school-pulse sandbox number.
We verify the Twilio signature, parse the keyword, run the matching
report, and reply via the Twilio Messages API.

Recognised keywords (case-insensitive, leading/trailing whitespace OK):
  grades  / weekly                   → full weekly grade report
  today   / daily                    → daily report (completion % + due-today + this week)
  due                                → upcoming quizzes/tests/assignments only
  classes / courses                  → list this semester's enrolled classes
  outstanding / todo / pending       → every unsubmitted ACTIVE assignment across all classes
  catchup / overdue / late / missed  → past-deadline items (0% or never submitted)
  assignments <class>                → all assignments for one class, grouped by status
  show assignments <class>           → alias for the above
  tutoring / help me / practice      → trigger the daily tutoring recommendation now
  help    / ?  / anything-else       → keyword reference
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import traceback
from urllib.parse import parse_qsl

from common import (
    build_catchup_report,
    build_class_assignments_report,
    build_classes_report,
    build_daily_report,
    build_due_only_report,
    build_outstanding_report,
    build_weekly_report,
    load_config,
)
from moodle_client import MoodleClient
from whatsapp_client import WhatsAppClient

log = logging.getLogger()
log.setLevel(logging.INFO)


HELP_TEXT = (
    "school-pulse keywords:\n"
    "  • grades / weekly        — full grade report\n"
    "  • today  / daily         — completion % + what's due\n"
    "  • due                    — upcoming tests/quizzes/assignments\n"
    "  • classes                — list enrolled classes\n"
    "  • outstanding / todo     — unsubmitted ACTIVE assignments\n"
    "  • catchup / overdue      — past-deadline items (need teacher convo)\n"
    "  • assignments <class>    — all assignments for one class, grouped\n"
    "  • tutoring / practice    — trigger the daily tutoring rec now\n"
    "  • help   / ?             — this message"
)

GRADES_KEYWORDS = {"grades", "grade", "weekly"}
DAILY_KEYWORDS = {"today", "daily"}
DUE_KEYWORDS = {"due", "upcoming"}
CLASSES_KEYWORDS = {"classes", "courses", "schedule"}
OUTSTANDING_KEYWORDS = {"outstanding", "todo", "pending", "missing"}
CATCHUP_KEYWORDS = {"catchup", "catch-up", "late", "overdue", "missed", "behind"}
TUTORING_KEYWORDS = {"tutoring", "tutor", "practice", "study", "khan", "youtube"}
# Keywords whose first word triggers the class-detail report; whatever
# follows is treated as the class name to fuzzy-match.
ASSIGNMENTS_KEYWORDS = {"assignments", "class"}
HELP_KEYWORDS = {"", "help", "?", "hi", "hello", "menu", "start"}


def handler(event, context):  # noqa: ARG001
    cfg = load_config()

    # ---- 1. decode body ----
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")

    # ---- 2. verify Twilio signature ----
    # Twilio signs every webhook request. If the header is missing or wrong,
    # someone else is hitting our URL — reject.
    if not _verify_twilio_signature(event, raw, cfg.twilio_auth_token):
        log.warning("Twilio signature verification failed; dropping request.")
        return {"statusCode": 403, "body": "forbidden"}

    # ---- 3. parse form params ----
    params = dict(parse_qsl(raw, keep_blank_values=True))
    from_number = params.get("From", "")
    keyword = (params.get("Body") or "").strip().lower()
    log.info("Inbound from %s: %r", from_number, keyword)

    # ---- 4. dispatch ----
    try:
        reply = _dispatch(cfg, keyword)
    except Exception:
        log.error("Dispatch failed:\n%s", traceback.format_exc())
        reply = "⚠️ school-pulse hit an error fetching that. Check CloudWatch logs."

    # ---- 5. send the reply back via Twilio ----
    # We use the Messages API rather than TwiML, so we can send multi-line
    # replies cleanly. Reply goes to the same number that messaged us.
    # `reply == None` means the dispatcher already sent its own message
    # (e.g. the tutoring engine WhatsApps the recommendation directly)
    # so a webhook ack would just clutter the chat.
    if reply is not None:
        wa = WhatsAppClient(
            account_sid=cfg.twilio_account_sid,
            auth_token=cfg.twilio_auth_token,
            from_number=cfg.twilio_from_number,
        )
        try:
            wa.send_text(to=from_number, body=reply)
        except Exception:
            log.error("Reply send failed:\n%s", traceback.format_exc())

    # Twilio doesn't care about our response body when we're not using TwiML,
    # but it expects a 2xx so it doesn't retry.
    return {"statusCode": 200, "body": ""}


# ---------- keyword routing ----------

def _dispatch(cfg, keyword: str) -> str | None:
    # Strip the optional "show " prefix so "show assignments chem" and
    # "assignments chem" both work. "help me" → first_word "help".
    text = keyword.removeprefix("show ").strip() if keyword else ""
    parts = text.split(maxsplit=1)
    first_word = parts[0] if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if first_word in HELP_KEYWORDS:
        return HELP_TEXT

    known = (
        GRADES_KEYWORDS | DAILY_KEYWORDS | DUE_KEYWORDS
        | CLASSES_KEYWORDS | ASSIGNMENTS_KEYWORDS | OUTSTANDING_KEYWORDS
        | CATCHUP_KEYWORDS | TUTORING_KEYWORDS
    )
    if first_word not in known:
        return f"Didn't recognise {keyword!r}.\n\n{HELP_TEXT}"

    if first_word in ASSIGNMENTS_KEYWORDS and not rest:
        return (
            "Which class? Text e.g. \"assignments chemistry\".\n\n"
            "Use \"classes\" to see what's enrolled."
        )

    # Tutoring runs the same Lambda handler the daily schedule uses;
    # it WhatsApps the recommendation directly, so we return None to
    # suppress the webhook's own ack reply.
    if first_word in TUTORING_KEYWORDS:
        return _run_tutoring(cfg)

    moodle = MoodleClient(cfg.moodle_base_url)
    session = moodle.login(cfg.moodle_username, cfg.moodle_password)

    if first_word in GRADES_KEYWORDS:
        return build_weekly_report(moodle, session, cfg).body
    if first_word in DAILY_KEYWORDS:
        return build_daily_report(moodle, session, cfg).body
    if first_word in DUE_KEYWORDS:
        return build_due_only_report(moodle, session, cfg).body
    if first_word in CLASSES_KEYWORDS:
        return build_classes_report(moodle, session, cfg).body
    if first_word in OUTSTANDING_KEYWORDS:
        return build_outstanding_report(moodle, session, cfg).body
    if first_word in CATCHUP_KEYWORDS:
        # Translation is optional — only attempted if Bedrock + the
        # translations table are wired up. Webhook degrades gracefully
        # to original-language names if the translator can't load.
        translator = _maybe_load_translator()
        return build_catchup_report(moodle, session, cfg, translator=translator).body
    if first_word in ASSIGNMENTS_KEYWORDS:
        return build_class_assignments_report(moodle, session, cfg, rest).body

    # Unreachable; the early-exit above already covered the unknown case.
    return HELP_TEXT


def _maybe_load_translator():
    """
    Best-effort: build a Translator if Bedrock + DynamoDB are
    available (Lambda env). On any error (no permissions, table not
    deployed, model not enabled) return None and let the report
    render assignment names in their original language.
    """
    try:
        from translator import Translator
        return Translator()
    except Exception as e:
        log.info("Translator unavailable, rendering names as-is: %s", e)
        return None


def _run_tutoring(cfg) -> str | None:
    """
    Invoke the tutoring Lambda handler in-process. It WhatsApps the
    recommendation itself, so on success we return None (don't send
    a separate webhook ack). On non-success states we return a short
    explanation since the user explicitly asked.
    """
    # Local import keeps the webhook cold-start light when no tutoring
    # keyword is in play (tutoring_recs pulls in DynamoDB stores).
    from tutoring_recs import handler as tutoring_handler

    try:
        result = tutoring_handler({}, None) or {}
    except Exception:
        log.error("Tutoring run failed:\n%s", traceback.format_exc())
        return "⚠️ Tried to find practice ideas but hit an error. Check CloudWatch logs."

    action = result.get("action")
    if action == "sent":
        return None
    if action == "no_weak_items":
        return (
            f"✓ {cfg.student_first_name} doesn't have any grades below the weak "
            "threshold right now — nothing to practice."
        )
    if action == "all_on_cooldown":
        return (
            "Already covered all the currently-weak topics in the last 14 days "
            "(or the grades have improved enough to skip). Nothing to send today."
        )
    if action == "no_links":
        q = result.get("query") or ""
        return (
            f"Found a weak topic but no tutorial links for: {q!r}. "
            "Try again tomorrow or pick another keyword."
        )
    return "Tutoring run finished — check messages."


# ---------- Twilio signature verification ----------
#
# Per https://www.twilio.com/docs/usage/webhooks/webhooks-security:
#   payload = full_url + concat(sorted(key+value for each POST param))
#   expected = base64(HMAC-SHA1(auth_token, payload))
#   compare against X-Twilio-Signature header
#

def _verify_twilio_signature(event: dict, raw_body: str, auth_token: str) -> bool:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    sig = headers.get("x-twilio-signature")
    if not sig:
        log.warning("signature check: no X-Twilio-Signature header on request")
        return False
    if not auth_token:
        log.warning("signature check: auth_token is empty in loaded config")
        return False

    # Reconstruct the URL Twilio used. API Gateway HTTP API v2 puts the
    # host in the Host header and the path in rawPath. Twilio always
    # hits us over HTTPS via API Gateway, so scheme is fixed.
    host = headers.get("host") or ""
    path = event.get("rawPath") or event.get("requestContext", {}).get("http", {}).get("path", "")
    query = event.get("rawQueryString") or ""
    url = f"https://{host}{path}"
    if query:
        url += f"?{query}"

    # Try the URL exactly as reconstructed AND with a trailing slash
    # variant — some Twilio webhook configs end in / and the signature
    # is computed against that exact string.
    candidate_urls = [url]
    if url.endswith("/"):
        candidate_urls.append(url.rstrip("/"))
    else:
        candidate_urls.append(url + "/")

    pairs = sorted(parse_qsl(raw_body, keep_blank_values=True))
    suffix = "".join(k + v for k, v in pairs)

    for u in candidate_urls:
        payload = u + suffix
        expected = base64.b64encode(
            hmac.new(auth_token.encode("utf-8"), payload.encode("utf-8"), hashlib.sha1).digest()
        ).decode("ascii")
        if hmac.compare_digest(sig, expected):
            log.info("signature check: matched against %r", u)
            return True

    # Diagnostic: show only fingerprints of the secrets so logs are safe.
    log.warning(
        "signature check FAILED. url=%r alt=%r received_sig=%r... expected_sig_first=%r... "
        "auth_token_fp=%s body_len=%d n_form_pairs=%d",
        candidate_urls[0], candidate_urls[1] if len(candidate_urls) > 1 else None,
        sig[:8],
        expected[:8],
        f"{auth_token[:4]}...{auth_token[-4:]}({len(auth_token)})" if auth_token else "(empty)",
        len(raw_body),
        len(pairs),
    )
    return False
