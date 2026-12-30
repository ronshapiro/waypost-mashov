"""The `mashov_morning_briefing` action: daily morning timetable and homework due today."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import ClassVar

from waypost.api import (
  Action,
  ActionContext,
  AlertLevel,
  AppConfigView,
  DailySchedule,
  MessagePreview,
  RunLocks,
  is_placeholder,
)

from waypost_mashov.client import PyMashovGateway
from waypost_mashov.config import (
  MashovMorningBriefingConfig,
  active_python_weekdays,
  default_academic_year,
  validate_days,
)
from waypost_mashov.credentials import MashovCredentialsError, resolve_credentials
from waypost_mashov.formatting import format_morning_briefing
from waypost_mashov.models import HomeworkItem, TimetableLesson
from waypost_mashov.sync_action import GatewayFactory

BRIEFING_RUN_TIMEOUT = timedelta(minutes=2)

_run_locks = RunLocks()


def python_weekday_to_mashov_day(python_weekday: int) -> int:
  """Convert Python weekday (Mon=0..Sun=6) to Mashov weekday (Sun=1..Sat=7)."""
  return 1 if python_weekday == 6 else python_weekday + 2


class MashovMorningBriefingAction(Action):
  """Sends a daily morning WhatsApp briefing with today's timetable and homework due today."""

  type_name: ClassVar[str] = "mashov_morning_briefing"
  Config: ClassVar[type[MashovMorningBriefingConfig]] = MashovMorningBriefingConfig

  config: MashovMorningBriefingConfig

  def __init__(
    self,
    config: MashovMorningBriefingConfig,
    rule,
    *,
    gateway_factory: GatewayFactory = PyMashovGateway,
  ) -> None:
    super().__init__(config, rule)
    self._gateway_factory = gateway_factory

  def validate(self, app: AppConfigView) -> list[str]:
    errors: list[str] = []
    errors.extend(self.config.credentials.validate_fields())
    if not self.config.students:
      errors.append(f"action {self.type_name!r} requires at least one entry in 'students'")
    for index, student in enumerate(self.config.students, start=1):
      if not student.student_id.strip():
        errors.append(f"students[{index}].student_id must not be empty")
    if not self.config.schedule_time.strip():
      errors.append(f"action {self.type_name!r} requires 'schedule_time'")
    elif not is_placeholder(self.config.schedule_time):
      try:
        self.config.get_schedule_time()
      except ValueError as error:
        errors.append(str(error))
    errors.extend(validate_days(self.config.days, "days"))
    account = self.config.whatsapp_account.strip()
    if account and not app.has_account(account):
      errors.append(f"whatsapp account {account!r} not found in configured accounts")
    if not self.config.include_timetable and not self.config.include_homework_due_today:
      errors.append(
        "at least one of 'include_timetable' or 'include_homework_due_today' must be true"
      )
    return errors

  def wants_message(self, message: MessagePreview) -> bool:
    return False

  def schedules(self) -> list[DailySchedule]:
    if is_placeholder(self.config.schedule_time):
      return []
    name = f"mashov-morning-briefing {self.rule.group_jid.strip()}"
    return [DailySchedule(name, self.config.get_schedule_time(), self.run_scheduled)]

  async def run_scheduled(self, context: ActionContext) -> None:
    now = context.now()
    if now.weekday() not in active_python_weekdays(self.config.days):
      return
    try:
      async with asyncio.timeout(BRIEFING_RUN_TIMEOUT.total_seconds()):
        await self.send_briefing(context)
    except (MashovCredentialsError, TimeoutError, Exception) as error:
      message = str(error) or f"timed out after {BRIEFING_RUN_TIMEOUT}"
      context.log.error("[MashovMorningBriefing Error] %s", message)
      context.alerts.report(
        AlertLevel.ERROR,
        "MashovMorningBriefing",
        self.rule.group_jid,
        f"Execution failed: {message}",
      )

  async def send_briefing(self, context: ActionContext) -> bool:
    """Fetch today's timetable and due homework for each student and send a WhatsApp briefing."""
    async with _run_locks:
      group_jid = self.rule.group_jid.strip()
      if not group_jid:
        raise RuntimeError("rule missing group_jid")

      now = context.now()
      today = now.date()
      mashov_today = python_weekday_to_mashov_day(now.weekday())
      credentials = resolve_credentials(
        self.config.credentials,
        default_year=default_academic_year(now),
      )

      sections: list[tuple[str, list[TimetableLesson], list[HomeworkItem]]] = []
      async with self._gateway_factory(credentials) as gateway:
        for student in self.config.students:
          lessons: list[TimetableLesson] = []
          homework_due_today: list[HomeworkItem] = []

          if self.config.include_timetable:
            all_lessons = await gateway.get_timetable(student.student_id)
            lessons = [lesson for lesson in all_lessons if lesson.mashov_day == mashov_today]

          if self.config.include_homework_due_today:
            all_homework = await gateway.get_homework(student.student_id)
            homework_due_today = [item for item in all_homework if item.due_date == today]

          sections.append((student.display_name(), lessons, homework_due_today))

      message_text = format_morning_briefing(today=today, student_sections=sections)
      account = self.config.whatsapp_account.strip() or self.rule.account
      await context.whatsapp.send_text(account, group_jid, message_text)
      return True
