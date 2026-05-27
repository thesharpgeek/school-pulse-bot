"""
Shared utilities for the Lambda handlers:
  * loading secrets from AWS Secrets Manager
  * configuring logging
  * generating the report bodies (so both Lambda handlers AND the
    local test script can produce identical output without a live
    WhatsApp send).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from moodle_client import (
    Assignment,
    CalendarEvent,
    Course,
    MoodleClient,
    MoodleSession,
)


log = logging.getLogger()
log.setLevel(logging.INFO)


# ---------- config / secrets ----------

@dataclass
class Config:
    moodle_base_url: str
    moodle_username: str
    moodle_password: str
    twilio_account_sid: str
    twilio_auth_token: str
    twilio_from_number: str            # e.g. "whatsapp:+14155238886" (sandbox)
    whatsapp_recipient: str            # parent's number, any format — client normalises
    student_first_name: str
    timezone: str = "America/Los_Angeles"
    youtube_api_key: str = ""          # optional; absent → tutoring engine uses Khan only


def load_config() -> Config:
    """
    On Lambda we read secrets from AWS Secrets Manager. Locally we
    fall back to a JSON file at ./secrets.local.json (gitignored).
    """
    secret_id = os.environ.get("SCHOOL_PULSE_SECRET_ID")
    if secret_id:
        # Imported lazily so the local test script doesn't need boto3.
        import boto3  # type: ignore
        sm = boto3.client("secretsmanager")
        raw = sm.get_secret_value(SecretId=secret_id)["SecretString"]
        data = json.loads(raw)
    else:
        path = os.environ.get("SCHOOL_PULSE_LOCAL_SECRETS", "secrets.local.json")
        with open(path) as f:
            data = json.load(f)

    return Config(
        moodle_base_url=data["moodle_base_url"],
        moodle_username=data["moodle_username"],
        moodle_password=data["moodle_password"],
        twilio_account_sid=data["twilio_account_sid"],
        twilio_auth_token=data["twilio_auth_token"],
        twilio_from_number=data["twilio_from_number"],
        whatsapp_recipient=data["whatsapp_recipient"],
        student_first_name=os.environ.get(
            "STUDENT_FIRST_NAME", data.get("student_first_name", "your student")
        ),
        timezone=os.environ.get(
            "REPORT_TIMEZONE", data.get("timezone", "America/Los_Angeles")
        ),
        youtube_api_key=str(data.get("youtube_api_key") or ""),
    )


# ---------- daily report computation ----------

@dataclass
class DailyReport:
    completion_pct: int        # 0-100
    completed: int
    total: int
    due_today: list[CalendarEvent]
    due_this_week: list[CalendarEvent]
    body: str                  # the full message to send via WhatsApp


def build_daily_report(client: MoodleClient, session: MoodleSession, cfg: Config) -> DailyReport:
    """
    Daily report = assignment completion % over the last 14 days + a
    list of quizzes/tests/assignments due today + the next 7 days.
    """
    tz = ZoneInfo(cfg.timezone)
    now_local = datetime.now(tz)

    courses = client.list_courses(session)
    course_by_id = {c.id: c for c in courses}
    assignments = client.assignments_for_courses(session, [c.id for c in courses])

    # Window: assignments whose due date falls in the last 14 days OR is
    # in the next 24 hours. This gives a fair "is the kid keeping up?"
    # picture without dragging in entire-semester history.
    window_start = (now_local - timedelta(days=14)).timestamp()
    window_end = (now_local + timedelta(days=1)).timestamp()
    in_window = [
        a for a in assignments
        if a.duedate and window_start <= a.duedate <= window_end
    ]
    if in_window:
        client.annotate_submission_status(session, in_window)
        completed = sum(1 for a in in_window if a.submitted or a.graded)
        total = len(in_window)
        pct = round(100 * completed / total)
    else:
        completed = total = pct = 0

    # Upcoming quizzes/tests/assignments.
    events = client.upcoming_events(session, days_ahead=7)
    interesting = [
        ev for ev in events
        if (ev.modulename in {"quiz", "assign"}) and ev.eventtype in {"due", "close", None}
    ]
    interesting.sort(key=lambda e: e.timestart)
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)
    due_today = [
        ev for ev in interesting
        if today_start.timestamp() <= ev.timestart < today_end.timestamp()
    ]
    due_this_week = interesting

    # Human-readable body sent verbatim via WhatsApp.
    lines = [
        f"Daily school update for {cfg.student_first_name} — {now_local.strftime('%a %b %-d')}",
        "",
        f"Assignment completion (last 2 weeks): {completed}/{total} ({pct}%)",
    ]
    if due_today:
        lines += ["", "🚨 Due TODAY:"]
        lines += _render_events_grouped_by_class(due_today, course_by_id, tz)
    later = [ev for ev in due_this_week if ev not in due_today]
    if later:
        lines += ["", "Coming up this week:"]
        lines += _render_events_grouped_by_class(later, course_by_id, tz)
    if not due_today and not later:
        lines += ["", "No quizzes/tests/assignments due in the next 7 days."]

    body = "\n".join(lines)
    return DailyReport(
        completion_pct=pct,
        completed=completed,
        total=total,
        due_today=due_today,
        due_this_week=due_this_week,
        body=body,
    )


# ---------- due-only report (used by webhook "due" keyword) ----------

@dataclass
class DueOnlyReport:
    due_today: list[CalendarEvent]
    due_this_week: list[CalendarEvent]
    body: str


def build_due_only_report(client: MoodleClient, session: MoodleSession, cfg: Config) -> DueOnlyReport:
    """
    Just the upcoming-events portion of the daily report. Reuses
    build_daily_report so the date-window logic stays in one place.
    """
    tz = ZoneInfo(cfg.timezone)
    daily = build_daily_report(client, session, cfg)
    course_by_id = {c.id: c for c in client.list_courses(session)}

    if not daily.due_today and not daily.due_this_week:
        body = "Nothing due in the next 7 days."
        return DueOnlyReport(due_today=[], due_this_week=[], body=body)

    lines = [
        f"Upcoming for {cfg.student_first_name} — "
        f"{datetime.now(tz).strftime('%a %b %-d')}",
        "",
    ]
    if daily.due_today:
        lines.append("🚨 Due TODAY:")
        lines += _render_events_grouped_by_class(daily.due_today, course_by_id, tz)
    others = [ev for ev in daily.due_this_week if ev not in daily.due_today]
    if others:
        if daily.due_today:
            lines.append("")
        lines.append("This week:")
        lines += _render_events_grouped_by_class(others, course_by_id, tz)

    return DueOnlyReport(
        due_today=daily.due_today,
        due_this_week=daily.due_this_week,
        body="\n".join(lines),
    )


# ---------- classes report (used by webhook "classes" keyword) ----------

@dataclass
class ClassesReport:
    courses: list[Course]
    body: str


def build_classes_report(client: MoodleClient, session: MoodleSession, cfg: Config) -> ClassesReport:
    """List the student's currently-enrolled classes."""
    courses = client.list_courses(session)
    courses_sorted = sorted(courses, key=lambda c: _short_course_name(c).lower())

    if not courses_sorted:
        return ClassesReport(courses=[], body="No enrolled classes found.")

    lines = [
        f"{cfg.student_first_name}'s classes ({len(courses_sorted)}):",
        "",
    ]
    for c in courses_sorted:
        lines.append(f"  • {_short_course_name(c)}")
    lines += [
        "",
        "Tip: text \"assignments <class>\" for everything in a class.",
    ]
    return ClassesReport(courses=courses_sorted, body="\n".join(lines))


