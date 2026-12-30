"""End-to-end tests for MashovSyncAction and MashovMorningBriefingAction."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from typing import Any, Self

import pytest
from waypost.api import (
  AlertLevel,
  CalendarEventResult,
  ChatMessageRecord,
  Defaults,
  IncomingReaction,
  RuleInfo,
)

from waypost_mashov.briefing_action import MashovMorningBriefingAction
from waypost_mashov.config import (
  HomeworkCalendarConfig,
  HomeworkConfig,
  IshurConfig,
  LessonSummariesConfig,
  MashovCredentialsConfig,
  MashovMorningBriefingConfig,
  MashovSyncConfig,
  StudentConfig,
)
from waypost_mashov.models import (
  BehaviorItem,
  DiscoveredStudent,
  GradeItem,
  HomeworkItem,
  IshurItem,
  IshurKind,
  LessonSummaryItem,
  MailMessageItem,
  TimetableLesson,
)
from waypost_mashov.sync_action import MashovSyncAction


class InMemoryStorage:
  def __init__(self) -> None:
    self._connection = sqlite3.connect(":memory:")

  async def execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> None:
    self._connection.execute(sql, parameters)
    self._connection.commit()

  async def execute_many(self, sql: str, parameter_rows: list[tuple[Any, ...]]) -> None:
    self._connection.executemany(sql, parameter_rows)
    self._connection.commit()

  async def fetch_all(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    cursor = self._connection.execute(sql, parameters)
    rows = cursor.fetchall()
    self._connection.commit()
    return rows


class FakeWhatsApp:
  def __init__(self, messages: FakeMessageHistory) -> None:
    self.sent_texts: list[tuple[str | None, str, str]] = []
    self.sent_reactions: list[tuple[str | None, str, str, str, str]] = []
    self._messages = messages
    self._counter = 0

  async def send_text(self, account: str | None, jid: str, text: str) -> None:
    self._counter += 1
    self.sent_texts.append((account, jid, text))
    self._messages.records.append(
      ChatMessageRecord(
        chat_jid=jid,
        message_id=f"sent-{self._counter}",
        sender_jid="bot@s.whatsapp.net",
        text=text,
        created_at=datetime(2026, 12, 30, 14, 0, tzinfo=UTC),
      )
    )

  async def send_reaction(
    self, account: str | None, jid: str, message_id: str, sender_jid: str, emoji: str
  ) -> None:
    self.sent_reactions.append((account, jid, message_id, sender_jid, emoji))


class FakeGog:
  def __init__(self) -> None:
    self.created_events: list[dict[str, Any]] = []

  async def calendar_create(
    self,
    *,
    account: str,
    calendar_id: str,
    summary: str,
    start: datetime,
    end: datetime,
    description: str = "",
    location: str = "",
    reminders: Sequence[str] = (),
  ) -> CalendarEventResult:
    self.created_events.append(
      {
        "account": account,
        "calendar_id": calendar_id,
        "summary": summary,
        "start": start,
        "end": end,
        "description": description,
        "reminders": tuple(reminders),
      }
    )
    return CalendarEventResult(
      event_id=f"evt-{len(self.created_events)}",
      html_link=f"https://calendar.google.com/event/{len(self.created_events)}",
    )


class FakeMessageHistory:
  def __init__(self) -> None:
    self.records: list[ChatMessageRecord] = []

  async def get_messages_since(self, chat_jid: str, since: datetime) -> list[ChatMessageRecord]:
    return [record for record in self.records if record.chat_jid == chat_jid]


class FakeAlerts:
  def __init__(self) -> None:
    self.events: list[tuple[AlertLevel, str, str, str]] = []

  def report(self, level: AlertLevel, source: str, context: str, message: str) -> None:
    self.events.append((level, source, context, message))


class FakeContext:
  def __init__(self, now_value: datetime) -> None:
    self.log = logging.getLogger("test.mashov")
    self.defaults = Defaults()
    self.messages = FakeMessageHistory()
    self.whatsapp = FakeWhatsApp(self.messages)
    self.gog = FakeGog()
    self.alerts = FakeAlerts()
    self.storage = InMemoryStorage()
    self._now = now_value
    self.home_assistant = None

  @property
  def now(self):
    return lambda: self._now


class FakeGateway:
  def __init__(
    self,
    *,
    homework: list[HomeworkItem] | None = None,
    summaries: list[LessonSummaryItem] | None = None,
    grades: list[GradeItem] | None = None,
    behavior: list[BehaviorItem] | None = None,
    messages: list[MailMessageItem] | None = None,
    forms: list[IshurItem] | None = None,
    timetable: list[TimetableLesson] | None = None,
  ) -> None:
    self.homework = homework or []
    self.summaries = summaries or []
    self.grades = grades or []
    self.behavior = behavior or []
    self.messages = messages or []
    self.forms = forms or []
    self.timetable = timetable or []
    self.approvals: list[tuple[str, IshurKind, dict[str, Any]]] = []

  async def __aenter__(self) -> Self:
    return self

  async def __aexit__(self, exception_type, exception_value, traceback) -> None:
    return None

  async def get_homework(self, student_id: str) -> list[HomeworkItem]:
    return list(self.homework)

  async def get_lesson_summaries(
    self, student_id: str, *, history_endpoint: str
  ) -> list[LessonSummaryItem]:
    return list(self.summaries)

  async def get_grades(self, student_id: str) -> list[GradeItem]:
    return list(self.grades)

  async def get_behavior(self, student_id: str) -> list[BehaviorItem]:
    return list(self.behavior)

  async def get_messages(self, *, take: int = 20) -> list[MailMessageItem]:
    return list(self.messages)

  async def get_permission_forms(
    self, student_id: str, *, forms_endpoint: str, deep_link_base_url: str
  ) -> list[IshurItem]:
    return list(self.forms)

  async def get_timetable(self, student_id: str) -> list[TimetableLesson]:
    return list(self.timetable)

  async def approve_ishur(
    self,
    *,
    student_id: str,
    kind: IshurKind,
    payload: Mapping[str, Any],
    form_approve_endpoint: str,
    justification_approve_endpoint: str,
  ) -> None:
    self.approvals.append((student_id, kind, dict(payload)))

  async def discover_students(self) -> list[DiscoveredStudent]:
    return []

  async def raw_get(self, path: str) -> Any:
    return {}


@pytest.mark.asyncio
async def test_sync_seeds_first_run_then_sends_new_homework_and_lesson_summary(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setenv("MASHOV_PASSWORD", "secret")
  gateway = FakeGateway(
    homework=[
      HomeworkItem(
        item_key="hw-old",
        subject="מדעים",
        description="לקרוא פרק 1",
        lesson_date=date(2026, 12, 29),
        due_date=date(2026, 12, 30),
      )
    ],
    summaries=[
      LessonSummaryItem(
        item_key="ls-1",
        subject="מתמטיקה",
        summary="מבוא לשברים",
        lesson_date=date(2026, 12, 30),
        lesson_number=2,
      )
    ],
  )
  config = MashovSyncConfig(
    credentials=MashovCredentialsConfig(semel="123456", username="111", keychain_service=""),
    students=[StudentConfig(student_id="child-1", name="נועה")],
    homework=HomeworkConfig(
      calendar=HomeworkCalendarConfig(
        google_account="parent@example.com",
        calendar_id="primary",
      )
    ),
    lesson_summaries=LessonSummariesConfig(),
    seed_on_first_run=True,
  )
  action = MashovSyncAction(
    config,
    RuleInfo(group_jid="120363000000000000@g.us", index=1),
    gateway_factory=lambda credentials: gateway,
  )
  context = FakeContext(datetime(2026, 12, 30, 14, 0, tzinfo=UTC))

  first_sent = await action.poll_once(context)  # type: ignore[arg-type]
  assert first_sent == 0
  assert not context.whatsapp.sent_texts
  assert not context.gog.created_events

  gateway.homework.append(
    HomeworkItem(
      item_key="hw-new",
      subject="אנגלית",
      description="Worksheet page 12",
      lesson_date=date(2026, 12, 30),
      due_date=date(2027, 1, 1),
    )
  )
  gateway.summaries.append(
    LessonSummaryItem(
      item_key="ls-2",
      subject="היסטוריה",
      summary="העלייה השנייה",
      lesson_date=date(2026, 12, 30),
      lesson_number=4,
    )
  )

  second_sent = await action.poll_once(context)  # type: ignore[arg-type]
  assert second_sent == 2
  assert len(context.gog.created_events) == 1
  assert "אנגלית" in context.gog.created_events[0]["summary"]
  assert any("Worksheet page 12" in text for _, _, text in context.whatsapp.sent_texts)
  assert any("העלייה השנייה" in text for _, _, text in context.whatsapp.sent_texts)


@pytest.mark.asyncio
async def test_ishur_prompt_and_thumbs_up_approval_flow(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setenv("MASHOV_PASSWORD", "secret")
  gateway = FakeGateway(
    forms=[
      IshurItem(
        item_key="form-42",
        kind=IshurKind.PERMISSION_FORM,
        title="אישור טיול למדעטק",
        details="הסעה ב-08:00",
        event_date=date(2027, 1, 5),
        deep_link="https://web.mashov.info/students/main/forms/form-42",
        approval_payload={"item_id": "form-42"},
      )
    ]
  )
  config = MashovSyncConfig(
    credentials=MashovCredentialsConfig(semel="123456", username="111", keychain_service=""),
    students=[StudentConfig(student_id="child-1", name="נועה")],
    ishur=IshurConfig(
      permission_forms=True,
      absence_justifications=False,
      allowed_approvers=["+972501234567"],
    ),
  )
  action = MashovSyncAction(
    config,
    RuleInfo(group_jid="120363000000000000@g.us", index=1),
    gateway_factory=lambda credentials: gateway,
  )
  context = FakeContext(datetime(2026, 12, 30, 14, 0, tzinfo=UTC))

  sent = await action.poll_once(context)  # type: ignore[arg-type]
  assert sent == 1
  assert len(context.messages.records) == 1
  prompt_message = context.messages.records[0]
  assert "https://web.mashov.info/students/main/forms/form-42" in prompt_message.text
  assert "👍" in prompt_message.text

  # Unauthorized sender should be ignored
  await action.handle_reaction(
    context,  # type: ignore[arg-type]
    IncomingReaction(
      chat_jid="120363000000000000@g.us",
      group_name="Family",
      target_message_id=prompt_message.message_id,
      sender_jid="972509999999@s.whatsapp.net",
      sender_name="Other",
      sender_phone="972509999999",
      timestamp=datetime(2026, 12, 30, 14, 5, tzinfo=UTC),
      emoji="👍",
    ),
  )
  assert not gateway.approvals

  # Authorized parent reacts 👍 -> approves once and reacts ✅
  await action.handle_reaction(
    context,  # type: ignore[arg-type]
    IncomingReaction(
      chat_jid="120363000000000000@g.us",
      group_name="Family",
      target_message_id=prompt_message.message_id,
      sender_jid="972501234567@s.whatsapp.net",
      sender_name="Parent",
      sender_phone="972501234567",
      timestamp=datetime(2026, 12, 30, 14, 6, tzinfo=UTC),
      emoji="👍",
    ),
  )
  assert len(gateway.approvals) == 1
  assert gateway.approvals[0][0] == "child-1"
  assert gateway.approvals[0][1] == IshurKind.PERMISSION_FORM
  assert context.whatsapp.sent_reactions[-1][4] == "✅"

  # Second 👍 is a no-op (already approved)
  await action.handle_reaction(
    context,  # type: ignore[arg-type]
    IncomingReaction(
      chat_jid="120363000000000000@g.us",
      group_name="Family",
      target_message_id=prompt_message.message_id,
      sender_jid="972501234567@s.whatsapp.net",
      sender_name="Parent",
      sender_phone="972501234567",
      timestamp=datetime(2026, 12, 30, 14, 7, tzinfo=UTC),
      emoji="👍",
    ),
  )
  assert len(gateway.approvals) == 1


@pytest.mark.asyncio
async def test_timetable_changes_seeds_then_reports_per_day_diff(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setenv("MASHOV_PASSWORD", "secret")
  gateway = FakeGateway(
    timetable=[
      TimetableLesson(mashov_day=1, lesson_number=1, subject="עברית"),
      TimetableLesson(mashov_day=1, lesson_number=2, subject="מתמטיקה"),
      TimetableLesson(mashov_day=2, lesson_number=1, subject="אנגלית"),
    ]
  )
  config = MashovSyncConfig.model_validate(
    {
      "credentials": {"semel": "123456", "username": "111", "keychain_service": ""},
      "students": [{"student_id": "child-1", "name": "נועה"}],
      "timetable_changes": True,
    }
  )
  action = MashovSyncAction(
    config,
    RuleInfo(group_jid="120363000000000000@g.us", index=1),
    gateway_factory=lambda credentials: gateway,
  )
  context = FakeContext(datetime(2026, 12, 30, 14, 0, tzinfo=UTC))

  # First poll records baseline silently
  assert await action.poll_once(context) == 0  # type: ignore[arg-type]
  assert not context.whatsapp.sent_texts

  # Unchanged second poll sends nothing
  assert await action.poll_once(context) == 0  # type: ignore[arg-type]

  # Sunday lesson 2 changes from מתמטיקה to מדעים and lesson 3 is added
  gateway.timetable = [
    TimetableLesson(mashov_day=1, lesson_number=1, subject="עברית"),
    TimetableLesson(mashov_day=1, lesson_number=2, subject="מדעים"),
    TimetableLesson(mashov_day=1, lesson_number=3, subject="אומנות"),
    TimetableLesson(mashov_day=2, lesson_number=1, subject="אנגלית"),
  ]
  assert await action.poll_once(context) == 1  # type: ignore[arg-type]
  diff_text = context.whatsapp.sent_texts[-1][2]
  assert "יום ראשון" in diff_text
  assert "מתמטיקה ← מדעים" in diff_text
  assert "נוסף אומנות" in diff_text
  assert "יום שני" not in diff_text


@pytest.mark.asyncio
async def test_morning_briefing_sends_todays_lessons_and_due_homework(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setenv("MASHOV_PASSWORD", "secret")
  # 2026-12-30 is Wednesday -> Python weekday 2 -> Mashov day 4
  gateway = FakeGateway(
    timetable=[
      TimetableLesson(
        mashov_day=4, lesson_number=1, subject="תנ״ך", start_time="08:00", end_time="08:45"
      ),
      TimetableLesson(mashov_day=5, lesson_number=1, subject="גאוגרפיה"),
    ],
    homework=[
      HomeworkItem(
        item_key="hw-today",
        subject="מתמטיקה",
        description="דף עבודה 5",
        lesson_date=date(2026, 12, 28),
        due_date=date(2026, 12, 30),
      ),
      HomeworkItem(
        item_key="hw-later",
        subject="מדעים",
        description="פרויקט",
        lesson_date=date(2026, 12, 28),
        due_date=date(2027, 1, 5),
      ),
    ],
  )
  config = MashovMorningBriefingConfig(
    credentials=MashovCredentialsConfig(semel="123456", username="111", keychain_service=""),
    students=[StudentConfig(student_id="child-1", name="נועה")],
  )
  action = MashovMorningBriefingAction(
    config,
    RuleInfo(group_jid="120363000000000000@g.us", index=1),
    gateway_factory=lambda credentials: gateway,
  )
  context = FakeContext(datetime(2026, 12, 30, 7, 0, tzinfo=UTC))

  sent = await action.send_briefing(context)  # type: ignore[arg-type]
  assert sent
  assert len(context.whatsapp.sent_texts) == 1
  text = context.whatsapp.sent_texts[0][2]
  assert "תנ״ך" in text
  assert "גאוגרפיה" not in text
  assert "דף עבודה 5" in text
  assert "פרויקט" not in text
