"""
DynamoDB wrapper for the tutoring-recommendation state table.

One row per (Moodle gradeitem) we've ever recommended links for:

  pk    = "assign#<item_id>"
  attrs:
    course_id            int
    course_name          str
    item_name            str
    initial_pct          float        (the grade % when we first recommended)
    last_recommended     ISO date     (YYYY-MM-DD)
    last_pct             float | None (grade % at last recommendation)
    n_recommendations    int
    resolved             bool         (grade improved enough → stop)
    resolved_at          ISO date | None
    last_links           list[dict]   (titles + urls, for "show recent recs" keyword)

This table is intentionally small — at most one row per assignment
that's ever crossed the weak threshold. Fits comfortably in DynamoDB
free tier indefinitely.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

log = logging.getLogger(__name__)


@dataclass
class TutoringState:
    item_id: int
    course_id: int
    course_name: str
    item_name: str
    initial_pct: float
    last_recommended: str               # YYYY-MM-DD
    last_pct: float | None = None
    n_recommendations: int = 0
    resolved: bool = False
    resolved_at: str | None = None
    last_links: list[dict] = field(default_factory=list)


class TutoringStore:
    def __init__(self, table_name: str | None = None):
        self.table_name = table_name or os.environ.get("TUTORING_TABLE_NAME")
        if not self.table_name:
            raise ValueError(
                "TutoringStore needs a table name (TUTORING_TABLE_NAME env var or arg)."
            )
        self._table = None

    @property
    def table(self):
        if self._table is None:
            import boto3  # type: ignore
            self._table = boto3.resource("dynamodb").Table(self.table_name)
        return self._table

    # ---------------- reads ----------------

    def get(self, item_id: int) -> TutoringState | None:
        resp = self.table.get_item(Key={"pk": f"assign#{item_id}"})
        it = resp.get("Item")
        return _to_state(it) if it else None

    def all(self) -> list[TutoringState]:
        """Full table scan — only ever a few hundred rows max for one student."""
        resp = self.table.scan()
        return [_to_state(it) for it in (resp.get("Items") or [])]

    # ---------------- writes ----------------

    def upsert_recommendation(
        self,
        item_id: int,
        course_id: int,
        course_name: str,
        item_name: str,
        current_pct: float,
        date_iso: str,
        links: list[dict],
    ) -> TutoringState:
        """
        Record that we just sent a recommendation for this topic.
        Increments `n_recommendations`, updates `last_recommended` and
        `last_pct`, preserves `initial_pct` from the very first time
        we recommended (so we can measure improvement against it).
        """
        existing = self.get(item_id)
        initial_pct = existing.initial_pct if existing else current_pct
        n = (existing.n_recommendations if existing else 0) + 1

        item = {
            "pk": f"assign#{item_id}",
            "item_id": item_id,
            "course_id": course_id,
            "course_name": course_name,
            "item_name": item_name,
            "initial_pct": initial_pct,
            "last_recommended": date_iso,
            "last_pct": current_pct,
            "n_recommendations": n,
            "resolved": False,
            "last_links": links,
            "updated_at": _now_iso(),
        }
        self.table.put_item(Item=_prep(item))
        return _to_state(item)

    def mark_resolved(self, item_id: int, date_iso: str, current_pct: float | None) -> None:
        self.table.update_item(
            Key={"pk": f"assign#{item_id}"},
            UpdateExpression=(
                "SET resolved = :r, resolved_at = :d, last_pct = :p, updated_at = :u"
            ),
            ExpressionAttributeValues=_prep({
                ":r": True,
                ":d": date_iso,
                ":p": current_pct,
                ":u": _now_iso(),
            }),
        )


# ---------------- helpers ----------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _prep(item: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in item.items():
        if v is None:
            continue
        if isinstance(v, float):
            out[k] = Decimal(str(v))
        elif isinstance(v, list):
            out[k] = [_prep(x) if isinstance(x, dict) else x for x in v]
        else:
            out[k] = v
    return out


def _to_state(it: dict[str, Any] | None) -> TutoringState:
    if it is None:
        # Defensive — shouldn't happen since callers null-check.
        raise ValueError("_to_state called on None")
    return TutoringState(
        item_id=int(it.get("item_id") or 0),
        course_id=int(it.get("course_id") or 0),
        course_name=str(it.get("course_name") or ""),
        item_name=str(it.get("item_name") or ""),
        initial_pct=_to_float(it.get("initial_pct")) or 0.0,
        last_recommended=str(it.get("last_recommended") or ""),
        last_pct=_to_float(it.get("last_pct")),
        n_recommendations=int(it.get("n_recommendations") or 0),
        resolved=bool(it.get("resolved")),
        resolved_at=str(it["resolved_at"]) if it.get("resolved_at") else None,
        last_links=list(it.get("last_links") or []),
    )


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
