"""Tests for configuration validation, schedule expansion, and credential resolution."""

from __future__ import annotations

from datetime import UTC, datetime, time

import pytest
from waypost.api import Defaults

from waypost_mashov.config import (
  HomeworkCalendarConfig,
  HomeworkConfig,
  IshurConfig,
  MashovCredentialsConfig,
  MashovSyncConfig,
  StudentConfig,
  default_academic_year,
  expand_poll_times,
)
from waypost_mashov.credentials import MashovCredentialsError, resolve_credentials


def test_expand_poll_times_hourly() -> None:
  times = expand_poll_times("08:00-11:00", 60)
  assert times == [time(8, 0), time(9, 0), time(10, 0), time(11, 0)]


def test_default_poll_interval_is_thirty_minutes() -> None:
  config = MashovSyncConfig(
    credentials=MashovCredentialsConfig(semel="123456", username="111"),
    students=[StudentConfig(student_id="student-1", name="Noa")],
  )
  assert config.poll_interval_minutes == 30
  assert expand_poll_times("08:00-09:30", config.poll_interval_minutes) == [
    time(8, 0),
    time(8, 30),
    time(9, 0),
    time(9, 30),
  ]


def test_default_academic_year_rolls_over_in_september() -> None:
  assert default_academic_year(datetime(2026, 8, 31, tzinfo=UTC)) == "2026"
  assert default_academic_year(datetime(2026, 9, 1, tzinfo=UTC)) == "2027"
  assert default_academic_year(datetime(2026, 12, 30, tzinfo=UTC)) == "2027"


def test_features_default_off_unless_configured() -> None:
  config = MashovSyncConfig(
    credentials=MashovCredentialsConfig(semel="123456", username="111"),
    students=[StudentConfig(student_id="student-1", name="Noa")],
  )
  assert not config.any_feature_enabled()
  assert config.resolved_homework() is None
  assert config.resolved_homework_calendar() is None
  assert config.resolved_lesson_summaries() is None
  assert config.resolved_ishur() is None
  assert not config.grades_enabled()
  assert not config.behavior_enabled()
  assert not config.messages_enabled()


def test_nested_configs_and_bool_shorthand_imply_enabled() -> None:
  config = MashovSyncConfig.model_validate(
    {
      "credentials": {"semel": "123456", "username": "111"},
      "students": [{"student_id": "student-1", "name": "Noa"}],
      "homework": {"calendar": {"default_start_time": "18:00"}},
      "lesson_summaries": True,
      "ishur": {"allowed_approvers": ["+972501234567"]},
      "grades": True,
    }
  )
  assert config.any_feature_enabled()
  assert config.resolved_homework() is not None
  calendar = config.resolved_homework_calendar()
  assert calendar is not None
  assert calendar.default_start_time == "18:00"
  assert config.resolved_lesson_summaries() is not None
  assert config.resolved_ishur() is not None
  assert config.grades_enabled()
  assert not config.behavior_enabled()
  assert not config.messages_enabled()


def test_default_enabled_true_enables_omitted_features_with_explicit_false_override() -> None:
  config = MashovSyncConfig.model_validate(
    {
      "credentials": {"semel": "123456", "username": "111"},
      "students": [{"student_id": "student-1", "name": "Noa"}],
      "default_enabled": True,
      "grades": False,
      "homework": {"calendar": False},
    }
  )
  assert config.resolved_homework() is not None
  assert config.resolved_homework_calendar() is None
  assert config.resolved_lesson_summaries() is not None
  assert config.resolved_ishur() is not None
  assert not config.grades_enabled()
  assert config.behavior_enabled()
  assert config.messages_enabled()


def test_sync_config_inherits_google_defaults() -> None:
  config = MashovSyncConfig(
    credentials=MashovCredentialsConfig(semel="123456", username="111"),
    students=[StudentConfig(student_id="student-1", name="Noa")],
    homework=HomeworkConfig(calendar=HomeworkCalendarConfig()),
    ishur=IshurConfig(),
  )
  merged = config.with_defaults(
    Defaults(google_account="parent@example.com", google_calendar_id="family-cal")
  )
  calendar = merged.resolved_homework_calendar()
  assert calendar is not None
  assert calendar.google_account == "parent@example.com"
  assert calendar.calendar_id == "family-cal"


def test_sync_config_default_enabled_inherits_google_defaults() -> None:
  config = MashovSyncConfig(
    credentials=MashovCredentialsConfig(semel="123456", username="111"),
    students=[StudentConfig(student_id="student-1", name="Noa")],
    default_enabled=True,
  )
  merged = config.with_defaults(
    Defaults(google_account="parent@example.com", google_calendar_id="family-cal")
  )
  calendar = merged.resolved_homework_calendar()
  assert calendar is not None
  assert calendar.google_account == "parent@example.com"
  assert calendar.calendar_id == "family-cal"


def test_resolve_credentials_from_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setenv("TEST_MASHOV_USER", "999888777")
  monkeypatch.setenv("TEST_MASHOV_PASS", "super-secret")
  config = MashovCredentialsConfig(
    semel="555111",
    username_env="TEST_MASHOV_USER",
    password_env="TEST_MASHOV_PASS",
    keychain_service="",
  )
  resolved = resolve_credentials(config, default_year="2027")
  assert resolved.username == "999888777"
  assert resolved.password == "super-secret"
  assert resolved.semel == "555111"
  assert resolved.year == "2027"


def test_resolve_credentials_falls_back_to_macos_keychain(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.delenv("TEST_MASHOV_PASS", raising=False)
  monkeypatch.setattr(
    "waypost_mashov.credentials._read_macos_keychain_secret",
    lambda service, account: (
      "keychain-secret" if (service, account) == ("mashov-credentials", "123456789") else None
    ),
  )
  config = MashovCredentialsConfig(
    semel="555111",
    username="123456789",
    password_env="TEST_MASHOV_PASS",
    keychain_service="mashov-credentials",
  )
  resolved = resolve_credentials(config, default_year="2027")
  assert resolved.password == "keychain-secret"


def test_resolve_credentials_raises_when_password_missing(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.delenv("TEST_MASHOV_PASS", raising=False)
  monkeypatch.setattr(
    "waypost_mashov.credentials._read_macos_keychain_secret",
    lambda service, account: None,
  )
  config = MashovCredentialsConfig(
    semel="555111",
    username="123456789",
    password_env="TEST_MASHOV_PASS",
    keychain_service="mashov-credentials",
  )
  with pytest.raises(MashovCredentialsError, match="TEST_MASHOV_PASS"):
    resolve_credentials(config, default_year="2027")