# ---------- class-assignments report (used by webhook "assignments <class>" keyword) ----------

@dataclass
class ClassAssignmentsReport:
    course: Course | None              # None when nothing matched
    outstanding: list[Assignment]
    submitted: list[Assignment]        # submitted but not yet graded
    graded: list[Assignment]
    body: str


def build_class_assignments_report(
    client: MoodleClient,
    session: MoodleSession,
    cfg: Config,
    class_query: str,
) -> ClassAssignmentsReport:
    """
    Find the course best matching `class_query` and list every assignment
    in it, grouped by submission status with outstanding listed first.

    Matching strategy (case-insensitive):
      1. Exact match against the short display name.
      2. Substring of the short display name.
      3. Substring of the raw fullname or shortname.
    If nothing matches we return a body listing the available classes;
    if multiple match we ask the user to be more specific.
    """
    tz = ZoneInfo(cfg.timezone)
    courses = client.list_courses(session)

    matches = _match_courses(courses, class_query)

    if not matches:
        return _no_match_report(courses, class_query)
    if len(matches) > 1:
        return _ambiguous_match_report(matches, class_query)

    course = matches[0]
    assignments = client.assignments_for_courses(session, [course.id])
    if assignments:
        client.annotate_submission_status(session, assignments)

    outstanding = sorted(
        [a for a in assignments if not a.submitted and not a.graded],
        key=_assignment_due_sort_key,
    )
    submitted = sorted(
        [a for a in assignments if a.submitted and not a.graded],
        key=_assignment_due_sort_key,
    )
    graded = sorted(
        [a for a in assignments if a.graded],
        key=_assignment_due_sort_key,
        reverse=True,
    )

    lines = [f"Assignments — {_short_course_name(course)}", ""]

    if not assignments:
        lines.append("(no assignments found in this class)")
        body = "\n".join(lines)
        return ClassAssignmentsReport(
            course=course, outstanding=[], submitted=[], graded=[], body=body
        )

    if outstanding:
        lines.append(f"OUTSTANDING ({len(outstanding)}):")
        for a in outstanding:
            lines.append(f"  • {_fmt_assignment(a, tz)}")
        lines.append("")
    if submitted:
        lines.append(f"SUBMITTED, awaiting grade ({len(submitted)}):")
        for a in submitted:
            lines.append(f"  • {_fmt_assignment(a, tz)}")
        lines.append("")
    if graded:
        lines.append(f"GRADED ({len(graded)}):")
        for a in graded:
            lines.append(f"  • {_fmt_assignment(a, tz)}")
        lines.append("")

    return ClassAssignmentsReport(
        course=course,
        outstanding=outstanding,
        submitted=submitted,
        graded=graded,
        body="\n".join(lines).rstrip(),
    )


