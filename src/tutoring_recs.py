"""
AWS Lambda entry point: daily tutoring recommendation.

Once a day (default 4 PM in the report timezone, the quiet pre-homework
window) we:

  1. Pull every graded item across every enrolled course.
  2. Filter to items below the "weak" threshold (default 75%).
  3. Apply state:
       - Skip topics already marked resolved.
       - Mark resolved + skip if the grade improved by ≥
         TUTORING_IMPROVEMENT_POINTS since we first recommended.
       - Skip topics whose last recommendation was within the
         cooldown window (default 14 days).
  4. Pick the WORST remaining item (lowest grade %) — one per day.
  5. Search Khan Academy + the curated YouTube allowlist for tutorials
     on the topic.
  6. WhatsApp the parent ONE message with 2-3 curated links.
  7. Persist the recommendation so we honour the cooldown next time
     and can detect "did the grade improve?" tomorrow.

Sends nothing if the student has no weak items, or all weak items are
already resolved / on cooldown — silence is the design here, "no news
is good news" beats spam.
"""

from __future__ import annotations

import logging
import os
import re
import traceback
from datetime import date, datetime
from zoneinfo import ZoneInfo

from common import _short_course_name, load_config
from content_search import TutorialLink, find_tutorials
from moodle_client import GradeItem, MoodleClient
from tutoring_store import TutoringState, TutoringStore
from whatsapp_client import WhatsAppClient

log = logging.getLogger()
log.setLevel(logging.INFO)


def handler(event, context):  # noqa: ARG001
    cfg = load_config()
    threshold = float(os.environ.get("TUTORING_WEAK_THRESHOLD", "75"))
    cooldown_days = int(os.environ.get("TUTORING_MIN_COOLDOWN_DAYS", "14"))
    improvement_pts = float(os.environ.get("TUTORING_IMPROVEMENT_POINTS", "5"))

    tz = ZoneInfo(cfg.timezone)
    today_iso = datetime.now(tz).strftime("%Y-%m-%d")
    today_d = datetime.now(tz).date()

    log.info(
        "Tutoring run for %s (threshold=%s%%, cooldown=%sd, improvement=%spts)",
        cfg.student_first_name, threshold, cooldown_days, improvement_pts,
    )

    moodle = MoodleClient(cfg.moodle_base_url)
    session = moodle.login(cfg.moodle_username, cfg.moodle_password)

    courses = moodle.list_courses(session)
    course_by_id = {c.id: c for c in courses}

    # Parallel fetch — same wall-time guarantees as the catchup keyword.
    grade_items_by_course = moodle.get_grade_items_for_courses(
        session, [c.id for c in courses]
    )
    weak: list[GradeItem] = []
    for c in courses:
        for it in grade_items_by_course.get(c.id, []):
            if it.percentage is None:
                continue
            # Skip 0% entirely. A 0% means "didn't try" / "didn't
            # submit" — it's a missed-deadline / motivation issue,
            # not a knowledge gap. Recommending Khan Academy for
            # "you didn't do the homework" is the wrong intervention;
            # those items surface via the `catchup` keyword instead
            # so the parent can talk to the teacher.
            if it.percentage <= 0:
                continue
            if it.percentage < threshold:
                weak.append(it)

    log.info("Weak items found: %d (excluding 0%% \"didn't try\" items)", len(weak))
    if not weak:
        return {"ok": True, "action": "no_weak_items"}

    weak.sort(key=lambda it: it.percentage or 0)

    store = TutoringStore()
    chosen, chosen_state = _pick_candidate(
        weak, store, today_d, cooldown_days, improvement_pts, today_iso,
    )
    if chosen is None:
        log.info("All weak items are resolved or on cooldown — nothing to send today.")
        return {"ok": True, "action": "all_on_cooldown"}

    course = course_by_id.get(chosen.course_id)
    course_label = _short_course_name(course) if course else f"course {chosen.course_id}"

    # Translate Spanish names to English BEFORE we build the search
    # query — searching YouTube for "Pretérito vs Imperfecto" returns
    # different results than "Spanish preterite vs imperfect tense"
    # and the latter is much more likely to surface curated tutorials.
    english_name = chosen.name
    try:
        from translator import Translator
        t = Translator()
        english_name = t.translate_names([chosen.name]).get(chosen.name) or chosen.name
    except Exception as e:
        log.info("Translator unavailable for tutoring (%s) — using original name", e)

    query = _build_search_query(english_name, course_label)
    log.info(
        "Picked %r (%.1f%%) in %s — search query %r%s",
        chosen.name, chosen.percentage or 0, course_label, query,
        f" (translated from {chosen.name!r})" if english_name != chosen.name else "",
    )

    links = find_tutorials(query, youtube_api_key=cfg.youtube_api_key, max_results=3)
    if not links:
        log.warning("No tutorial links found for %r — skipping send.", query)
        return {"ok": True, "action": "no_links", "query": query}

    body = _format_message(
        cfg, chosen, course_label, links, cooldown_days,
        repeat=chosen_state is not None,
        english_name=english_name if english_name != chosen.name else None,
    )
    log.info("Tutoring message body:\n%s", body)

    wa = WhatsAppClient(
        account_sid=cfg.twilio_account_sid,
        auth_token=cfg.twilio_auth_token,
        from_number=cfg.twilio_from_number,
    )
    wa.send_text(to=cfg.whatsapp_recipient, body=body)

    store.upsert_recommendation(
        item_id=chosen.item_id,
        course_id=chosen.course_id,
        course_name=course_label,
        item_name=chosen.name,
        current_pct=chosen.percentage or 0.0,
        date_iso=today_iso,
        links=[{"title": l.title, "url": l.url, "source": l.source} for l in links],
    )

    return {
        "ok": True,
        "action": "sent",
        "topic": chosen.name,
        "course": course_label,
        "grade_pct": chosen.percentage,
        "n_links": len(links),
    }


