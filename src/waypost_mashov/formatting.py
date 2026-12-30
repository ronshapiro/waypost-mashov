"""WhatsApp message formatters for Mashov feeds, ishur prompts, and morning briefings."""

from __future__ import annotations

import re
from datetime import date

from waypost_mashov.models import (
  BehaviorItem,
  GradeItem,
  HomeworkItem,
  IshurItem,
  IshurKind,
  LessonSummaryItem,
  MailMessageItem,
  TimetableDayDiff,
  TimetableLesson,
)

PROMPT_TAG_PATTERN = re.compile(r"\[#([0-9a-f]{6})\]")


def extract_prompt_id(message_text: str) -> str | None:
  """Extract the 6-character ishur prompt ID tag `[#abcdef]` from a WhatsApp message."""
  match = PROMPT_TAG_PATTERN.search(message_text)
  return match.group(1) if match else None


def format_homework_message(
  student_name: str,
  items: list[tuple[HomeworkItem, str]],
) -> str:
  """Format newly assigned homework items (with optional Google Calendar links)."""
  lines = [f"📚 *שיעורי בית חדשים — {student_name}*"]
  for item, calendar_link in items:
    due_label = f" (להגשה: {item.due_date.isoformat()})" if item.due_date else ""
    lines.append(f"\n• *{item.subject}*{due_label}")
    lines.append(f"  {item.description}")
    if item.teacher:
      lines.append(f"  מורה: {item.teacher}")
    if calendar_link:
      lines.append(f"  📅 נשמר ביומן: {calendar_link}")
  return "\n".join(lines)


def format_lesson_summaries_message(
  student_name: str,
  items: list[LessonSummaryItem],
) -> str:
  """Format newly entered lesson topics / summaries of what was taught."""
  lines = [f"📝 *מה נלמד בשיעורים — {student_name}*"]
  for item in items:
    header_parts = [f"*{item.subject}*"]
    if item.lesson_number is not None:
      header_parts.append(f"שיעור {item.lesson_number}")
    if item.lesson_date:
      header_parts.append(item.lesson_date.isoformat())
    lines.append(f"\n• {' | '.join(header_parts)}")
    lines.append(f"  {item.summary}")
    if item.teacher:
      lines.append(f"  מורה: {item.teacher}")
  return "\n".join(lines)


def format_ishur_prompt(
  student_name: str,
  item: IshurItem,
  prompt_id: str,
) -> str:
  """Format a parent approval (ishur) prompt with deep link and thumbs-up instructions."""
  kind_label = (
    "אישור הורים / טופס" if item.kind == IshurKind.PERMISSION_FORM else "אישור / הצדקת חיסור"
  )
  lines = [
    f"✍️ *{kind_label} — {student_name}*",
    f"*{item.title}*",
  ]
  if item.details:
    lines.append(item.details)
  if item.event_date and item.event_date.isoformat() not in item.details:
    lines.append(f"תאריך: {item.event_date.isoformat()}")
  if item.deep_link:
    lines.append(f"🔗 פתיחה במשו״ב: {item.deep_link}")
  lines.append("")
  lines.append("הגיבו ב-👍 על הודעה זו כדי לאשר אוטומטית במשו״ב.")
  lines.append(f"[#{prompt_id}]")
  return "\n".join(lines)


def format_grades_message(student_name: str, items: list[GradeItem]) -> str:
  """Format newly posted grades."""
  lines = [f"🎯 *ציונים חדשים — {student_name}*"]
  for item in items:
    date_label = f" ({item.event_date.isoformat()})" if item.event_date else ""
    lines.append(f"\n• *{item.subject}* — {item.event_name}: *{item.grade}*{date_label}")
    if item.notes:
      lines.append(f"  הערה: {item.notes}")
  return "\n".join(lines)