# ---------- outstanding-across-all-classes report (used by webhook "outstanding" keyword) ----------

@dataclass
class OutstandingReport:
    by_course: dict[int, list[Assignment]]
    body: str


def build_outstanding_report(
    client: MoodleClient, session: MoodleSession, cfg: Config
) -> OutstandingReport:
    """
    For every enrolled class, list every assignment that is not yet
    submitted and not yet graded — grouped by class, sorted by due
    date within each class.

    EXCLUDES items past the "Friday of previous week" cutoff: those
    are treated as missed-the-deadline and surface separately via the
    `catchup` keyword. The goal of this report is "what does the student
    still have time to do?", not "what did he miss?". The catchup
    report is the latter.
    """
    tz = ZoneInfo(cfg.timezone)
    cutoff = _overdue_cutoff_date(tz)
    courses = client.list_courses(session)
    course_by_id = {c.id: c for c in courses}

    assignments = client.assignments_for_courses(session, [c.id for c in courses])
    if assignments:
        # Parallelised under the hood — keeps end-to-end time well
        # under Twilio's 15 s webhook timeout even for ~150 items.
        client.annotate_submission_status(session, assignments)

    def _still_active(a: Assignment) -> bool:
        if a.submitted or a.graded:
            return False
        d = _due_date_for_assignment(a, tz)
        # No due date → always active. Due date past cutoff → catchup territory.
        return d is None or d >= cutoff

    outstanding = [a for a in assignments if _still_active(a)]

    by_course: dict[int, list[Assignment]] = {}
    for a in outstanding:
        by_course.setdefault(a.course_id, []).append(a)
    for items in by_course.values():
        items.sort(key=_assignment_due_sort_key)

    if not outstanding:
        body = (
            f"✓ Nothing outstanding for {cfg.student_first_name} — "
            "every assignment is submitted or graded."
        )
        return OutstandingReport(by_course={}, body=body)

    # Surface the most-urgent class first (soonest due date). Classes
    # whose only outstanding items have no due dates sort to the end.
    course_order = sorted(
        by_course.keys(),
        key=lambda cid: _assignment_due_sort_key(by_course[cid][0]),
    )

    lines = [
        f"Outstanding for {cfg.student_first_name} ({len(outstanding)} total):",
        "",
    ]
    for cid in course_order:
        course = course_by_id.get(cid)
        cname = _short_course_name(course) if course else "(unknown class)"
        items = by_course[cid]
        lines.append(f"{cname} ({len(items)}):")
        for a in items:
            lines.append(f"  • {_fmt_assignment(a, tz)}")
        lines.append("")

    return OutstandingReport(by_course=by_course, body="\n".join(lines).rstrip())


