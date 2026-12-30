"""Typed configuration models for Waypost Mashov actions."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator
from waypost.api import ActionConfig, Defaults, is_placeholder

WEEKDAY_TO_PYTHON: dict[str, int] = {
  "mon": 0,
  "tue": 1,
  "wed": 2,
  "thu": 3,
  "fri": 4,
  "sat": 5,
  "sun": 6,
}

DEFAULT_SCHOOL_DAYS: list[str] = ["sun", "mon", "tue", "wed", "thu", "fri"]
DEFAULT_APPROVAL_EMOJIS: list[str] = ["👍", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿"]


def parse_clock_time(raw_value: str) -> time:
  """Parse a 24-hour 'HH:MM' local clock time."""
  text = raw_value.strip()
  parts = text.split(":")
  if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
    raise ValueError(f"invalid time {raw_value!r}; expected 'HH:MM'")
  hour = int(parts[0])
  minute = int(parts[1])
  if not (0 <= hour <= 23 and 0 <= minute <= 59):
    raise ValueError(f"invalid time {raw_value!r}; hour must be 00-23 and minute 00-59")
  return time(hour=hour, minute=minute)


def parse_time_window(raw_window: str) -> tuple[time, time]:
  """Parse a 'HH:MM-HH:MM' local time window (start <= end)."""
  text = raw_window.strip()
  start_raw, separator, end_raw = text.partition("-")
  if not separator:
    raise ValueError(f"invalid poll_window {raw_window!r}; expected 'HH:MM-HH:MM'")
  start_time = parse_clock_time(start_raw)
  end_time = parse_clock_time(end_raw)
  if start_time > end_time:
    raise ValueError(f"invalid poll_window {raw_window!r}; start must not be after end")
  return start_time, end_time


def expand_poll_times(raw_window: str, interval_minutes: int) -> list[time]:
  """Expand a 'HH:MM-HH:MM' window and minute interval into daily schedule clock times."""
  if interval_minutes <= 0:
    raise ValueError("poll_interval_minutes must be positive")
  start_time, end_time = parse_time_window(raw_window)
  anchor = datetime(2026, 1, 1, start_time.hour, start_time.minute)
  limit = datetime(2026, 1, 1, end_time.hour, end_time.minute)
  step = timedelta(minutes=interval_minutes)
  result: list[time] = []
  current = anchor
  while current <= limit:
    result.append(time(hour=current.hour, minute=current.minute))
    current += step
  return result


def validate_days(days: list[str], field_name: str) -> list[str]:
  """Validate weekday names such as 'sun', 'mon', ..., 'sat'."""
  errors: list[str] = []
  if not days:
    errors.append(f"{field_name} must contain at least one weekday")
    return errors
  for day_name in days:
    if day_name.strip().lower() not in WEEKDAY_TO_PYTHON:
      errors.append(
        f"invalid weekday {day_name!r} in {field_name}; expected one of "
        f"{', '.join(WEEKDAY_TO_PYTHON)}"
      )
  return errors


def active_python_weekdays(days: list[str]) -> set[int]:
  """Convert configured weekday names into Python `datetime.weekday()` integers."""
  return {
    WEEKDAY_TO_PYTHON[day_name.strip().lower()]
    for day_name in days
    if day_name.strip().lower() in WEEKDAY_TO_PYTHON
  }


def default_academic_year(now: datetime) -> str:
  """Return the Mashov academic year (ending calendar year, e.g. Sept 2026 -> '2027')."""
  return str(now.year + 1 if now.month >= 9 else now.year)


class MashovCredentialsConfig(BaseModel):
  """Mashov login settings supporting environment variables and macOS Keychain."""

  model_config = ConfigDict(extra="forbid")

  semel: str
  year: str = ""
  username: str = ""
  username_env: str = "MASHOV_USERNAME"
  password_env: str = "MASHOV_PASSWORD"
  keychain_service: str = "mashov-credentials"
  keychain_account: str = ""
  base_url: str = "https://web.mashov.info"

  def validate_fields(self) -> list[str]:
    errors: list[str] = []
    if not self.semel.strip():
      errors.append("credentials.semel is required")
    if not self.username.strip() and not self.username_env.strip():
      errors.append("credentials requires either 'username' or 'username_env'")
    if not self.password_env.strip() and not self.keychain_service.strip():
      errors.append("credentials requires 'password_env' and/or 'keychain_service'")
    return errors


class StudentConfig(BaseModel):
  """One child/student tracked under the Mashov parent account."""

  model_config = ConfigDict(extra="forbid")

  student_id: str
  name: str = ""

  def display_name(self) -> str:
    return self.name.strip() or self.student_id.strip()


class FeatureToggleConfig(BaseModel):
  """Presence of this config enables the feature unless `enabled: false` is set."""

  model_config = ConfigDict(extra="forbid")

  enabled: bool = True


class HomeworkCalendarConfig(BaseModel):
  """Google Calendar event creation settings for newly detected homework."""

  model_config = ConfigDict(extra="forbid")

  enabled: bool = True
  google_account: str = ""
  calendar_id: str = ""
  default_start_time: str = "17:00"
  duration_minutes: int = 60
  reminder_minutes: int = 15
  summary_prefix: str = "שיעורי בית"


class HomeworkConfig(BaseModel):
  """Homework syncing settings; presence enables WhatsApp homework notifications."""

  model_config = ConfigDict(extra="forbid")

  enabled: bool = True
  calendar: HomeworkCalendarConfig | None = None

  @field_validator("calendar", mode="before")
  @classmethod
  def _coerce_bool_calendar(cls, value: object) -> object:
    if isinstance(value, bool):
      return {"enabled": value}
    return value


class LessonSummariesConfig(BaseModel):
  """Hourly lesson summary (what was taught) syncing settings."""

  model_config = ConfigDict(extra="forbid")

  enabled: bool = True
  history_endpoint: str = "/api/students/{student_id}/lessons_history"


class IshurConfig(BaseModel):
  """Parent approval (ishur) polling, deep-linking, and emoji-reaction approval settings."""

  model_config = ConfigDict(extra="forbid")

  enabled: bool = True
  permission_forms: bool = True
  absence_justifications: bool = True
  approval_emojis: list[str] = Field(default_factory=lambda: list(DEFAULT_APPROVAL_EMOJIS))
  allowed_approvers: list[str] = Field(default_factory=list)
  deep_link_base_url: str = "https://web.mashov.info/students/main"
  forms_endpoint: str = "/api/students/{student_id}/forms"
  form_approve_endpoint: str = "/api/students/{student_id}/forms/{item_id}/approve"
  justification_approve_endpoint: str = "/api/students/{student_id}/behave/justify"
  default_justification_id: int = 1


class MashovSyncConfig(ActionConfig):
  """Configuration for the `mashov_sync` hourly polling and reaction-approval action.

  Features default to off (`default_enabled: false`) and are enabled by providing their
  nested config object (or `true` shorthand). Setting `default_enabled: true` enables any
  omitted feature with its default settings while still allowing individual `false` overrides.
  """

  credentials: MashovCredentialsConfig
  students: list[StudentConfig] = Field(default_factory=list)
  whatsapp_account: str = ""
  poll_window: str = "08:00-21:00"
  poll_interval_minutes: int = 60
  poll_days: list[str] = Field(default_factory=lambda: list(DEFAULT_SCHOOL_DAYS))
  default_enabled: bool = False
  homework: HomeworkConfig | None = None
  lesson_summaries: LessonSummariesConfig | None = None
  ishur: IshurConfig | None = None
  grades: FeatureToggleConfig | None = None
  behavior: FeatureToggleConfig | None = None
  messages: FeatureToggleConfig | None = None
  timetable_changes: FeatureToggleConfig | None = None
  seed_on_first_run: bool = True

  @field_validator(
    "homework",
    "lesson_summaries",
    "ishur",
    "grades",
    "behavior",
    "messages",
    "timetable_changes",
    mode="before",
  )
  @classmethod
  def _coerce_bool_feature(cls, value: object) -> object:
    if isinstance(value, bool):
      return {"enabled": value}
    return value

  def with_defaults(self, defaults: Defaults) -> Self:
    homework = self.homework
    if homework is None:
      if not self.default_enabled:
        return self
      homework = HomeworkConfig(calendar=HomeworkCalendarConfig())

    calendar = homework.calendar
    if calendar is None and self.default_enabled:
      calendar = HomeworkCalendarConfig()

    if calendar is None:
      return self

    updated_calendar = calendar.model_copy(
      update={
        "google_account": calendar.google_account or defaults.google_account,
        "calendar_id": (
          calendar.calendar_id or defaults.google_calendar_id or defaults.google_calendar
        ),
      }
    )
    return self.model_copy(
      update={"homework": homework.model_copy(update={"calendar": updated_calendar})}
    )

  def resolved_homework(self) -> HomeworkConfig | None:
    if self.homework is not None:
      return self.homework if self.homework.enabled else None
    return HomeworkConfig() if self.default_enabled else None

  def resolved_homework_calendar(self) -> HomeworkCalendarConfig | None:
    homework = self.resolved_homework()
    if homework is None:
      return None
    if homework.calendar is not None:
      return homework.calendar if homework.calendar.enabled else None
    return HomeworkCalendarConfig() if self.default_enabled else None

  def resolved_lesson_summaries(self) -> LessonSummariesConfig | None:
    if self.lesson_summaries is not None:
      return self.lesson_summaries if self.lesson_summaries.enabled else None
    return LessonSummariesConfig() if self.default_enabled else None

  def resolved_ishur(self) -> IshurConfig | None:
    if self.ishur is not None:
      return self.ishur if self.ishur.enabled else None
    return IshurConfig() if self.default_enabled else None

  def grades_enabled(self) -> bool:
    return self.grades.enabled if self.grades is not None else self.default_enabled

  def behavior_enabled(self) -> bool:
    return self.behavior.enabled if self.behavior is not None else self.default_enabled

  def messages_enabled(self) -> bool:
    return self.messages.enabled if self.messages is not None else self.default_enabled

  def timetable_changes_enabled(self) -> bool:
    return (
      self.timetable_changes.enabled if self.timetable_changes is not None else self.default_enabled
    )

  def any_feature_enabled(self) -> bool:
    return (
      self.resolved_homework() is not None
      or self.resolved_lesson_summaries() is not None
      or self.resolved_ishur() is not None
      or self.grades_enabled()
      or self.behavior_enabled()
      or self.messages_enabled()
      or self.timetable_changes_enabled()
    )

  def get_poll_times(self) -> list[time]:
    if is_placeholder(self.poll_window):
      return []
    return expand_poll_times(self.poll_window, self.poll_interval_minutes)


class MashovMorningBriefingConfig(ActionConfig):
  """Configuration for the `mashov_morning_briefing` daily schedule action."""

  credentials: MashovCredentialsConfig
  students: list[StudentConfig] = Field(default_factory=list)
  whatsapp_account: str = ""
  schedule_time: str = "07:00"
  days: list[str] = Field(default_factory=lambda: list(DEFAULT_SCHOOL_DAYS))
  include_timetable: bool = True
  include_homework_due_today: bool = True

  def get_schedule_time(self) -> time:
    return parse_clock_time(self.schedule_time)
