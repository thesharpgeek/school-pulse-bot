"""
DynamoDB wrapper for school-pulse historical snapshots.

Schema (single table, two row "kinds" distinguished by the pk prefix):

  Course-day rollup
    pk = "course#<course_id>"
    sk = "<YYYY-MM-DD>"
    attrs:
      course_name      str
      grade_pct        float | None       (course-overall %)
      n_outstanding    int
      n_submitted      int
      n_graded         int
      n_total          int
      taken_at         ISO timestamp

  Assignment-day grade
    pk = "assign#<item_id>"             (Moodle gradeitem id, stable)
    sk = "<YYYY-MM-DD>"
    attrs:
      course_id        int
      cmid             int | None
      item_module      str | None        ("assign", "quiz", "manual", ...)
      name             str
      grade_pct        float | None
      grade_raw        float | None
      grade_max        float | None
      taken_at         ISO timestamp

Both row kinds share the same table because cost is on-demand and the
access patterns are simple lookups by (pk, sk) range — no need for
indexes or multiple tables. We mark each row with a `taken_at`
timestamp so a re-run on the same day overwrites the same item idempotently.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable

log = logging.getLogger(__name__)


@dataclass
class CourseDay:
    course_id: int
    course_name: str
    date_iso: str                 # YYYY-MM-DD
    grade_pct: float | None
    n_outstanding: int
    n_submitted: int
    n_graded: int
    n_total: int


@dataclass
class AssignmentDay:
    item_id: int                  # Moodle gradeitem id (NOT mod_assign id)
    course_id: int
    date_iso: str
    cmid: int | None
    item_module: str | None
    name: str
    grade_pct: float | None
    grade_raw: float | None
    grade_max: float | None


class HistoryStore:
    """
    Thin wrapper over DynamoDB. boto3 is imported lazily so local
    test scripts that don't need DynamoDB can still import this
    module without paying for the dependency at import time.
    """

    def __init__(self, table_name: str | None = None):
        self.table_name = table_name or os.environ.get("HISTORY_TABLE_NAME")
        if not self.table_name:
            raise ValueError(
                "HistoryStore needs a table name (HISTORY_TABLE_NAME env var or arg)."
            )
        self._table = None

    @property
    def table(self):
        if self._table is None:
            import boto3  # type: ignore
            self._table = boto3.resource("dynamodb").Table(self.table_name)
        return self._table

    # ---------------- writes ----------------

    def put_course_day(self, row: CourseDay) -> None:
        self.table.put_item(Item=_prep({
            "pk": f"course#{row.course_id}",
            "sk": row.date_iso,
            "course_id": row.course_id,
            "course_name": row.course_name,
            "grade_pct": row.grade_pct,
            "n_outstanding": row.n_outstanding,
            "n_submitted": row.n_submitted,
            "n_graded": row.n_graded,
            "n_total": row.n_total,
            "taken_at": _now_iso(),
        }))

    def put_assignment_day(self, row: AssignmentDay) -> None:
        self.table.put_item(Item=_prep({
            "pk": f"assign#{row.item_id}",
            "sk": row.date_iso,
            "item_id": row.item_id,
            "course_id": row.course_id,
            "cmid": row.cmid,
            "item_module": row.item_module,
            "name": row.name,
            "grade_pct": row.grade_pct,
            "grade_raw": row.grade_raw,
            "grade_max": row.grade_max,
            "taken_at": _now_iso(),
        }))

    def put_assignment_days(self, rows: Iterable[AssignmentDay]) -> int:
        """Batched write — DynamoDB caps at 25 items/batch."""
        rows = list(rows)
        n = 0
        with self.table.batch_writer() as bw:
            for r in rows:
                bw.put_item(Item=_prep({
                    "pk": f"assign#{r.item_id}",
                    "sk": r.date_iso,
                    "item_id": r.item_id,
                    "course_id": r.course_id,
                    "cmid": r.cmid,
                    "item_module": r.item_module,
                    "name": r.name,
                    "grade_pct": r.grade_pct,
                    "grade_raw": r.grade_raw,
                    "grade_max": r.grade_max,
                    "taken_at": _now_iso(),
                }))
                n += 1
        return n

    # ---------------- reads ----------------

    def latest_assignment_grade(self, item_id: int) -> AssignmentDay | None:
        """
        Return the most-recent (largest sk) snapshot for one assignment.
        Used by the tutoring engine to detect "did the grade improve?".
        """
        from boto3.dynamodb.conditions import Key  # type: ignore

        resp = self.table.query(
            KeyConditionExpression=Key("pk").eq(f"assign#{item_id}"),
            ScanIndexForward=False,  # newest first
            Limit=1,
        )
        items = resp.get("Items") or []
        if not items:
            return None
        return _to_assignment_day(items[0])

    def assignment_grade_on_or_before(
        self, item_id: int, date_iso: str,
    ) -> AssignmentDay | None:
        """
        Return the most-recent snapshot at or before `date_iso`. Used
        when checking grade improvement against the snapshot taken on
        the day we made the recommendation.
        """
        from boto3.dynamodb.conditions import Key  # type: ignore

        resp = self.table.query(
            KeyConditionExpression=Key("pk").eq(f"assign#{item_id}")
            & Key("sk").lte(date_iso),
            ScanIndexForward=False,
            Limit=1,
        )
        items = resp.get("Items") or []
        if not items:
            return None
        return _to_assignment_day(items[0])

    def course_history(
        self, course_id: int, since_date_iso: str | None = None,
    ) -> list[CourseDay]:
        """All course-day rollups since a date (inclusive). Used by trend reports."""
        from boto3.dynamodb.conditions import Key  # type: ignore

        cond = Key("pk").eq(f"course#{course_id}")
        if since_date_iso:
            cond = cond & Key("sk").gte(since_date_iso)
        resp = self.table.query(KeyConditionExpression=cond)
        return [_to_course_day(it) for it in resp.get("Items") or []]


# ---------------- helpers ----------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _prep(item: dict[str, Any]) -> dict[str, Any]:
    """
    DynamoDB doesn't accept native floats; convert them to Decimal.
    Strip None values so we don't store empty attributes.
    """
    out = {}
    for k, v in item.items():
        if v is None:
            continue
        if isinstance(v, float):
            out[k] = Decimal(str(v))
        else:
            out[k] = v
    return out


def _to_course_day(it: dict[str, Any]) -> CourseDay:
    return CourseDay(
        course_id=int(it.get("course_id") or 0),
        course_name=str(it.get("course_name") or ""),
        date_iso=str(it.get("sk") or ""),
        grade_pct=_dec_to_float(it.get("grade_pct")),
        n_outstanding=int(it.get("n_outstanding") or 0),
        n_submitted=int(it.get("n_submitted") or 0),
        n_graded=int(it.get("n_graded") or 0),
        n_total=int(it.get("n_total") or 0),
    )


def _to_assignment_day(it: dict[str, Any]) -> AssignmentDay:
    return AssignmentDay(
        item_id=int(it.get("item_id") or 0),
        course_id=int(it.get("course_id") or 0),
        date_iso=str(it.get("sk") or ""),
        cmid=int(it["cmid"]) if it.get("cmid") is not None else None,
        item_module=str(it["item_module"]) if it.get("item_module") else None,
        name=str(it.get("name") or ""),
        grade_pct=_dec_to_float(it.get("grade_pct")),
        grade_raw=_dec_to_float(it.get("grade_raw")),
        grade_max=_dec_to_float(it.get("grade_max")),
    )


def _dec_to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