# ---------- catchup report (overdue / missed-deadline items) ----------

@dataclass
class CatchupItem:
    course_id: int
    name: str
    name_translated: str | None      # English translation if available; None for non-Spanish
    due_date: date | None
    grade_pct: float | None          # 0.0 if teacher entered a 0; None if just unsubmitted
    cmid: int | None


@dataclass
class CatchupReport:
    by_course: dict[int, list[CatchupItem]]
    body: str
    total: int


def build_catchup_report(
    client: MoodleClient, session: MoodleSession, cfg: Config,
    *, translator=None,
) -> CatchupReport:
    """
    List every item that's past the deadline and not earning credit.

    Inclusion rules (an item appears if EITHER of these is true):
      * the gradebook shows it as 0%, due date is before the cutoff
        (Friday of previous week)  →  teacher entered a zero
      * mod_assign reports it unsubmitted, due date is before the
        cutoff  →  the kid never turned it in and the teacher hasn't
        recorded a 0 yet

    Items appearing in BOTH paths are deduplicated by `cmid`. Items
    without any parseable due date are skipped (we can't tell whether
    they're overdue), erring on the side of "don't generate phantom
    catchup entries."

    `translator` is optional. If provided, Spanish assignment names
    get an English translation rendered as a sub-bullet.
    """
    tz = ZoneInfo(cfg.timezone)
    cutoff = _overdue_cutoff_date(tz)

    courses = client.list_courses(session)
    course_by_id = {c.id: c for c in courses}

    # Pull both data sources in parallel-ish fashion: assignments tell
    # us submission status; grade items tell us actual percentages.
    assignments = client.assignments_for_courses(session, [c.id for c in courses])
    if assignments:
        client.annotate_submission_status(session, assignments)
    by_cmid = {a.cmid: a for a in assignments if a.cmid}

    items: list[CatchupItem] = []
    seen_cmids: set[int] = set()

    # Path 1: zero-graded items from the gradebook. Fan out the
    # per-course gradebook fetches concurrently — the catchup keyword
    # has to stay under the Twilio 15 s webhook timeout, and one
    # `gradereport_user_get_grade_items` call per course at 2-5 s
    # each adds up fast.
    grade_items_by_course = client.get_grade_items_for_courses(
        session, [c.id for c in courses]
    )
    for course in courses:
        for gi in grade_items_by_course.get(course.id, []):
            if gi.percentage is None or gi.percentage > 0:
                continue
            d = _due_date_for_grade_item(gi, by_cmid, tz)
            if d is None or d >= cutoff:
                continue
            if gi.cmid:
                seen_cmids.add(gi.cmid)
            items.append(CatchupItem(
                course_id=course.id,
                name=_clean_assignment_name(gi.name),
                name_translated=None,
                due_date=d,
                grade_pct=gi.percentage,
                cmid=gi.cmid,
            ))

    # Path 2: unsubmitted assignments whose due date is past the cutoff
    # AND we didn't already pick them up from the gradebook. This
    # catches the case where the teacher hasn't yet entered a 0.
    for a in assignments:
        if a.submitted or a.cmid in seen_cmids:
            continue
        d = _due_date_for_assignment(a, tz)
        if d is None or d >= cutoff:
            continue
        items.append(CatchupItem(
            course_id=a.course_id,
            name=_clean_assignment_name(a.name),
            name_translated=None,
            due_date=d,
            grade_pct=0.0 if a.graded else None,
            cmid=a.cmid,
        ))

    # Optional translation pass — done in one batched call so we
    # amortise Bedrock latency across the whole report.
    if translator is not None and items:
        try:
            translations = translator.translate_names([it.name for it in items])
            for it in items:
                t = translations.get(it.name)
                if t and t.lower() != it.name.lower():
                    it.name_translated = t
        except Exception as e:
            # Translation is a polish — never let it break the report.
            log.warning("catchup: translation pass failed (%s); rendering originals only", e)

    if not items:
        body = (
            f"✓ Nothing on {cfg.student_first_name}'s catchup list — "
            f"no missed deadlines older than {cutoff.strftime('%a %b %-d')}."
        )
        return CatchupReport(by_course={}, body=body, total=0)

    by_course: dict[int, list[CatchupItem]] = {}
    for it in items:
        by_course.setdefault(it.course_id, []).append(it)
    for lst in by_course.values():
        # Oldest due date first within each class — those are the
        # ones the kid has had longest to act on.
        lst.sort(key=lambda i: (i.due_date or date.max))

    course_order = sorted(
        by_course.keys(),
        key=lambda cid: _short_course_name(course_by_id[cid]).lower()
        if cid in course_by_id else "zzz",
    )

    lines = [
        f"Catchup list for {cfg.student_first_name} ({len(items)} item"
        f"{'' if len(items) == 1 else 's'}):",
        "",
        f"These are past the deadline. {cfg.student_first_name} should "
        "ask each teacher about",
        "options for late credit (resubmission, makeup work, partial credit).",
        "",
    ]
    for cid in course_order:
        course = course_by_id.get(cid)
        cname = _short_course_name(course) if course else "(unknown class)"
        lst = by_course[cid]
        lines.append(f"{cname} ({len(lst)}):")
        for it in lst:
            when = it.due_date.strftime("%a %b %-d") if it.due_date else "(unknown)"
            grade_tag = ""
            if it.grade_pct is not None and it.grade_pct == 0:
                grade_tag = " — 0% recorded"
            lines.append(f"  • {it.name} — was due {when}{grade_tag}")
            if it.name_translated:
                lines.append(f"      (English: {it.name_translated})")
        lines.append("")

    return CatchupReport(
        by_course=by_course,
        body="\n".join(lines).rstrip(),
        total=len(items),
    )