# ---------------- candidate selection ----------------

def _pick_candidate(
    weak: list[GradeItem],
    store: TutoringStore,
    today: date,
    cooldown_days: int,
    improvement_pts: float,
    today_iso: str,
) -> tuple[GradeItem | None, TutoringState | None]:
    """
    Walk the weak items worst-first. Mark improvements as resolved
    in the store as we go (so they self-heal even if we never pick
    them). Return the first item that's eligible for a fresh
    recommendation today.
    """
    for it in weak:
        state = store.get(it.item_id)
        if state is None:
            return it, None
        if state.resolved:
            continue

        # Did the grade improve enough since the FIRST recommendation?
        # Using `initial_pct` (not last_pct) means a kid bouncing
        # around 60-65% won't keep "almost-resolving" each cycle.
        if it.percentage is not None and it.percentage >= state.initial_pct + improvement_pts:
            log.info(
                "%s improved %.1f%% → %.1f%% — marking resolved.",
                it.name, state.initial_pct, it.percentage,
            )
            store.mark_resolved(it.item_id, today_iso, it.percentage)
            continue

        # On cooldown?
        if state.last_recommended:
            try:
                last_d = date.fromisoformat(state.last_recommended)
                if (today - last_d).days < cooldown_days:
                    continue
            except ValueError:
                # Bad/missing date string — treat as off cooldown.
                pass

        return it, state

    return None, None


# ---------------- search query construction ----------------

# Common Moodle name-decoration we want stripped before searching.
_PREFIX_NUM_RE = re.compile(r"^\s*\d+(?:\.\d+)*(?:\s*\([^)]+\))?\s*[:\-]?\s*", re.IGNORECASE)
_TYPE_PREFIX_RE = re.compile(
    r"^(ASSIGNMENT|ASIGNACI[ÓO]N|PROYECTO|HABLA|LESSON|PRACTICE|SUBMIT|EXTRA CREDIT|"
    r"CR[ÉE]DITO EXTRA|QUIZ):\s*",
    re.IGNORECASE,
)
_DUE_PAREN_RE = re.compile(r"\s*\((?:Due|Fecha)\s[^)]*\)\s*", re.IGNORECASE)
_TRAILING_VERB_RE = re.compile(r"\s+(is\s+due|closes)\s*$", re.IGNORECASE)


def _build_search_query(item_name: str, course_label: str) -> str:
    """Strip Moodle decoration and combine with a course-subject hint."""
    name = item_name
    name = _DUE_PAREN_RE.sub(" ", name)
    name = _TRAILING_VERB_RE.sub("", name)
    name = _PREFIX_NUM_RE.sub("", name)
    name = _TYPE_PREFIX_RE.sub("", name)
    name = re.sub(r"\s{2,}", " ", name).strip()
    subject = _subject_hint(course_label)
    if subject and subject.lower() not in name.lower():
        return f"{name} {subject}"
    return name


def _subject_hint(course_label: str) -> str:
    """Boil a verbose Moodle course name down to one or two subject words."""
    s = course_label.lower()
    if "math" in s:
        return "math"
    if "english" in s or "lit" in s:
        return "english"
    if "earth" in s or "science" in s or "biology" in s or "chem" in s or "physics" in s:
        return "science"
    if "spanish" in s or "español" in s:
        return "spanish"
    if "history" in s or "social studies" in s:
        return "history"
    if "ukulele" in s or "music" in s:
        return "ukulele"
    if "film" in s:
        return "film studies"
    if "sport" in s or "lifetime" in s or "pe " in s or "physical educ" in s:
        return "physical education"
    return ""


# ---------------- message formatting ----------------

def _format_message(
    cfg, item: GradeItem, course_label: str,
    links: list[TutorialLink], cooldown_days: int,
    *, repeat: bool, english_name: str | None = None,
) -> str:
    pct = round(item.percentage or 0)
    header_verb = "Still struggling on" if repeat else "Recently graded"
    lines = [
        f"📚 Practice idea for {cfg.student_first_name} today",
        "",
        f"{header_verb} \"{item.name}\" in {course_label} — {pct}%.",
    ]
    if english_name:
        lines.append(f"  (English: {english_name})")
    lines.append("")
    for link in links:
        lines.append(f"• {link.channel}: {link.title}")
        lines.append(f"  {link.url}")
        lines.append("")
    lines.append(
        f"I'll skip this topic for at least {cooldown_days} days "
        f"(or until the grade improves)."
    )
    return "\n".join(lines).rstrip()
