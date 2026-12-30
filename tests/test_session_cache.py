"""Tests for shared persistent Mashov session caching and automatic re-login."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from mashov import MashovRequestError
from mashov.models import MashovSession

from waypost_mashov.client import PyMashovGateway, clear_session_cache
from waypost_mashov.credentials import ResolvedCredentials
from waypost_mashov.session_store import FileSessionStore, PersistedSession


class FakeMashovClient:
  login_count = 0
  expired_tokens: set[str] = set()

  def __init__(self, **kwargs: Any) -> None:
    self._session: MashovSession | None = None

  async def __aenter__(self) -> FakeMashovClient:
    return self

  async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
    return None

  async def login(self) -> MashovSession:
    await asyncio.sleep(0)
    FakeMashovClient.login_count += 1
    session = MashovSession(
      csrf_header_token=f"csrf-{FakeMashovClient.login_count}",
      cookie_header=f"MashovAuthToken=token-{FakeMashovClient.login_count}",
      base_url="https://web.mashov.info",
      year="2027",
    )
    self._session = session
    return session

  async def get_homework(self, student_id: str) -> list[dict[str, Any]]:
    assert self._session is not None
    if self._session.csrf_header_token in FakeMashovClient.expired_tokens:
      raise MashovRequestError("GET /api/students/1/homework failed (401): Unauthorized")
    return [
      {
        "lessonId": 1,
        "subjectName": "עברית",
        "homework": "קריאה",
        "lessonDate": "2026-12-30T00:00:00",
      }
    ]


def _credentials() -> ResolvedCredentials:
  return ResolvedCredentials(
    username="345459069",
    password="secret",
    semel="416982",
    year="2027",
    base_url="https://web.mashov.info",
  )


@pytest.mark.asyncio
async def test_session_reused_across_sequential_and_concurrent_gateways(tmp_path: Path) -> None:
  clear_session_cache()
  FakeMashovClient.login_count = 0
  FakeMashovClient.expired_tokens.clear()
  store = FileSessionStore(tmp_path)

  async def fetch_once() -> int:
    async with PyMashovGateway(
      _credentials(), client_factory=FakeMashovClient, session_store=store
    ) as gateway:
      items = await gateway.get_homework("student-1")
      return len(items)

  results = await asyncio.gather(fetch_once(), fetch_once(), fetch_once(), fetch_once())
  assert results == [1, 1, 1, 1]
  assert FakeMashovClient.login_count == 1

  assert await fetch_once() == 1
  assert FakeMashovClient.login_count == 1


@pytest.mark.asyncio
async def test_persisted_session_avoids_login_after_restart(tmp_path: Path) -> None:
  clear_session_cache()
  FakeMashovClient.login_count = 0
  FakeMashovClient.expired_tokens.clear()
  store = FileSessionStore(tmp_path)

  # First process logs in and persists session
  async with PyMashovGateway(
    _credentials(), client_factory=FakeMashovClient, session_store=store
  ) as gateway:
    assert len(await gateway.get_homework("student-1")) == 1
  assert FakeMashovClient.login_count == 1

  # Simulate daemon restart by clearing in-memory cache
  clear_session_cache()

  # Second process restores persisted session with zero logins
  async with PyMashovGateway(
    _credentials(), client_factory=FakeMashovClient, session_store=store
  ) as gateway:
    assert len(await gateway.get_homework("student-1")) == 1
  assert FakeMashovClient.login_count == 1


@pytest.mark.asyncio
async def test_expired_persisted_session_relogs_in_and_updates_store(tmp_path: Path) -> None:
  clear_session_cache()
  FakeMashovClient.login_count = 0
  FakeMashovClient.expired_tokens.clear()
  store = FileSessionStore(tmp_path)

  async with PyMashovGateway(
    _credentials(), client_factory=FakeMashovClient, session_store=store
  ) as gateway:
    assert len(await gateway.get_homework("student-1")) == 1
  assert FakeMashovClient.login_count == 1

  # Simulate restart after server expired the old session token
  clear_session_cache()
  FakeMashovClient.expired_tokens.add("csrf-1")

  async with PyMashovGateway(
    _credentials(), client_factory=FakeMashovClient, session_store=store
  ) as gateway:
    assert len(await gateway.get_homework("student-1")) == 1
  assert FakeMashovClient.login_count == 2

  # Another restart now loads the refreshed token (csrf-2) with zero logins
  clear_session_cache()
  async with PyMashovGateway(
    _credentials(), client_factory=FakeMashovClient, session_store=store
  ) as gateway:
    assert len(await gateway.get_homework("student-1")) == 1
  assert FakeMashovClient.login_count == 2


def test_file_session_store_round_trip_and_permissions(tmp_path: Path) -> None:
  store = FileSessionStore(tmp_path / "sessions")
  original = PersistedSession(
    csrf_header_token="csrf-abc",
    cookie_header="MashovAuthToken=xyz",
    base_url="https://web.mashov.info",
    year="2027",
    parent_user_id="parent-123",
  )
  store.save("416982:2027:user@https://web.mashov.info", original)
  loaded = store.load("416982:2027:user@https://web.mashov.info")
  assert loaded == original

  files = list((tmp_path / "sessions").glob("*.json"))
  assert len(files) == 1
  assert (files[0].stat().st_mode & 0o777) == 0o600