# ---------- weekly report computation ----------

@dataclass
class WeeklyReport:
    courses: list[Course]
    body: str


def build_weekly_report(client: MoodleClient, session: MoodleSession, cfg: Config) -> WeeklyReport:
    tz = ZoneInfo(cfg.timezone)
    now_local = datetime.now(tz)

    courses = client.grade_overview(session)
    # Sort: graded courses first, alphabetically.
    courses.sort(key=lambda c: (c.grade_formatted is None, c.display_name.lower()))

    lines = [
        f"Weekly grade report for {cfg.student_first_name} — {now_local.strftime('%a %b %-d')}",
        "",
    ]
    for c in courses:
        grade = c.grade_formatted or c.grade_raw or "—"
        lines.append(f"  • {_short_course_name(c)}: {grade}")
    if not courses:
        lines.append("  (no enrolled courses found)")

    body = "\n".join(lines)
    return WeeklyReport(courses=courses, body=body)


# ---------- formatting helpers ----------

def _fmt_event(ev: CalendarEvent, course_by_id: dict[int, Course], tz: ZoneInfo) -> str:
    local = ev.start_dt.astimezone(tz)
    course = course_by_id.get(ev.course_id or 0)
    cname = _short_course_name(course) if course else ""
    kind = {"quiz": "Quiz", "assign": "Assignment"}.get(
        ev.modulename or "", (ev.modulename or "Event").title()
    )
    when = local.strftime("%a %b %-d, %-I:%M %p")
    head = f"{kind}: {_clean_assignment_name(ev.name)}"
    if cname:
        head += f" ({cname})"
    return f"{head} — due {when}"


def _fmt_event_no_course(ev: CalendarEvent, tz: ZoneInfo) -> str:
    """Same as _fmt_event but omits the course parenthetical — for grouped output where the class is already in the section header."""
    local = ev.start_dt.astimezone(tz)
    kind = {"quiz": "Quiz", "assign": "Assignment"}.get(
        ev.modulename or "", (ev.modulename or "Event").title()
    )
    when = local.strftime("%a %b %-d, %-I:%M %p")
    return f"{kind}: {_clean_assignment_name(ev.name)} — due {when}"


