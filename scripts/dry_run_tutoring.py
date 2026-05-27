"""
Dry-run the tutoring recommendation pipeline locally.

Runs the same logic the deployed Lambda runs, but:
  * No DynamoDB writes — there's no recommendation history, so every
    weak item is treated as "first time recommended."
  * No WhatsApp send — the message body is just printed to stdout.
  * The YouTube search DOES hit the real API (using the
    youtube_api_key from secrets.local.json — see README Stream C).
    Khan Academy content surfaces via the YT channel allowlist
    rather than a separate API.

Usage:
    python3 scripts/dry_run_tutoring.py            # picks the worst weak item
    python3 scripts/dry_run_tutoring.py --list     # lists ALL weak items, doesn't search

This is the easy way to confirm:
    - Moodle is returning grade percentages (and they look right)
    - Your YouTube API key works and the channel allowlist is filtering
    - The message wording / formatting reads well before scheduling it daily
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("SCHOOL_PULSE_LOCAL_SECRETS", str(ROOT / "secrets.local.json"))

from common import _short_course_name, load_config  # noqa: E402
from content_search import find_tutorials  # noqa: E402
from moodle_client import MoodleClient  # noqa: E402
from tutoring_recs import _build_search_query, _format_message  # noqa: E402


def main(argv: list[str]) -> int:
    cfg = load_config()
    threshold = float(os.environ.get("TUTORING_WEAK_THRESHOLD", "75"))
    list_only = "--list" in argv

    print(f"Connecting to {cfg.moodle_base_url} as {cfg.moodle_username} ...")
    moodle = MoodleClient(cfg.moodle_base_url)
    session = moodle.login(cfg.moodle_username, cfg.moodle_password)
    print(f"  ✓ Logged in as {session.fullname} (userid={session.userid})\n")

    courses = moodle.list_courses(session)
    course_by_id = {c.id: c for c in courses}

    weak = []
    skipped_zero = 0
    for c in courses:
        items = moodle.get_grade_items(session, c.id)
        for it in items:
            if it.percentage is None:
                continue
            # Match the Lambda: 0% means "didn't try", not "doesn't
            # understand". Those go to the catchup report, not tutoring.
            if it.percentage <= 0:
                skipped_zero += 1
                continue
            if it.percentage < threshold:
                weak.append(it)
    weak.sort(key=lambda it: it.percentage or 0)

    print("=" * 60)
    print(f"WEAK ITEMS (0 < grade < {threshold:g}%) — {len(weak)} total"
          f"  (skipped {skipped_zero} item(s) at 0% — see catchup report)")
    print("=" * 60)
    for it in weak:
        c = course_by_id.get(it.course_id)
        cname = _short_course_name(c) if c else f"course {it.course_id}"
        print(f"  {it.percentage or 0:5.1f}%   {cname:30s}  {it.name}")
    print()

    if not weak:
        print("No weak items — tutoring engine would do nothing today.")
        return 0
    if list_only:
        return 0

    chosen = weak[0]
    course = course_by_id.get(chosen.course_id)
    course_label = _short_course_name(course) if course else f"course {chosen.course_id}"

    # Preview translation if the user has TRANSLATIONS_TABLE_NAME set
    # in their env (i.e. they've deployed the new template). Otherwise
    # we just use the original name — the Lambda will translate at
    # runtime once it's deployed.
    english_name = chosen.name
    if os.environ.get("TRANSLATIONS_TABLE_NAME"):
        try:
            from translator import Translator
            english_name = Translator().translate_names([chosen.name]).get(chosen.name) or chosen.name
        except Exception as e:
            print(f"(translator unavailable locally: {e})\n")

    query = _build_search_query(english_name, course_label)

    print("=" * 60)
    print(f"PICKED: {chosen.name!r} in {course_label} ({chosen.percentage:.1f}%)")
    if english_name != chosen.name:
        print(f"ENGLISH:      {english_name!r}")
    print(f"SEARCH QUERY: {query!r}")
    print(f"YOUTUBE KEY:  {'set' if cfg.youtube_api_key else 'NOT set'}")
    print("=" * 60)
    print()

    links = find_tutorials(query, youtube_api_key=cfg.youtube_api_key, max_results=3)
    print(f"FOUND {len(links)} link(s):")
    for l in links:
        print(f"  • [{l.source}] {l.channel}: {l.title}")
        print(f"    {l.url}")
    print()

    if not links:
        print("(no links — would not send a message)")
        return 0

    print("=" * 60)
    print("MESSAGE THAT WOULD BE SENT VIA WHATSAPP")
    print("=" * 60)
    body = _format_message(
        cfg, chosen, course_label, links,
        cooldown_days=int(os.environ.get("TUTORING_MIN_COOLDOWN_DAYS", "14")),
        repeat=False,
        english_name=english_name if english_name != chosen.name else None,
    )
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
