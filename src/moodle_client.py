"""
Moodle Web Services REST client.

Talks to the same JSON API the official Moodle Mobile app uses
(`/login/token.php` + `/webservice/rest/server.php`). Works for any
Moodle site that has Web Services enabled and exposes the
`moodle_mobile_app` service — which is the default on virtually
every Moodle install, including MoodleRooms (Blackboard Open LMS).

Used by school-pulse to fetch grades, assignments, and upcoming
quiz/test due dates for the daily and weekly WhatsApp reports.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import urlencode

import urllib.request
import urllib.error
import json

log = logging.getLogger(__name__)


class MoodleError(RuntimeError):
    """Raised when a Moodle WS call returns an error envelope."""


@dataclass
class Course:
    id: int
    shortname: str
    fullname: str
    # Final-grade overview fields (populated from gradereport_overview_get_course_grades):
    grade_raw: str | None = None    # e.g. "87.50"
    grade_formatted: str | None = None  # e.g. "B+ (87.5%)"

    @property
    def display_name(self) -> str:
        return self.fullname or self.shortname


@dataclass
class Assignment:
    id: int
    cmid: int            # course-module id (used to look up submission status)
    course_id: int
    name: str
    duedate: int         # unix seconds; 0 if no due date
    allowsubmissionsfromdate: int
    grade: float | None = None
    submitted: bool = False
    graded: bool = False

    @property
    def due_dt(self) -> datetime | None:
        if not self.duedate:
            return None
        return datetime.fromtimestamp(self.duedate, tz=timezone.utc)


@dataclass
class CalendarEvent:
    id: int
    name: str
    timestart: int       # unix seconds
    course_id: int | None
    modulename: str | None   # "quiz", "assign", etc.
    eventtype: str | None    # "due", "open", "close", "user", etc.

    @property
    def start_dt(self) -> datetime:
        return datetime.fromtimestamp(self.timestart, tz=timezone.utc)


@dataclass
class GradeItem:
    """
    A single graded line item out of Moodle's gradebook
    (`gradereport_user_get_grade_items`). Covers assignments, quizzes,
    and any other graded module — Moodle treats them uniformly here.

    `percentage` is the score as a 0–100 number (None if no grade yet).
    `iname` (item name) is what Moodle displays in the gradebook; for
    most modules it matches the assignment / quiz name.
    """
    course_id: int
    item_id: int             # Moodle's gradeitem id (stable across snapshots)
    cmid: int | None         # course-module id; matches Assignment.cmid when applicable
    item_module: str | None  # "assign", "quiz", "manual", etc.
    name: str
    percentage: float | None
    grade_raw: float | None
    grade_max: float | None


@dataclass
class MoodleSession:
    base_url: str
    token: str
    userid: int = 0
    fullname: str = ""
    sitename: str = ""

    # Internal cache so we don't refetch courses within one report run.
    _courses: list[Course] | None = field(default=None, repr=False)


class MoodleClient:
    """
    Thin wrapper around the Moodle Web Services REST API.

    Usage:
        client = MoodleClient("https://YOUR-SCHOOL.example.com")
        session = client.login(username, password)
        for course in client.list_courses(session):
            ...
    """

    DEFAULT_SERVICE = "moodle_mobile_app"
    TIMEOUT = 30  # seconds

    def __init__(self, base_url: str, service: str = DEFAULT_SERVICE):
        self.base_url = base_url.rstrip("/")
        self.service = service

    # ---------------- auth ----------------

    def login(self, username: str, password: str) -> MoodleSession:
        """Exchange username/password for a long-lived web-services token."""
        url = f"{self.base_url}/login/token.php"
        data = urlencode({
            "username": username,
            "password": password,
            "service": self.service,
        }).encode()
        resp = self._raw_post(url, data)
        if "token" not in resp:
            raise MoodleError(
                f"Login failed: {resp.get('error') or resp.get('errorcode') or resp}"
            )
        session = MoodleSession(base_url=self.base_url, token=resp["token"])
        # Hydrate user identity so callers can show "Report for <name>"
        info = self.call(session, "core_webservice_get_site_info")
        session.userid = info["userid"]
        session.fullname = info.get("fullname", "")
        session.sitename = info.get("sitename", "")
        return session

    # ---------------- generic call ----------------

    def call(self, session: MoodleSession, wsfunction: str, **params: Any) -> Any:
        """Invoke a Moodle WS function and return parsed JSON."""
        url = f"{self.base_url}/webservice/rest/server.php"
        flat = {
            "wstoken": session.token,
            "wsfunction": wsfunction,
            "moodlewsrestformat": "json",
        }
        flat.update(_flatten(params))
        body = urlencode(flat, doseq=True).encode()
        resp = self._raw_post(url, body)
        if isinstance(resp, dict) and resp.get("exception"):
            raise MoodleError(
                f"{wsfunction} failed: {resp.get('errorcode')} - {resp.get('message')}"
            )
        return resp

    # ---------------- high-level helpers ----------------

    def list_courses(self, session: MoodleSession) -> list[Course]:
        if session._courses is not None:
            return session._courses
        rows = self.call(
            session,
            "core_enrol_get_users_courses",
            userid=session.userid,
        )
        courses = [
            Course(id=c["id"], shortname=c["shortname"], fullname=c["fullname"])
            for c in rows
            # Skip the site-wide "course" (id=1) which isn't a real class.
            if c["id"] != 1
        ]
        session._courses = courses
        return courses

    def grade_overview(self, session: MoodleSession) -> list[Course]:
        """
        Return enrolled courses annotated with the student's current grade.
        Uses gradereport_overview_get_course_grades, which is the same
        call powering the Moodle "Grades" dashboard block.
        """
        courses = {c.id: c for c in self.list_courses(session)}
        resp = self.call(session, "gradereport_overview_get_course_grades")
        for row in resp.get("grades", []):
            cid = row["courseid"]
            if cid in courses:
                courses[cid].grade_raw = _strip_html(row.get("rawgrade"))
                courses[cid].grade_formatted = _strip_html(row.get("grade"))
        return list(courses.values())

    def get_grade_items(
        self, session: MoodleSession, course_id: int,
    ) -> list[GradeItem]:
        """
        Fetch every graded line item for one course from the user's
        gradebook view (`gradereport_user_get_grade_items`).

        We use this for the daily history snapshot AND the tutoring
        engine — it's the most reliable source of an actual grade
        percentage per assignment, since `mod_assign_get_submission_status`
        only tells us the binary "is it graded?".
        """
        resp = self.call(
            session,
            "gradereport_user_get_grade_items",
            courseid=course_id,
            userid=session.userid,
        )
        out: list[GradeItem] = []
        for c in resp.get("usergrades", []):
            for it in c.get("gradeitems", []):
                # Moodle includes a "course total" row with itemtype="course"
                # — we want individual assignments/quizzes, not the rollup.
                if it.get("itemtype") not in ("mod", None) and it.get("itemtype") != "manual":
                    continue
                pct = _parse_percentage(it.get("percentageformatted"))
                grade_raw = _parse_float(it.get("graderaw"))
                grade_max = _parse_float(it.get("grademax"))
                # Some items have grademin>0 — be defensive computing %.
                if pct is None and grade_raw is not None and grade_max:
                    pct = round(100 * grade_raw / grade_max, 2)
                out.append(GradeItem(
                    course_id=course_id,
                    item_id=int(it.get("id") or 0),
                    cmid=int(it["cmid"]) if it.get("cmid") else None,
                    item_module=it.get("itemmodule"),
                    name=str(it.get("itemname") or "").strip(),
                    percentage=pct,
                    grade_raw=grade_raw,
                    grade_max=grade_max,
                ))
        return out

    def get_grade_items_for_courses(
        self,
        session: MoodleSession,
        course_ids: Iterable[int],
        max_workers: int = 8,
    ) -> dict[int, list[GradeItem]]:
        """
        Fetch grade items for many courses concurrently. Returns
        {course_id: [GradeItem, ...]}.

        `gradereport_user_get_grade_items` is one HTTPS round trip per
        course on Moodle's side — sequentially that's 2-5 s × N courses,
        which blows past the Twilio 15 s webhook timeout for the
        catchup keyword on a typical 6-8 course load. Parallelising
        with a thread pool drops total wall time to roughly the slowest
        single call. Errors per-course are caught and logged; the
        dict simply contains an empty list for any failures so callers
        can keep going.
        """
        course_ids = list(course_ids)
        results: dict[int, list[GradeItem]] = {cid: [] for cid in course_ids}
        if not course_ids:
            return results

        from concurrent.futures import ThreadPoolExecutor, as_completed

        def _one(cid: int) -> tuple[int, list[GradeItem] | None, Exception | None]:
            try:
                return cid, self.get_grade_items(session, cid), None
            except Exception as e:
                return cid, None, e

        workers = min(max_workers, len(course_ids))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for f in as_completed(ex.submit(_one, cid) for cid in course_ids):
                cid, items, err = f.result()
                if err is not None:
                    log.warning("get_grade_items_for_courses: course %s failed: %s", cid, err)
                    continue
                results[cid] = items or []
        return results

    def assignments_for_courses(
        self, session: MoodleSession, course_ids: Iterable[int]
    ) -> list[Assignment]:
        course_ids = list(course_ids)
        if not course_ids:
            return []
        resp = self.call(
            session,
            "mod_assign_get_assignments",
            courseids=course_ids,
        )
        out: list[Assignment] = []
        for course in resp.get("courses", []):
            cid = course["id"]
            for a in course.get("assignments", []):
                out.append(Assignment(
                    id=a["id"],
                    cmid=a["cmid"],
                    course_id=cid,
                    name=a["name"],
                    duedate=int(a.get("duedate") or 0),
                    allowsubmissionsfromdate=int(a.get("allowsubmissionsfromdate") or 0),
                ))
        return out

    def annotate_submission_status(
        self, session: MoodleSession, assignments: list[Assignment],
        max_workers: int = 8,
    ) -> None:
        """
        Fill in `.submitted` and `.graded` for each assignment, in place.

        Each `mod_assign_get_submission_status` call is one HTTPS round
        trip to Moodle, so we run them in a thread pool to keep total
        wall time bounded. With 8 workers, ~130 assignments complete in
        roughly 2-4 seconds end-to-end (instead of ~30 sequentially),
        which keeps us comfortably under Twilio's 15-second webhook
        timeout for the cross-class "outstanding" report.
        """
        if not assignments:
            return

        def _fetch(a: Assignment) -> None:
            try:
                status = self.call(
                    session,
                    "mod_assign_get_submission_status",
                    assignid=a.id,
                    userid=session.userid,
                )
            except MoodleError as e:
                log.warning("submission_status failed for %s: %s", a.name, e)
                return
            last = status.get("lastattempt") or {}
            sub = last.get("submission") or {}
            a.submitted = sub.get("status") == "submitted"
            feedback = status.get("feedback") or {}
            a.graded = bool(feedback.get("grade"))

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            list(pool.map(_fetch, assignments))

    def upcoming_events(
        self,
        session: MoodleSession,
        days_ahead: int = 7,
    ) -> list[CalendarEvent]:
        """
        Pull calendar events between now and `days_ahead` days from now.
        Filters down to quiz/test/assignment "due" events on return.
        """
        now = int(time.time())
        end = now + days_ahead * 86400
        try:
            resp = self.call(
                session,
                "core_calendar_get_calendar_events",
                events={"eventids": [], "courseids": [c.id for c in self.list_courses(session)]},
                options={
                    "userevents": 1,
                    "siteevents": 0,
                    "timestart": now,
                    "timeend": end,
                    "ignorehidden": 1,
                },
            )
        except MoodleError as e:
            log.warning("calendar fetch failed, falling back to upcoming_view: %s", e)
            resp = self.call(session, "core_calendar_get_calendar_upcoming_view")
        events = []
        for ev in resp.get("events", []):
            events.append(CalendarEvent(
                id=ev["id"],
                name=ev["name"],
                timestart=int(ev["timestart"]),
                course_id=ev.get("courseid"),
                modulename=ev.get("modulename"),
                eventtype=ev.get("eventtype"),
            ))
        return events

    # ---------------- transport ----------------

    def _raw_post(self, url: str, body: bytes) -> Any:
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "school-pulse/1.0 (+moodle webservices client)",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.TIMEOUT) as r:
                raw = r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            raise MoodleError(f"HTTP {e.code} from {url}: {e.read()[:200]!r}") from e
        except urllib.error.URLError as e:
            raise MoodleError(f"Network error contacting {url}: {e}") from e
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            # Moodle occasionally returns HTML on errors; surface a short snippet.
            raise MoodleError(f"Non-JSON response from {url}: {raw[:200]!r}")


# ---------------- helpers ----------------

def _flatten(params: dict[str, Any], parent: str | None = None) -> dict[str, Any]:
    """
    Moodle's REST endpoint uses PHP-style bracketed keys for nested
    parameters (e.g. options[timestart]=12345). This walks dicts and
    lists and produces the right flat key/value pairs.
    """
    flat: dict[str, Any] = {}
    for k, v in params.items():
        key = f"{parent}[{k}]" if parent else k
        if isinstance(v, dict):
            flat.update(_flatten(v, key))
        elif isinstance(v, (list, tuple)):
            for i, item in enumerate(v):
                ikey = f"{key}[{i}]"
                if isinstance(item, dict):
                    flat.update(_flatten(item, ikey))
                else:
                    flat[ikey] = item
        else:
            flat[key] = v
    return flat


def _parse_percentage(value: Any) -> float | None:
    """
    Parse Moodle's `percentageformatted` field. Format is typically
    "87.50 %" or "87.50%" or "-" (for ungraded items) or None.
    Returns None if it can't be parsed cleanly.
    """
    if value is None:
        return None
    s = _strip_html(value)
    if not s or s.strip() in {"-", "—"}:
        return None
    s = s.replace("%", "").replace(",", ".").strip()
    try:
        return float(s)
    except ValueError:
        return None


def _parse_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _strip_html(value: Any) -> str | None:
    """Moodle grade strings sometimes come back with HTML wrappers; strip them."""
    if value is None:
        return None
    s = str(value)
    # Quick-and-dirty: remove any <...> tag without a real HTML parser.
    out = []
    skip = 0
    for ch in s:
        if ch == "<":
            skip += 1
        elif ch == ">" and skip:
            skip -= 1
        elif not skip:
            out.append(ch)
    return "".join(out).strip() or None