def _render_events_grouped_by_class(
    events: list[CalendarEvent],
    course_by_id: dict[int, Course],
    tz: ZoneInfo,
) -> list[str]:
    """
    Group `events` by class and return the rendered lines (no leading
    blank line, no trailing blank line). Within each class, events are
    sorted by due date (soonest first). Classes are sorted by their
    soonest event's due date so the most-urgent class always appears
    on top.
    """
    if not events:
        return []
    by_course: dict[int, list[CalendarEvent]] = {}
    for ev in events:
        by_course.setdefault(ev.course_id or 0, []).append(ev)
    for evs in by_course.values():
        evs.sort(key=lambda e: e.timestart)

    course_order = sorted(
        by_course.keys(),
        key=lambda cid: by_course[cid][0].timestart,
    )

    lines: list[str] = []
    for cid in course_order:
        course = course_by_id.get(cid)
        cname = _short_course_name(course) if course else "(unknown class)"
        lines.append(f"{cname}:")
        for ev in by_course[cid]:
            lines.append(f"  • {_fmt_event_no_course(ev, tz)}")
    return lines


def _short_course_name(course: Course) -> str:
    """Course fullnames are often verbose ("11-ENG-LIT-2025-SPR"). Trim heuristically."""
    name = course.fullname or course.shortname
    if ":" in name:
        name = name.split(":", 1)[1].strip()
    if len(name) > 40:
        name = name[:37] + "…"
    return name


# ---------- assignment formatting / matching ----------

def _fmt_assignment(a: Assignment, tz: ZoneInfo) -> str:
    """One-line representation of an assignment for the class-detail report."""
    name = _clean_assignment_name(a.name)
    if a.duedate:
        local = a.due_dt.astimezone(tz) if a.due_dt else None
        when = local.strftime("%a %b %-d") if local else ""
        return f"{name} — due {when}"
    return name


_HTML_ENTITIES = {
    "&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"', "&#39;": "'",
    "&nbsp;": " ",
}

# Trailing "(Due May 15)" / "(fecha 15 de mayo)" parentheticals — Moodle
# sometimes encodes the due date INTO the assignment name, even though
# we already render the formatted due date right next to it.
_DUE_PAREN_RE = re.compile(
    r"\s*\((?:Due|Fecha(?:\s+de\s+entrega)?|Vence|Cierra|Closes)\b[^)]*\)\s*",
    re.IGNORECASE,
)


# ---------- due-date parsing from assignment names ----------
#
# Some Moodle teachers (notably in the Spanish department) bake the due
# date INTO the assignment name like "Habla del Día (Fecha: 15 de mayo)"
# rather than relying on Moodle's `duedate` field. The catchup report
# and the tutoring exclusion need to know whether something is past the
# Friday-of-previous-week cutoff, so when Moodle's structured `duedate`
# is missing we parse it out of the parenthetical here.
#
# We support:
#   English: "Due May 15", "Due May 15, 2026", "Due 5/15", "Due 5/15/26",
#            "Closes May 15", with optional weekday or time noise.
#   Spanish: "Fecha: 15 de mayo", "Fecha de entrega: 15 de mayo de 2026",
#            "Vence 15/5", "Cierra 15 de mayo".

_ENGLISH_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2,
    "mar": 3, "march": 3, "apr": 4, "april": 4, "may": 5,
    "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_SPANISH_MONTHS = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5,
    "junio": 6, "julio": 7, "agosto": 8, "septiembre": 9,
    "setiembre": 9, "octubre": 10, "noviembre": 11, "diciembre": 12,
}

# Match a parenthetical that LOOKS like a due-date hint, then we extract
# the date out of its inner text.
_DATE_PARENTHETICAL_RE = re.compile(
    r"\((?P<inner>[^)]*\b(?:Due|Closes|Fecha(?:\s+de\s+entrega)?|Vence|Cierra)\b[^)]*)\)",
    re.IGNORECASE,
)

# "May 15" or "May 15, 2026"  (English: month-first)
_EN_MONTH_DAY_RE = re.compile(
    r"\b(?P<month>Jan|January|Feb|February|Mar|March|Apr|April|May|"
    r"Jun|June|Jul|July|Aug|August|Sep|Sept|September|Oct|October|"
    r"Nov|November|Dec|December)\s+(?P<day>\d{1,2})"
    r"(?:[,\s]+(?P<year>\d{4}))?",
    re.IGNORECASE,
)

