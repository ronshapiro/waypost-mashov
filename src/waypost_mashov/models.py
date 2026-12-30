"""Typed domain models normalized from raw Mashov API JSON payloads."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum


class IshurKind(StrEnum):
  """Types of parent approvals (ishurim) supported in Mashov."""

  PERMISSION_FORM = "permission_form"
  ABSENCE_JUSTIFICATION = "absence_justification"


def stable_content_hash(*parts: str) -> str:
  """Compute a short deterministic SHA-256 hex digest for deduplication and change detection."""
  hasher = hashlib.sha256()
  for part in parts:
    hasher.update(part.strip().encode("utf-8"))
    hasher.update(b"\x00")
  return hasher.hexdigest()[:16]


@dataclass(frozen=True)
class HomeworkItem:
  """One homework assignment returned by Mashov."""

  item_key: str
  subject: str
  description: str
  lesson_date: date | None
  due_date: date | None
  teacher: str = ""
  lesson_topic: str = ""

  def content_hash(self) -> str:
    return stable_content_hash(
      self.subject,
      self.description,
      self.due_date.isoformat() if self.due_date else "",
    )


@dataclass(frozen=True)
class LessonSummaryItem:
  """One lesson topic / summary of what was taught in class."""

  item_key: str
  subject: str
  summary: str
  lesson_date: date | None
  lesson_number: int | None = None
  teacher: str = ""

  def content_hash(self) -> str:
    return stable_content_hash(
      self.subject,
      self.summary,
      self.lesson_date.isoformat() if self.lesson_date else "",
      str(self.lesson_number or ""),
    )


@dataclass(frozen=True)
class GradeItem:
  """One grade or assessment entry."""

  item_key: str
  subject: str
  event_name: str
  grade: str
  event_date: date | None
  teacher: str = ""
  notes: str = ""

  def content_hash(self) -> str:
    return stable_content_hash(self.subject, self.event_name, self.grade, self.notes)


@dataclass(frozen=True)
class BehaviorItem:
  """One attendance or behavior event (absence, lateness, note, commendation)."""

  item_key: str
  subject: str
  event_name: str
  lesson_date: date | None
  lesson_number: int | None
  reporter: str = ""
  justification_id: int = -1
  justification: str = ""
  group_id: int | None = None
  raw_payload: dict[str, object] = field(default_factory=dict)

  def needs_justification(self) -> bool:
    """True when this event is an unjustified absence or lateness."""
    empty_justifications = {"", "ללא הערות", "ללא הצדקה"}
    if self.justification_id > 0 or self.justification.strip() not in empty_justifications:
      return False
    lowered = self.event_name.lower()
    keywords = ("חיסור", "היעדרות", "איחור", "absence", "late", "tardy")
    return any(keyword in lowered for keyword in keywords)

  def content_hash(self) -> str:
    return stable_content_hash(
      self.subject,
      self.event_name,
      self.lesson_date.isoformat() if self.lesson_date else "",
      str(self.lesson_number or ""),
      self.justification,
    )


@dataclass(frozen=True)
class MailMessageItem:
  """One Mashov inbox conversation / message."""

  item_key: str
  subject: str
  sender_name: str
  sent_at: str
  body: str = ""
  has_attachments: bool = False

  def content_hash(self) -> str:
    return stable_content_hash(self.subject, self.sender_name, self.sent_at, self.body)


@dataclass(frozen=True)
class IshurItem:
  """One pending parent approval request (permission form or absence justification)."""

  item_key: str
  kind: IshurKind
  title: str
  details: str
  event_date: date | None
  deep_link: str
  approval_payload: dict[str, object] = field(default_factory=dict)

  def content_hash(self) -> str:
    return stable_content_hash(
      self.kind.value,
      self.title,
      self.details,
      self.event_date.isoformat() if self.event_date else "",
    )

  def payload_json(self) -> str:
    return json.dumps(self.approval_payload, ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class TimetableLesson:
  """One lesson slot in a student's weekly timetable."""

  mashov_day: int  # 1 = Sunday .. 7 = Saturday
  lesson_number: int
  subject: str
  room: str = ""
  teachers: tuple[str, ...] = ()
  start_time: str = ""
  end_time: str = ""


@dataclass(frozen=True)
class TimetableSlotChange:
  """One changed, added, or removed lesson slot compared to the previous timetable."""

  lesson_number: int
  previous: TimetableLesson | None
  current: TimetableLesson | None


@dataclass(frozen=True)
class TimetableDayDiff:
  """All timetable changes detected for one weekday."""

  mashov_day: int
  changes: tuple[TimetableSlotChange, ...]


@dataclass(frozen=True)
class DiscoveredStudent:
  """Student metadata returned by the Mashov login response."""

  student_id: str
  name: str
  class_name: str = ""
