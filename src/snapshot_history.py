"""
AWS Lambda entry point: nightly Moodle gradebook snapshot.

Runs once a day via EventBridge. Pulls every enrolled course's grade
overview AND every graded line item from the per-course gradebook,
then writes one row per course AND one row per assignment to DynamoDB.

This is the foundation for:
  * trend analysis ("is the grade in math going up over the last 30 days?")
  * the tutoring engine's "did the grade improve since we recommended help?"
  * future email progress reports (improving / stable / struggling per class)

Idempotent: re-running on the same day overwrites the same items, so
manual invokes for backfill/testing are safe.
"""

from __future__ import annotations

import logging
import traceback
from datetime import datetime
from zoneinfo import ZoneInfo

from common import load_config
from history_store import AssignmentDay, CourseDay, HistoryStore
from moodle_client import MoodleClient

log = logging.getLogger()
log.setLevel(logging.INFO)


def handler(event, context):  # noqa: ARG001
    cfg = load_config()
    tz = ZoneInfo(cfg.timezone)
    today_iso = datetime.now(tz).strftime("%Y-%m-%d")

    log.info("Snapshotting Moodle history for %s on %s", cfg.student_first_name, today_iso)

    store = HistoryStore()
    moodle = MoodleClient(cfg.moodle_base_url)
    session = moodle.login(cfg.moodle_username, cfg.moodle_password)

    courses = moodle.grade_overview(session)
    assignments = moodle.assignments_for_courses(session, [c.id for c in courses])
    if assignments:
        moodle.annotate_submission_status(session, assignments)
    by_course_assigns: dict[int, list] = {}
    for a in assignments:
        by_course_assigns.setdefault(a.course_id, []).append(a)

    course_days_written = 0
    assign_rows: list[AssignmentDay] = []
    errors: list[str] = []

    # Pre-fetch every course's gradebook in parallel before the
    # serial DynamoDB write loop. Same time-budget reasoning as
    # the catchup webhook.
    grade_items_by_course = moodle.get_grade_items_for_courses(
        session, [c.id for c in courses]
    )

    for course in courses:
        try:
            grade_pct = _percent_from_grade_string(course.grade_raw or course.grade_formatted)
            cas = by_course_assigns.get(course.id, [])
            store.put_course_day(CourseDay(
                course_id=course.id,
                course_name=course.display_name,
                date_iso=today_iso,
                grade_pct=grade_pct,
                n_outstanding=sum(1 for a in cas if not a.submitted and not a.graded),
                n_submitted=sum(1 for a in cas if a.submitted and not a.graded),
                n_graded=sum(1 for a in cas if a.graded),
                n_total=len(cas),
            ))
            course_days_written += 1

            # Per-assignment grades come from the gradebook view, which
            # is where actual percentages live (mod_assign tells us
            # "graded/not graded" but not the value).
            for it in grade_items_by_course.get(course.id, []):
                # Skip items with no grade AND no max — those are
                # placeholder rows in the gradebook structure that
                # don't represent a real assignment.
                if it.grade_max is None and it.percentage is None and it.grade_raw is None:
                    continue
                if not it.name:
                    continue
                assign_rows.append(AssignmentDay(
                    item_id=it.item_id,
                    course_id=it.course_id,
                    date_iso=today_iso,
                    cmid=it.cmid,
                    item_module=it.item_module,
                    name=it.name,
                    grade_pct=it.percentage,
                    grade_raw=it.grade_raw,
                    grade_max=it.grade_max,
                ))
        except Exception as e:
            errors.append(f"{course.display_name}: {e}")
            log.error("Snapshot failed for course %s:\n%s", course.display_name, traceback.format_exc())

    n_assign = store.put_assignment_days(assign_rows) if assign_rows else 0

    log.info(
        "Snapshot complete: %d courses, %d assignments, %d errors.",
        course_days_written, n_assign, len(errors),
    )
    return {
        "ok": not errors,
        "date": today_iso,
        "courses": course_days_written,
        "assignments": n_assign,
        "errors": errors[:10],
    }


def _percent_from_grade_string(raw: str | None) -> float | None:
    """
    Moodle's gradereport_overview_get_course_grades returns the
    overall grade as either a raw float string ("87.50") or the
    formatted version ("B+ (87.5%)"). We try the float path first,
    then peel a percentage out of the formatted string.
    """
    if not raw:
        return None
    s = raw.strip()
    try:
        return float(s)
    except ValueError:
        pass
    # Look for "(NN.NN%)" or "NN.NN %"
    import re
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", s)
    if m:
        return float(m.group(1))
    return None