# "15 de mayo" or "15 de mayo de 2026"  (Spanish: day-first)
_ES_DAY_MONTH_RE = re.compile(
    r"\b(?P<day>\d{1,2})\s+de\s+(?P<month>enero|febrero|marzo|abril|mayo|"
    r"junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre)"
    r"(?:\s+de\s+(?P<year>\d{4}))?",
    re.IGNORECASE,
)

# Numeric date — ambiguous M/D vs D/M, so we parse both ways and keep
# whichever produces a valid calendar date AND is closest to today.
_NUMERIC_DATE_RE = re.compile(
    r"\b(?P<a>\d{1,2})/(?P<b>\d{1,2})(?:/(?P<year>\d{2,4}))?\b"
)


def _parse_due_date_from_name(name: str, today: date) -> date | None:
    """
    Try to extract a due date from a Moodle assignment / quiz name.
    Returns a `date` (timezone-naive, in the report timezone) or None
    if no date hint is found. Year inference picks the calendar year
    that places the result closest to `today` (within ±6 months) when
    the source string omits the year.
    """
    parens = _DATE_PARENTHETICAL_RE.search(name)
    if not parens:
        return None
    inner = parens.group("inner")

    # Spanish "15 de mayo" first because it's the most specific pattern.
    m = _ES_DAY_MONTH_RE.search(inner)
    if m:
        day = int(m.group("day"))
        month = _SPANISH_MONTHS[m.group("month").lower()]
        year = int(m.group("year")) if m.group("year") else _infer_year(month, day, today)
        try:
            return date(year, month, day)
        except ValueError:
            pass

    # English "May 15"
    m = _EN_MONTH_DAY_RE.search(inner)
    if m:
        day = int(m.group("day"))
        month = _ENGLISH_MONTHS[m.group("month").lower()]
        year = int(m.group("year")) if m.group("year") else _infer_year(month, day, today)
        try:
            return date(year, month, day)
        except ValueError:
            pass

    # Numeric "5/15" or "15/5". Try both interpretations; prefer the
    # one that lands closest to today.
    m = _NUMERIC_DATE_RE.search(inner)
    if m:
        a, b = int(m.group("a")), int(m.group("b"))
        raw_year = m.group("year")
        candidates: list[date] = []
        for month, day in ((a, b), (b, a)):
            if not (1 <= month <= 12 and 1 <= day <= 31):
                continue
            if raw_year:
                year = int(raw_year)
                if year < 100:
                    year += 2000
            else:
                year = _infer_year(month, day, today)
            try:
                candidates.append(date(year, month, day))
            except ValueError:
                continue
        if candidates:
            return min(candidates, key=lambda d: abs((d - today).days))

    return None


def _infer_year(month: int, day: int, today: date) -> int:
    """
    Year inference for dates that omit the year. Pick whichever year
    places the result within ±6 months of today.
    """
    try:
        candidate = date(today.year, month, day)
    except ValueError:
        return today.year
    delta = (candidate - today).days
    if delta > 180:
        return today.year - 1
    if delta < -180:
        return today.year + 1
    return today.year


def _overdue_cutoff_date(tz: ZoneInfo) -> date:
    """
    Return the Friday-of-previous-week date in the report timezone.
    Anything with a due date STRICTLY BEFORE this is considered "past
    the deadline" for the purposes of the catchup report and tutoring
    exclusion.

    Examples (today → cutoff):
      Mon May 11 → Fri May 8
      Wed May 13 → Fri May 8
      Sun May 17 → Fri May 8
      Mon May 18 → Fri May 15
    """
    today = datetime.now(tz).date()
    monday_this_week = today - timedelta(days=today.weekday())
    return monday_this_week - timedelta(days=3)


def _due_date_for_assignment(a: Assignment, tz: ZoneInfo) -> date | None:
    """Prefer Moodle's structured `duedate`; fall back to parens-name."""
    today = datetime.now(tz).date()
    if a.duedate and a.due_dt is not None:
        return a.due_dt.astimezone(tz).date()
    return _parse_due_date_from_name(a.name, today)


