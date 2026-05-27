"""
Run the report generation locally — WITHOUT sending WhatsApp messages —
to confirm the Moodle login and data extraction work before you spend
money on AWS / Twilio.

Setup:
  1. Create /Users/jessica.eliason/Documents/Claude/Projects/school-pulse/secrets.local.json
     (see README "Test locally before deploying" for the full shape).
     For just verifying Moodle, the twilio_* fields can be placeholders.
  2. From the project root, run:
       python3 scripts/test_locally.py            # all three reports
       python3 scripts/test_locally.py grades     # only the keyword router result
       python3 scripts/test_locally.py today
       python3 scripts/test_locally.py due
       python3 scripts/test_locally.py help

This script prints the report bodies to stdout so you can see exactly
what would be sent to WhatsApp. The keyword path uses the same
dispatcher the deployed Lambda webhook uses, so it's a faithful
preview of the ad-hoc texting feature.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Add src/ to import path so this script can run from project root.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("SCHOOL_PULSE_LOCAL_SECRETS", str(ROOT / "secrets.local.json"))

from common import (  # noqa: E402
    build_catchup_report,
    build_daily_report,
    build_due_only_report,
    build_weekly_report,
    load_config,
)
from moodle_client import MoodleClient  # noqa: E402
from webhook import _dispatch  # noqa: E402


def main(argv: list[str]) -> int:
    cfg = load_config()

    # If a keyword was passed, just exercise the webhook dispatcher and
    # print whatever it would have texted back. No need to log into
    # Moodle for "help" etc., the dispatcher handles that.
    if len(argv) > 1:
        keyword = " ".join(argv[1:]).strip().lower()
        first_word = keyword.split()[0] if keyword.split() else ""
        if first_word in {"tutoring", "tutor", "practice", "study", "khan", "youtube"}:
            print(
                "The tutoring keyword needs DynamoDB access (not available locally).\n"
                "Use scripts/dry_run_tutoring.py instead — it skips DynamoDB and\n"
                "prints exactly what would be sent to WhatsApp:\n\n"
                "    python3 scripts/dry_run_tutoring.py\n"
                "    python3 scripts/dry_run_tutoring.py --list   # just list weak items\n"
            )
            return 0
        print(f"Simulating inbound text: {keyword!r}\n")
        print("=" * 60)
        print(f"REPLY for keyword {keyword!r}")
        print("=" * 60)
        reply = _dispatch(cfg, keyword)
        print(reply if reply is not None else "(no webhook reply — handler sent its own message)")
        return 0

    print(f"Connecting to {cfg.moodle_base_url} as {cfg.moodle_username} ...")
    client = MoodleClient(cfg.moodle_base_url)
    session = client.login(cfg.moodle_username, cfg.moodle_password)
    print(f"  ✓ Logged in as {session.fullname} (userid={session.userid})")
    print()

    print("=" * 60)
    print("DAILY REPORT (what would be sent via WhatsApp at 7 AM)")
    print("=" * 60)
    daily = build_daily_report(client, session, cfg)
    print(daily.body)
    print()
    print(f"[stats] completion {daily.completion_pct}% ({daily.completed}/{daily.total}), "
          f"{len(daily.due_today)} due today, {len(daily.due_this_week)} this week")
    print()

    print("=" * 60)
    print("DUE-ONLY REPORT (what 'due' keyword would reply with)")
    print("=" * 60)
    due_only = build_due_only_report(client, session, cfg)
    print(due_only.body)
    print()

    print("=" * 60)
    print("CATCHUP REPORT (what 'catchup'/'overdue' keyword would reply with)")
    print("=" * 60)
    # No translator passed locally — this would normally come from the
    # Lambda's webhook helper. The report still works, just without
    # the English subtitle on Spanish names. Use dry_run_tutoring.py
    # if you want to preview translation specifically.
    catchup = build_catchup_report(client, session, cfg)
    print(catchup.body)
    print()
    print(f"[stats] {catchup.total} catchup item(s) across {len(catchup.by_course)} class(es)")
    print()

    print("=" * 60)
    print("WEEKLY REPORT (what would be sent via WhatsApp Sunday 7 PM)")
    print("=" * 60)
    weekly = build_weekly_report(client, session, cfg)
    print(weekly.body)
    print()
    print(f"[stats] {len(weekly.courses)} enrolled courses")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
