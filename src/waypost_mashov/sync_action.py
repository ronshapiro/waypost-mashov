"""The `mashov_sync` action: hourly Mashov polling, calendar sync, and thumbs-up ishur approvals."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import ClassVar

from waypost.api import (
  Action,
  ActionCommand,
  ActionContext,
  AlertLevel,
  AppConfigView,
  DailySchedule,
  GogError,
  IncomingReaction,
  MessagePreview,
  RunLocks,
  extract_digits,
  is_placeholder,
  is_valid_email_address,
  to_non_agent_device,
)
from waypost.parsing import parse_clock_time, parse_time_range

from waypost_mashov.client import (
  MashovGateway,
  PyMashovGateway,
  build_absence_ishur_items,
)
from waypost_mashov.config import (
  IshurConfig,
  LessonSummariesConfig,
  MashovSyncConfig,
  StudentConfig,
  active_python_weekdays,
  default_academic_year,
  validate_days,
)
from waypost_mashov.credentials import (
  MashovCredentialsError,
  ResolvedCredentials,
  resolve_credentials,
)
from waypost_mashov.formatting import (
  extract_prompt_id,
  format_behavior_message,
  format_grades_message,
  format_homework_message,
  format_ishur_prompt,
  format_lesson_summaries_message,
  format_mail_messages,
  format_timetable_changes_message,
)
from waypost_mashov.models import (
  HomeworkItem,
  IshurItem,
  TimetableDayDiff,
  TimetableLesson,
  TimetableSlotChange,
  stable_content_hash,
)
from waypost_mashov.store import MashovStore

SYNC_RUN_TIMEOUT = timedelta(minutes=3)
CACHE_RETENTION = timedelta(days=90)
REACTION_LOOKUP_WINDOW = timedelta(days=14)

_run_locks = RunLocks()


class MashovSyncError(RuntimeError):
  """Raised when a Mashov sync run cannot complete."""


GatewayFactory = Callable[[ResolvedCredentials], MashovGateway]


class MashovSyncAction(Action):
  """Polls Mashov hourly for new updates and approves ishur prompts on 👍 reactions."""

  type_name: ClassVar[str] = "mashov_sync"
  Config: ClassVar[type[MashovSyncConfig]] = MashovSyncConfig

  config: MashovSyncConfig

  def __init__(
    self,
    config: MashovSyncConfig,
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
    if not self.config.any_feature_enabled():
      errors.append(
        f"action {self.type_name!r} must enable at least one feature "
        "(configure homework, lesson_summaries, ishur, grades, behavior, messages, "
        "or set default_enabled: true)"
      )
    if not is_placeholder(self.config.poll_window):
      try:
        parse_time_range(self.config.poll_window, field_name="poll_window", allow_equal=True)
      except ValueError as error:
        errors.append(str(error))
    if self.config.poll_interval_minutes <= 0:
      errors.append("poll_interval_minutes must be positive")
    errors.extend(validate_days(self.config.poll_days, "poll_days"))

    account = self.config.whatsapp_account.strip()
    if account and not app.has_account(account):
      errors.append(f"whatsapp account {account!r} not found in configured accounts")

    calendar = self.config.resolved_homework_calendar()
    if calendar is not None:
      if calendar.google_account and not is_valid_email_address(calendar.google_account):
        errors.append(f"invalid homework.calendar.google_account {calendar.google_account!r}")
      if not calendar.calendar_id.strip():
        errors.append(
          "homework.calendar.calendar_id is required when homework calendar sync is enabled"
        )
      try:
        parse_clock_time(calendar.default_start_time, field_name="default_start_time")
      except ValueError as error:
        errors.append(f"homework.calendar.default_start_time: {error}")
      if calendar.duration_minutes <= 0:
        errors.append("homework.calendar.duration_minutes must be positive")
      if calendar.reminder_minutes < 0:
        errors.append("homework.calendar.reminder_minutes must be non-negative")
    return errors

  def wants_message(self, message: MessagePreview) -> bool:
    return False

  def schedules(self) -> list[DailySchedule]:
    group_jid = self.rule.group_jid.strip()
    return [
      DailySchedule(
        f"mashov-sync {group_jid} {scheduled_at.strftime('%H:%M')}",
        scheduled_at,
        self.run_scheduled,
      )
      for scheduled_at in self.config.get_poll_times()
    ]

  async def trim_cache(self, context: ActionContext) -> int:
    store = MashovStore(context.storage)
    pruned = await store.prune(CACHE_RETENTION, context.now())
    if pruned:
      context.log.info("[MashovSync] Pruned %d expired cache record(s).", pruned)
    return pruned

  async def run_scheduled(self, context: ActionContext) -> None:
    now = context.now()
    if now.weekday() not in active_python_weekdays(self.config.poll_days):
      return
    try:
      async with asyncio.timeout(SYNC_RUN_TIMEOUT.total_seconds()):
        await self.poll_once(context)
    except (MashovSyncError, MashovCredentialsError, TimeoutError, Exception) as error:
      message = str(error) or f"timed out after {SYNC_RUN_TIMEOUT}"
      context.log.error("[MashovSync Error] %s", message)
      context.alerts.report(
        AlertLevel.ERROR, "MashovSync", self.rule.group_jid, f"Poll failed: {message}"
      )

  def _target_account(self) -> str | None:
    account = self.config.whatsapp_account.strip()
    return account or self.rule.account

  def _rule_key(self) -> str:
    return f"{self.rule.group_jid.strip()}:{self.config.credentials.semel.strip()}"

  async def poll_once(self, context: ActionContext) -> int:
    """Poll all enabled Mashov feeds once and send WhatsApp notifications for new items."""
    async with _run_locks:
      group_jid = self.rule.group_jid.strip()
      if not group_jid:
        raise MashovSyncError("rule missing group_jid")

      now = context.now()
      credentials = resolve_credentials(
        self.config.credentials,
        default_year=default_academic_year(now),
      )
      store = MashovStore(context.storage)
      sent_count = 0

      async with self._gateway_factory(credentials) as gateway:
        for student in self.config.students:
          sent_count += await self._sync_student(context, gateway, store, student, group_jid, now)
        if self.config.messages_enabled():
          sent_count += await self._sync_messages(context, gateway, store, group_jid, now)

      return sent_count

  async def _sync_student(
    self,
    context: ActionContext,
    gateway: MashovGateway,
    store: MashovStore,
    student: StudentConfig,
    group_jid: str,
    now: datetime,
  ) -> int:
    sent_count = 0
    homework_config = self.config.resolved_homework()
    summaries_config = self.config.resolved_lesson_summaries()
    ishur_config = self.config.resolved_ishur()

    if homework_config is not None:
      sent_count += await self._sync_homework(context, gateway, store, student, group_jid, now)
    if summaries_config is not None:
      sent_count += await self._sync_lesson_summaries(
        context, gateway, store, student, summaries_config, group_jid, now
      )
    if self.config.grades_enabled():
      sent_count += await self._sync_grades(context, gateway, store, student, group_jid, now)

    needs_behavior = self.config.behavior_enabled() or (
      ishur_config is not None and ishur_config.absence_justifications
    )
    behavior_items = await gateway.get_behavior(student.student_id) if needs_behavior else None

    if self.config.behavior_enabled() and behavior_items is not None:
      sent_count += await self._sync_behavior(
        context, store, student, behavior_items, group_jid, now
      )

    if ishur_config is not None:
      sent_count += await self._sync_ishurim(
        context, gateway, store, student, ishur_config, behavior_items or [], group_jid, now
      )

    if self.config.timetable_changes_enabled():
      sent_count += await self._sync_timetable_changes(
        context, gateway, store, student, group_jid, now
      )

    return sent_count

  async def _sync_homework(
    self,
    context: ActionContext,
    gateway: MashovGateway,
    store: MashovStore,
    student: StudentConfig,
    group_jid: str,
    now: datetime,
  ) -> int:
    rule_key = self._rule_key()
    feed = "homework"
    items = await gateway.get_homework(student.student_id)
    seeded = await store.is_feed_seeded(rule_key, feed, student.student_id)
    seen_hashes = await store.load_seen_hashes(rule_key, feed, student.student_id)

    new_items = [item for item in items if seen_hashes.get(item.item_key) != item.content_hash()]
    if self.config.seed_on_first_run and not seeded:
      await store.mark_items_seen(
        rule_key=rule_key,
        feed=feed,
        student_id=student.student_id,
        items=[(item.item_key, item.content_hash()) for item in items],
        now=now,
      )
      await store.mark_feed_seeded(rule_key, feed, student.student_id, now)
      return 0

    if not seeded:
      await store.mark_feed_seeded(rule_key, feed, student.student_id, now)

    if not new_items:
      return 0

    formatted_entries: list[tuple[HomeworkItem, str]] = []
    for item in new_items:
      calendar_link = await self._maybe_create_homework_event(context, student, item, now)
      formatted_entries.append((item, calendar_link))

    message_text = format_homework_message(student.display_name(), formatted_entries)
    await context.whatsapp.send_text(self._target_account(), group_jid, message_text)
    await store.mark_items_seen(
      rule_key=rule_key,
      feed=feed,
      student_id=student.student_id,
      items=[(item.item_key, item.content_hash()) for item in new_items],
      now=now,
    )
    return 1

  async def _maybe_create_homework_event(
    self,
    context: ActionContext,
    student: StudentConfig,
    item: HomeworkItem,
    now: datetime,
  ) -> str:
    calendar = self.config.resolved_homework_calendar()
    if calendar is None or not calendar.calendar_id.strip():
      return ""

    start_clock = parse_clock_time(calendar.default_start_time, field_name="default_start_time")
    target_date = item.due_date - timedelta(days=1) if item.due_date else now.date()
    if target_date < now.date():
      target_date = now.date()
    start_time = datetime.combine(target_date, start_clock, tzinfo=now.tzinfo)
    end_time = start_time + timedelta(minutes=calendar.duration_minutes)

    prefix = calendar.summary_prefix.strip()
    summary = (
      f"{prefix} ({student.display_name()}): {item.subject}"
      if prefix
      else f"{student.display_name()}: {item.subject}"
    )
    description_lines = [item.description]
    if item.teacher:
      description_lines.append(f"מורה: {item.teacher}")
    if item.due_date:
      description_lines.append(f"תאריך הגשה: {item.due_date.isoformat()}")

    reminders = (f"popup:{calendar.reminder_minutes}m",) if calendar.reminder_minutes > 0 else ()
    try:
      created = await context.gog.calendar_create(
        account=calendar.google_account.strip(),
        calendar_id=calendar.calendar_id.strip(),
        summary=summary,
        start=start_time,
        end=end_time,
        description="\n".join(description_lines),
        reminders=reminders,
      )
      return created.html_link
    except GogError as error:
      context.log.warning("[MashovSync] Failed to create homework calendar event: %s", error)
      return ""

  async def _sync_lesson_summaries(
    self,
    context: ActionContext,
    gateway: MashovGateway,
    store: MashovStore,
    student: StudentConfig,
    summaries_config: LessonSummariesConfig,
    group_jid: str,
    now: datetime,
  ) -> int:
    rule_key = self._rule_key()
    feed = "lesson_summaries"
    items = await gateway.get_lesson_summaries(
      student.student_id,
      history_endpoint=summaries_config.history_endpoint,
    )
    seeded = await store.is_feed_seeded(rule_key, feed, student.student_id)
    seen_hashes = await store.load_seen_hashes(rule_key, feed, student.student_id)

    new_items = [item for item in items if seen_hashes.get(item.item_key) != item.content_hash()]
    if self.config.seed_on_first_run and not seeded:
      await store.mark_items_seen(
        rule_key=rule_key,
        feed=feed,
        student_id=student.student_id,
        items=[(item.item_key, item.content_hash()) for item in items],
        now=now,
      )
      await store.mark_feed_seeded(rule_key, feed, student.student_id, now)
      return 0

    if not seeded:
      await store.mark_feed_seeded(rule_key, feed, student.student_id, now)

    if not new_items:
      return 0

    message_text = format_lesson_summaries_message(student.display_name(), new_items)
    await context.whatsapp.send_text(self._target_account(), group_jid, message_text)
    await store.mark_items_seen(
      rule_key=rule_key,
      feed=feed,
      student_id=student.student_id,
      items=[(item.item_key, item.content_hash()) for item in new_items],
      now=now,
    )
    return 1

  async def _sync_grades(
    self,
    context: ActionContext,
    gateway: MashovGateway,
    store: MashovStore,
    student: StudentConfig,
    group_jid: str,
    now: datetime,
  ) -> int:
    rule_key = self._rule_key()
    feed = "grades"
    items = await gateway.get_grades(student.student_id)
    seeded = await store.is_feed_seeded(rule_key, feed, student.student_id)
    seen_hashes = await store.load_seen_hashes(rule_key, feed, student.student_id)

    new_items = [item for item in items if seen_hashes.get(item.item_key) != item.content_hash()]
    if self.config.seed_on_first_run and not seeded:
      await store.mark_items_seen(
        rule_key=rule_key,
        feed=feed,
        student_id=student.student_id,
        items=[(item.item_key, item.content_hash()) for item in items],
        now=now,
      )
      await store.mark_feed_seeded(rule_key, feed, student.student_id, now)
      return 0

    if not seeded:
      await store.mark_feed_seeded(rule_key, feed, student.student_id, now)

    if not new_items:
      return 0

    message_text = format_grades_message(student.display_name(), new_items)
    await context.whatsapp.send_text(self._target_account(), group_jid, message_text)
    await store.mark_items_seen(
      rule_key=rule_key,
      feed=feed,
      student_id=student.student_id,
      items=[(item.item_key, item.content_hash()) for item in new_items],
      now=now,
    )
    return 1

  async def _sync_behavior(
    self,
    context: ActionContext,
    store: MashovStore,
    student: StudentConfig,
    items,
    group_jid: str,
    now: datetime,
  ) -> int:
    rule_key = self._rule_key()
    feed = "behavior"
    seeded = await store.is_feed_seeded(rule_key, feed, student.student_id)
    seen_hashes = await store.load_seen_hashes(rule_key, feed, student.student_id)

    new_items = [item for item in items if seen_hashes.get(item.item_key) != item.content_hash()]
    if self.config.seed_on_first_run and not seeded:
      await store.mark_items_seen(
        rule_key=rule_key,
        feed=feed,
        student_id=student.student_id,
        items=[(item.item_key, item.content_hash()) for item in items],
        now=now,
      )
      await store.mark_feed_seeded(rule_key, feed, student.student_id, now)
      return 0

    if not seeded:
      await store.mark_feed_seeded(rule_key, feed, student.student_id, now)

    if not new_items:
      return 0

    message_text = format_behavior_message(student.display_name(), new_items)
    await context.whatsapp.send_text(self._target_account(), group_jid, message_text)
    await store.mark_items_seen(
      rule_key=rule_key,
      feed=feed,
      student_id=student.student_id,
      items=[(item.item_key, item.content_hash()) for item in new_items],
      now=now,
    )
    return 1

  async def _sync_ishurim(
    self,
    context: ActionContext,
    gateway: MashovGateway,
    store: MashovStore,
    student: StudentConfig,
    ishur_config: IshurConfig,
    behavior_items,
    group_jid: str,
    now: datetime,
  ) -> int:
    pending_items: list[IshurItem] = []

    if ishur_config.permission_forms:
      forms = await gateway.get_permission_forms(
        student.student_id,
        forms_endpoint=ishur_config.forms_endpoint,
        deep_link_base_url=ishur_config.deep_link_base_url,
      )
      pending_items.extend(forms)

    if ishur_config.absence_justifications:
      absences = build_absence_ishur_items(
        behavior_items,
        deep_link_base_url=ishur_config.deep_link_base_url,
        default_justification_id=ishur_config.default_justification_id,
      )
      pending_items.extend(absences)

    rule_key = self._rule_key()
    feed = "ishurim"
    seen_hashes = await store.load_seen_hashes(rule_key, feed, student.student_id)
    new_items = [
      item for item in pending_items if seen_hashes.get(item.item_key) != item.content_hash()
    ]
    if not new_items:
      return 0

    sent_count = 0
    for item in new_items:
      prompt_id = await store.create_ishur_prompt(
        chat_jid=group_jid,
        student_id=student.student_id,
        student_name=student.display_name(),
        kind=item.kind,
        item_key=item.item_key,
        title=item.title,
        payload_json=item.payload_json(),
        now=now,
      )
      prompt_text = format_ishur_prompt(student.display_name(), item, prompt_id)
      await context.whatsapp.send_text(self._target_account(), group_jid, prompt_text)
      await store.mark_items_seen(
        rule_key=rule_key,
        feed=feed,
        student_id=student.student_id,
        items=[(item.item_key, item.content_hash())],
        now=now,
      )
      sent_count += 1
    return sent_count

  async def _sync_timetable_changes(
    self,
    context: ActionContext,
    gateway: MashovGateway,
    store: MashovStore,
    student: StudentConfig,
    group_jid: str,
    now: datetime,
  ) -> int:
    rule_key = self._rule_key()
    all_lessons = await gateway.get_timetable(student.student_id)
    by_day: dict[int, list[TimetableLesson]] = {}
    for lesson in all_lessons:
      by_day.setdefault(lesson.mashov_day, []).append(lesson)

    previous_snapshots = await store.load_timetable_snapshots(rule_key, student.student_id)
    current_snapshots: dict[int, tuple[list[TimetableLesson], str]] = {}
    all_days = sorted(set(previous_snapshots) | set(by_day))

    for mashov_day in all_days:
      day_lessons = sorted(by_day.get(mashov_day, []), key=lambda item: item.lesson_number)
      fingerprint = stable_content_hash(
        *(
          f"{lesson.lesson_number}|{lesson.subject}|{lesson.room}|{','.join(lesson.teachers)}"
          for lesson in day_lessons
        )
      )
      current_snapshots[mashov_day] = (day_lessons, fingerprint)

    if not previous_snapshots:
      await store.save_timetable_snapshots(
        rule_key=rule_key,
        student_id=student.student_id,
        snapshots=current_snapshots,
        now=now,
      )
      return 0

    day_diffs: list[TimetableDayDiff] = []
    for mashov_day in all_days:
      previous_lessons, previous_hash = previous_snapshots.get(mashov_day, ([], ""))
      current_lessons, current_hash = current_snapshots[mashov_day]
      if previous_hash == current_hash:
        continue
      changes = _diff_day_lessons(previous_lessons, current_lessons)
      if changes:
        day_diffs.append(TimetableDayDiff(mashov_day=mashov_day, changes=tuple(changes)))

    if not day_diffs:
      return 0

    message_text = format_timetable_changes_message(student.display_name(), day_diffs)
    await context.whatsapp.send_text(self._target_account(), group_jid, message_text)
    await store.save_timetable_snapshots(
      rule_key=rule_key,
      student_id=student.student_id,
      snapshots=current_snapshots,
      now=now,
    )
    return 1

  async def _sync_messages(
    self,
    context: ActionContext,
    gateway: MashovGateway,
    store: MashovStore,
    group_jid: str,
    now: datetime,
  ) -> int:
    rule_key = self._rule_key()
    feed = "messages"
    mailbox_key = "__mailbox__"
    items = await gateway.get_messages()
    seeded = await store.is_feed_seeded(rule_key, feed, mailbox_key)
    seen_hashes = await store.load_seen_hashes(rule_key, feed, mailbox_key)

    new_items = [item for item in items if seen_hashes.get(item.item_key) != item.content_hash()]
    if self.config.seed_on_first_run and not seeded:
      await store.mark_items_seen(
        rule_key=rule_key,
        feed=feed,
        student_id=mailbox_key,
        items=[(item.item_key, item.content_hash()) for item in items],
        now=now,
      )
      await store.mark_feed_seeded(rule_key, feed, mailbox_key, now)
      return 0

    if not seeded:
      await store.mark_feed_seeded(rule_key, feed, mailbox_key, now)

    if not new_items:
      return 0

    message_text = format_mail_messages(new_items)
    await context.whatsapp.send_text(self._target_account(), group_jid, message_text)
    await store.mark_items_seen(
      rule_key=rule_key,
      feed=feed,
      student_id=mailbox_key,
      items=[(item.item_key, item.content_hash()) for item in new_items],
      now=now,
    )
    return 1

  def _is_approver_allowed(self, ishur_config: IshurConfig, reaction: IncomingReaction) -> bool:
    allowed = [entry.strip() for entry in ishur_config.allowed_approvers if entry.strip()]
    if not allowed:
      return True
    sender_jid = to_non_agent_device(reaction.sender_jid)
    sender_digits = extract_digits(reaction.sender_phone or reaction.sender_jid)
    for entry in allowed:
      if to_non_agent_device(entry) == sender_jid:
        return True
      entry_digits = extract_digits(entry)
      if entry_digits and sender_digits and entry_digits == sender_digits:
        return True
    return False

  async def handle_reaction(self, context: ActionContext, reaction: IncomingReaction) -> None:
    """Approve a pending ishur prompt when an allowed user reacts with 👍."""
    ishur_config = self.config.resolved_ishur()
    if ishur_config is None:
      return
    if reaction.emoji.strip() not in ishur_config.approval_emojis:
      return
    if not self._is_approver_allowed(ishur_config, reaction):
      return

    now = context.now()
    recent_messages = await context.messages.get_messages_since(
      reaction.chat_jid,
      now - REACTION_LOOKUP_WINDOW,
    )
    target_record = next(
      (record for record in recent_messages if record.message_id == reaction.target_message_id),
      None,
    )
    if target_record is None:
      return

    prompt_id = extract_prompt_id(target_record.text)
    if not prompt_id:
      return

    store = MashovStore(context.storage)
    prompt = await store.load_ishur_prompt(prompt_id)
    if prompt is None or prompt.status != "pending":
      return

    account = self._target_account()
    try:
      credentials = resolve_credentials(
        self.config.credentials,
        default_year=default_academic_year(now),
      )
      async with self._gateway_factory(credentials) as gateway:
        await gateway.approve_ishur(
          student_id=prompt.student_id,
          kind=prompt.kind,
          payload=prompt.payload,
          form_approve_endpoint=ishur_config.form_approve_endpoint,
          justification_approve_endpoint=ishur_config.justification_approve_endpoint,
        )
    except Exception as error:
      context.log.error("[MashovSync] Ishur approval %s failed: %s", prompt_id, error)
      await context.whatsapp.send_reaction(
        account,
        reaction.chat_jid,
        reaction.target_message_id,
        target_record.sender_jid,
        "❌",
      )
      await context.whatsapp.send_text(
        account,
        reaction.chat_jid,
        f"❌ שגיאה באישור ({prompt.student_name} — {prompt.title}): {error}",
      )
      return

    await store.mark_ishur_approved(prompt_id, now)
    await context.whatsapp.send_reaction(
      account,
      reaction.chat_jid,
      reaction.target_message_id,
      target_record.sender_jid,
      "✅",
    )
    await context.whatsapp.send_text(
      account,
      reaction.chat_jid,
      f"✅ אושר במשו״ב: {prompt.student_name} — {prompt.title}",
    )

  @classmethod
  def commands(cls) -> dict[str, ActionCommand]:
    return {
      "discover": _command_discover,
      "probe": _command_probe,
    }


def _diff_day_lessons(
  previous_lessons: list[TimetableLesson],
  current_lessons: list[TimetableLesson],
) -> list[TimetableSlotChange]:
  """Compare one weekday's previous and current lessons slot-by-slot."""
  previous_by_slot = {lesson.lesson_number: lesson for lesson in previous_lessons}
  current_by_slot = {lesson.lesson_number: lesson for lesson in current_lessons}
  changes: list[TimetableSlotChange] = []
  for lesson_number in sorted(set(previous_by_slot) | set(current_by_slot)):
    previous = previous_by_slot.get(lesson_number)
    current = current_by_slot.get(lesson_number)
    if previous is None or current is None:
      changes.append(
        TimetableSlotChange(lesson_number=lesson_number, previous=previous, current=current)
      )
      continue
    if (
      previous.subject != current.subject
      or previous.room != current.room
      or previous.teachers != current.teachers
    ):
      changes.append(
        TimetableSlotChange(lesson_number=lesson_number, previous=previous, current=current)
      )
  return changes