def _due_date_for_grade_item(
    item, assignments_by_cmid: dict[int, Assignment], tz: ZoneInfo,
) -> date | None:
    """For a gradebook item, join via cmid → assignment.duedate; else parse name."""
    today = datetime.now(tz).date()
    if item.cmid:
        a = assignments_by_cmid.get(item.cmid)
        if a and a.duedate and a.due_dt is not None:
            return a.due_dt.astimezone(tz).date()
    return _parse_due_date_from_name(item.name, today)

# Trailing " is due" / " closes" — Moodle's calendar event renderer
# appends these verbs to event names returned by
# core_calendar_get_calendar_events. Redundant once we add "— due ...".
_TRAILING_VERB_RE = re.compile(r"\s+(is\s+due|closes)\s*$", re.IGNORECASE)

# A leading section number ("6.1", "7.2") optionally followed by a tag
# in parens ("(T1)", "(T1/T2)"), then "ASSIGNMENT:" / Spanish equivalent.
# We strip just the type word — keeping the section number, which is the
# only stable cross-reference between Moodle's UI and these messages.
# Other type prefixes ("EXTRA CREDIT:", "PROYECTO:", "LESSON:", etc.)
# carry real signal so we leave them alone.
_REDUNDANT_TYPE_PREFIX_RE = re.compile(
    r"^(\d+(?:\.\d+)*\s*(?:\([^)]+\)\s*)?)(?:ASSIGNMENT|ASIGNACI[ÓO]N):\s*",
    re.IGNORECASE,
)


def _clean_assignment_name(name: str) -> str:
    """
    Tidy a Moodle assignment / calendar-event name for SMS rendering:
      • decode HTML entities
      • strip trailing " is due" / " closes" verbs
      • strip trailing "(Due May 15)" / "(fecha 15 de mayo)" parentheticals
      • strip a redundant "ASSIGNMENT:" / "ASIGNACIÓN:" prefix that
        immediately follows the section number
    Idempotent on already-clean names (so safe to call twice).
    """
    out = name
    for entity, char in _HTML_ENTITIES.items():
        out = out.replace(entity, char)
    out = _TRAILING_VERB_RE.sub("", out)
    out = _DUE_PAREN_RE.sub(" ", out)
    out = _REDUNDANT_TYPE_PREFIX_RE.sub(r"\1", out)
    # Collapse any double-spaces the substitutions may have left behind.
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out


def _assignment_due_sort_key(a: Assignment) -> int:
    # Items without a due date sort to the end (huge sentinel value).
    return a.duedate or 2**31 - 1


def _match_courses(courses: list[Course], query: str) -> list[Course]:
    """
    Return courses whose short, full, or short-name contains `query`
    (case-insensitive). If an exact short-name match exists, return
    that single course only — it short-circuits the ambiguous-match
    path for cases like "math" and "math 2" both being enrolled.
    """
    q = (query or "").strip().lower()
    if not q:
        return []
    by_short = {_short_course_name(c).lower(): c for c in courses}
    if q in by_short:
        return [by_short[q]]
    return [
        c
        for c in courses
        if q in _short_course_name(c).lower()
        or q in (c.fullname or "").lower()
        or q in (c.shortname or "").lower()
    ]


def _no_match_report(courses: list[Course], query: str) -> "ClassAssignmentsReport":
    sorted_courses = sorted(courses, key=lambda c: _short_course_name(c).lower())
    lines = [
        f"No class matches {query!r}.",
        "",
        "Currently enrolled:",
    ]
    for c in sorted_courses:
        lines.append(f"  • {_short_course_name(c)}")
    return ClassAssignmentsReport(
        course=None, outstanding=[], submitted=[], graded=[],
        body="\n".join(lines),
    )


def _ambiguous_match_report(matches: list[Course], query: str) -> "ClassAssignmentsReport":
    lines = [
        f"{query!r} matches {len(matches)} classes — be more specific:",
        "",
    ]
    for c in matches:
        lines.append(f"  • {_short_course_name(c)}")
    return ClassAssignmentsReport(
        course=None, outstanding=[], submitted=[], graded=[],
        body="\n".join(lines),
    )
