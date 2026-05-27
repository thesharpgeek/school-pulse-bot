"""
Send a single test WhatsApp message via Twilio.

Useful to confirm:
  * your Twilio Account SID + Auth Token work
  * the From number is correct
  * your destination has joined the Twilio sandbox (you should have
    texted "join <two-words>" to +1 415 523 8886 from your phone)

Usage:
  python3 scripts/send_test_whatsapp.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("SCHOOL_PULSE_LOCAL_SECRETS", str(ROOT / "secrets.local.json"))

from common import load_config  # noqa: E402
from whatsapp_client import WhatsAppClient  # noqa: E402


def main() -> int:
    cfg = load_config()
    wa = WhatsAppClient(
        account_sid=cfg.twilio_account_sid,
        auth_token=cfg.twilio_auth_token,
        from_number=cfg.twilio_from_number,
    )
    print(f"Sending test message to {cfg.whatsapp_recipient} ...")
    resp = wa.send_text(
        to=cfg.whatsapp_recipient,
        body="✅ school-pulse test message — wiring works.",
    )
    print("Response sid:", resp.get("sid"), "status:", resp.get("status"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