def _parse_cli_credentials(args: list[str], now: datetime) -> tuple[ResolvedCredentials, list[str]]:
  """Parse `--semel <semel>` and optional `--year <year>` for offline developer commands."""
  from waypost_mashov.config import MashovCredentialsConfig

  semel = ""
  year = ""
  username = ""
  keychain_service = "mashov-credentials"
  remaining: list[str] = []
  index = 0
  while index < len(args):
    flag = args[index]
    if flag == "--semel" and index + 1 < len(args):
      semel = args[index + 1]
      index += 2
    elif flag == "--year" and index + 1 < len(args):
      year = args[index + 1]
      index += 2
    elif flag == "--username" and index + 1 < len(args):
      username = args[index + 1]
      index += 2
    elif flag == "--keychain-service" and index + 1 < len(args):
      keychain_service = args[index + 1]
      index += 2
    else:
      remaining.append(flag)
      index += 1

  credentials_config = MashovCredentialsConfig(
    semel=semel,
    year=year,
    username=username,
    keychain_service=keychain_service,
  )
  resolved = resolve_credentials(credentials_config, default_year=default_academic_year(now))
  return resolved, remaining


async def _command_discover(context: ActionContext, args: list[str]) -> int:
  """Log into Mashov and print student GUIDs for configuring `students:`."""
  try:
    credentials, _ = _parse_cli_credentials(args, context.now())
  except MashovCredentialsError as error:
    print(f"Error: {error}")
    print("Usage: waypost action-command mashov_sync discover --semel <SCHOOL_CODE>")
    return 1

  async with PyMashovGateway(credentials) as gateway:
    students = await gateway.discover_students()

  if not students:
    print("No children found in login response.")
    return 0

  print(json.dumps([student.__dict__ for student in students], ensure_ascii=False, indent=2))
  return 0


async def _command_probe(context: ActionContext, args: list[str]) -> int:
  """Run an authenticated GET request against any Mashov API path and print JSON."""
  try:
    credentials, remaining = _parse_cli_credentials(args, context.now())
  except MashovCredentialsError as error:
    print(f"Error: {error}")
    print("Usage: waypost action-command mashov_sync probe --semel <SCHOOL_CODE> <API_PATH>")
    return 1

  if not remaining:
    print("Error: missing API path (e.g. /api/students/<ID>/homework)")
    return 1

  async with PyMashovGateway(credentials) as gateway:
    payload = await gateway.raw_get(remaining[0])

  print(json.dumps(payload, ensure_ascii=False, indent=2))
  return 0
