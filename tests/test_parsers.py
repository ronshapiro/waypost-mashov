"""Tests for Mashov JSON payload normalization."""

from __future__ import annotations

from datetime import date

from waypost_mashov.client import (
  build_absence_ishur_items,
  parse_behavior_items,
  parse_grades,
  parse_homework_items,
  parse_lesson_summaries,
  parse_mail_messages,
  parse_permission_forms,
  parse_timetable,
)
from waypost_mashov.models import IshurKind


def test_parse_homework_and_lesson_summaries() -> None:
  raw = [
    {
      "lessonId": "101",
      "subjectName": "מתמטיקה",
      "homework": "עמוד 42 תרגילים 1-5",
      "lessonDate": "2026-12-30T00:00:00",
      "dueDate": "2026-12-31T00:00:00",
      "teacherName": "דנה",
      "lessonTopic": "שברים פשוטים וחיבורם",
    }
  ]
  homework = parse_homework_items(raw)
  assert len(homework) == 1
  assert homework[0].subject == "מתמטיקה"
  assert homework[0].due_date == date(2026, 12, 31)

  summaries = parse_lesson_summaries(raw)
  assert len(summaries) == 1
  assert summaries[0].summary == "שברים פשוטים וחיבורם"


def test_parse_behavior_and_unjustified_absences() -> None:
  raw = [
    {
      "groupId": 77,
      "lesson": 3,
      "lessonDate": "2026-12-30T00:00:00",
      "achvaName": "חיסור",
      "justificationId": -1,
      "justification": "",
      "reporter": "רוני",
      "subject": "אנגלית",
    },
    {
      "groupId": 78,
      "lesson": 4,
      "lessonDate": "2026-12-30T00:00:00",
      "achvaName": "חיסור",
      "justificationId": 2,
      "justification": "אישור הורים",
      "reporter": "רוני",
      "subject": "מדעים",
    },
  ]
  events = parse_behavior_items(raw)
  assert len(events) == 2
  assert events[0].needs_justification()
  assert not events[1].needs_justification()

  ishurim = build_absence_ishur_items(
    events,
    deep_link_base_url="https://web.mashov.info/students/main",
    default_justification_id=1,
  )
  assert len(ishurim) == 1
  assert ishurim[0].kind == IshurKind.ABSENCE_JUSTIFICATION
  assert ishurim[0].deep_link == "https://web.mashov.info/students/main/behave"


def test_parse_permission_forms_skips_already_approved() -> None:
  raw = [
    {
      "formId": "trip-9",
      "title": "אישור טיול שנתי",
      "description": "יציאה לגליל ב-07:30",
      "eventDate": "2027-01-10T00:00:00",
      "isApproved": False,
    },
    {
      "formId": "trip-8",
      "title": "אישור ישן",
      "isApproved": True,
    },
  ]
  forms = parse_permission_forms(raw, deep_link_base_url="https://web.mashov.info/students/main")
  assert len(forms) == 1
  assert forms[0].kind == IshurKind.PERMISSION_FORM
  assert forms[0].deep_link == "https://web.mashov.info/students/main/forms/trip-9"


def test_parse_grades_messages_and_timetable() -> None:
  grades = parse_grades(
    [{"gradingEventId": "g1", "subjectName": "עברית", "gradingEvent": "מבחן", "grade": 96}]
  )
  assert len(grades) == 1
  assert grades[0].grade == "96"

  messages = parse_mail_messages(
    [{"conversationId": "m1", "subject": "הודעה", "senderName": "מחנכת", "hasAttachments": True}]
  )
  assert len(messages) == 1
  assert messages[0].has_attachments

  timetable = parse_timetable(
    [
      {
        "timeTable": {"day": 4, "lesson": 2, "roomNum": "204"},
        "groupDetails": {
          "subjectName": "היסטוריה",
          "groupTeachers": [{"teacherName": "יעל"}],
        },
      }
    ],
    [{"lessonNumber": 2, "startTime": "09:00", "endTime": "09:45"}],
  )
  assert len(timetable) == 1
  assert timetable[0].start_time == "09:00"
  assert timetable[0].teachers == ("יעל",)