def format_behavior_message(student_name: str, items: list[BehaviorItem]) -> str:
  """Format newly recorded behavior / attendance events."""
  lines = [f"📋 *אירועי שיעור והתנהגות — {student_name}*"]
  for item in items:
    meta_parts: list[str] = []
    if item.lesson_date:
      meta_parts.append(item.lesson_date.isoformat())
    if item.lesson_number is not None:
      meta_parts.append(f"שיעור {item.lesson_number}")
    meta = f" ({', '.join(meta_parts)})" if meta_parts else ""
    lines.append(f"\n• *{item.event_name}* — {item.subject}{meta}")
    if item.reporter:
      lines.append(f"  דווח ע״י: {item.reporter}")
    if item.justification:
      lines.append(f"  הצדקה: {item.justification}")
  return "\n".join(lines)


def format_mail_messages(items: list[MailMessageItem]) -> str:
  """Format new Mashov inbox messages."""
  lines = ["✉️ *הודעות חדשות במשו״ב*"]
  for item in items:
    attachment_badge = " 📎" if item.has_attachments else ""
    lines.append(f"\n• *{item.subject}*{attachment_badge}")
    lines.append(f"  מאת: {item.sender_name}")
    if item.body:
      snippet = item.body if len(item.body) <= 400 else item.body[:397] + "..."
      lines.append(f"  {snippet}")
  return "\n".join(lines)


MASHOV_DAY_NAMES_HE: dict[int, str] = {
  1: "יום ראשון",
  2: "יום שני",
  3: "יום שלישי",
  4: "יום רביעי",
  5: "יום חמישי",
  6: "יום שישי",
  7: "שבת",
}


def _lesson_label(lesson: TimetableLesson) -> str:
  room_part = f" [חדר {lesson.room}]" if lesson.room else ""
  teachers_part = f" ({', '.join(lesson.teachers)})" if lesson.teachers else ""
  return f"{lesson.subject}{room_part}{teachers_part}"


def format_timetable_changes_message(
  student_name: str,
  day_diffs: list[TimetableDayDiff],
) -> str:
  """Format per-day timetable differences compared to the previous week's schedule."""
  lines = [f"📅 *שינויים במערכת השעות — {student_name}*"]
  for day_diff in day_diffs:
    day_label = MASHOV_DAY_NAMES_HE.get(day_diff.mashov_day, f"יום {day_diff.mashov_day}")
    lines.append(f"\n*{day_label}:*")
    for change in day_diff.changes:
      if change.previous is None and change.current is not None:
        lines.append(f"  • שיעור {change.lesson_number}: נוסף {_lesson_label(change.current)}")
      elif change.previous is not None and change.current is None:
        lines.append(f"  • שיעור {change.lesson_number}: בוטל {_lesson_label(change.previous)}")
      elif change.previous is not None and change.current is not None:
        lines.append(
          f"  • שיעור {change.lesson_number}: "
          f"{_lesson_label(change.previous)} ← {_lesson_label(change.current)}"
        )
  return "\n".join(lines)


def format_morning_briefing(
  *,
  today: date,
  student_sections: list[tuple[str, list[TimetableLesson], list[HomeworkItem]]],
) -> str:
  """Format the daily morning briefing with today's timetable and homework due today."""
  lines = [f"☀️ *תדריך בוקר משו״ב — {today.isoformat()}*"]
  for student_name, lessons, homework_due_today in student_sections:
    lines.append(f"\n👤 *{student_name}*")
    if lessons:
      lines.append("*מערכת להיום:*")
      for lesson in lessons:
        time_range = (
          f" ({lesson.start_time}-{lesson.end_time})"
          if lesson.start_time and lesson.end_time
          else ""
        )
        room_part = f" [חדר {lesson.room}]" if lesson.room else ""
        lines.append(f"  {lesson.lesson_number}. {lesson.subject}{time_range}{room_part}")
    if homework_due_today:
      lines.append("*שיעורי בית להיום:*")
      for item in homework_due_today:
        lines.append(f"  • {item.subject}: {item.description}")
    if not lessons and not homework_due_today:
      lines.append("  אין מערכת או שיעורי בית רשומים להיום.")
  return "\n".join(lines)
