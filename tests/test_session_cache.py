"""Tests for shared persistent Mashov session caching and automatic re-login."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from mashov import MashovRequestError
from mashov.models import MashovSession

from waypost_mashov.client import PyMashovGateway, clear_session_cache
from waypost_mashov.credentials import ResolvedCredentials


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
async def test_session_reused_across_sequential_and_concurrent_gateways() -> None:
  clear_session_cache()
  FakeMashovClient.login_count = 0
  FakeMashovClient.expired_tokens.clear()

  async def fetch_once() -> int:
    async with PyMashovGateway(_credentials(), client_factory=FakeMashovClient) as gateway:
      items = await gateway.get_homework("student-1")
      return len(items)

  results = await asyncio.gather(fetch_once(), fetch_once(), fetch_once(), fetch_once())
  assert results == [1, 1, 1, 1]
  assert FakeMashovClient.login_count == 1

  assert await fetch_once() == 1
  assert FakeMashovClient.login_count == 1


@pytest.mark.asyncio
async def test_expired_session_triggers_single_relogin_and_retry() -> None:
  clear_session_cache()
  FakeMashovClient.login_count = 0
  FakeMashovClient.expired_tokens.clear()

  async with PyMashovGateway(_credentials(), client_factory=FakeMashovClient) as gateway:
    items = await gateway.get_homework("student-1")
    assert len(items) == 1
  assert FakeMashovClient.login_count == 1

  FakeMashovClient.expired_tokens.add("csrf-1")

  async with PyMashovGateway(_credentials(), client_factory=FakeMashovClient) as gateway:
    items = await gateway.get_homework("student-1")
    assert len(items) == 1
  assert FakeMashovClient.login_count == 2
