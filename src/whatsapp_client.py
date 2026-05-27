"""
Twilio WhatsApp client.

Sends WhatsApp messages via Twilio's Messages API. For school-pulse
we use the **Twilio Sandbox for WhatsApp**, which means:

  * No Meta business verification required.
  * Free-form text messages work (you don't have to pre-register
    templates with Meta).
  * The recipient first opts in by texting a join code to Twilio's
    sandbox number — e.g. "join lazy-dog" to +1 415 523 8886.
  * WhatsApp's 24-hour customer-service-window rule is still applied:
    if the parent hasn't messaged the bot in the last 24 hours, the
    scheduled report may be blocked. Easiest workaround for personal
    use is to text any reply back to the bot once a week.

Reference:
  https://www.twilio.com/docs/whatsapp/api
  https://www.twilio.com/docs/whatsapp/sandbox
"""

from __future__ import annotations

import base64
import json
import logging
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlencode

log = logging.getLogger(__name__)


class WhatsAppError(RuntimeError):
    pass


@dataclass
class WhatsAppClient:
    """
    Auth:
        account_sid — your Twilio Account SID (starts with "AC...").
        auth_token  — your Twilio Auth Token (rotate this in the
                      Twilio console if you ever leak it).
        from_number — the Twilio WhatsApp sender, in the form
                      "whatsapp:+14155238886". For the sandbox this
                      is +1 415 523 8886. For a purchased number,
                      use whatever you bought.
    """
    account_sid: str
    auth_token: str
    from_number: str
    timeout: int = 30

    @property
    def messages_url(self) -> str:
        return f"https://api.twilio.com/2010-04-01/Accounts/{self.account_sid}/Messages.json"

    # ---------------- send ----------------

    # Twilio enforces a 1600-character body limit on the sandbox WhatsApp
    # channel (error 21617 — "concatenated message body exceeds the 1600
    # character limit"), even though Meta's actual WhatsApp limit is 4096.
    # We pick a slightly smaller chunk so the "(N/M)" suffix we append
    # still fits comfortably inside the limit.
    MAX_BODY = 1500

    def send_text(self, to: str, body: str) -> list[dict]:
        """
        Send a free-form WhatsApp text message.

        `to` can be either a plain phone number ("15551234567",
        "+1 555 123 4567") or the full Twilio form ("whatsapp:+15551234567")
        — both are normalised.

        Within the WhatsApp sandbox, this works without any template
        approval as long as the recipient has joined the sandbox.

        If `body` exceeds the Twilio sandbox 1600-character limit we
        split it into multiple sequential messages on line boundaries
        and label each chunk "(part N/M)" so the reader can reassemble.
        Returns the list of Twilio response objects (one per chunk).
        """
        chunks = _split_for_whatsapp(body, self.MAX_BODY)
        responses: list[dict] = []
        for i, chunk in enumerate(chunks, start=1):
            label = f"(part {i}/{len(chunks)})\n" if len(chunks) > 1 else ""
            payload = {
                "From": _normalize_whatsapp(self.from_number),
                "To": _normalize_whatsapp(to),
                "Body": label + chunk,
            }
            responses.append(self._post(payload))
        return responses

    # Alias so existing call sites that previously used templates
    # can switch to plain text without renaming. The signature is
    # kept compatible enough that we just stringify the params and
    # send them — useful only if you later wire up Content Templates.
    def send_template(self, to: str, template_name: str, language: str = "en_US",
                      body_params: list[str] | None = None) -> dict:
        raise NotImplementedError(
            "Templates aren't used in the Twilio-sandbox path. "
            "Use send_text instead."
        )

    # ---------------- transport ----------------

    def _post(self, payload: dict) -> dict:
        body = urlencode(payload).encode()
        creds = f"{self.account_sid}:{self.auth_token}".encode()
        req = urllib.request.Request(
            self.messages_url,
            data=body,
            headers={
                "Authorization": "Basic " + base64.b64encode(creds).decode(),
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "school-pulse/1.0",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                resp = json.loads(r.read().decode("utf-8"))
                log.info(
                    "Twilio send OK: sid=%s status=%s",
                    resp.get("sid"), resp.get("status"),
                )
                return resp
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            # Twilio returns helpful JSON error bodies with code + message.
            try:
                err_json = json.loads(err_body)
                msg = f"{err_json.get('code')} - {err_json.get('message')}"
            except Exception:
                msg = err_body[:300]
            log.error("Twilio HTTP %s: %s", e.code, msg)
            raise WhatsAppError(f"Twilio API HTTP {e.code}: {msg}") from e
        except urllib.error.URLError as e:
            raise WhatsAppError(f"Network error sending WhatsApp: {e}") from e


def _split_for_whatsapp(body: str, max_len: int) -> list[str]:
    """
    Split `body` into chunks no longer than `max_len`, preferring to
    break on newlines so we don't slice through a list bullet.

    For school-pulse messages this nearly always produces one chunk; the
    weekly grade report can run long when there are many enrolled
    courses with verbose names, in which case we fall back to splitting
    on the last newline that fits.
    """
    if len(body) <= max_len:
        return [body]

    chunks: list[str] = []
    remaining = body
    while len(remaining) > max_len:
        cut = remaining.rfind("\n", 0, max_len)
        if cut <= 0:
            # No newline within the window — fall back to a hard slice.
            cut = max_len
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def _normalize_whatsapp(value: str) -> str:
    """
    Twilio expects WhatsApp endpoints in the form 'whatsapp:+E164'.

      "15551234567"          → "whatsapp:+15551234567"
      "+1 (555) 123-4567"    → "whatsapp:+15551234567"
      "whatsapp:+15551234567" → unchanged
    """
    value = value.strip()
    if value.startswith("whatsapp:"):
        return value
    digits = "".join(ch for ch in value if ch.isdigit())
    if not digits:
        raise ValueError(f"Invalid phone number: {value!r}")
    return f"whatsapp:+{digits}"
