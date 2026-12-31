"""Tests for shared persistent Mashov session caching and automatic re-login."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from mashov import MashovClient, MashovRequestError
from mashov.models import MashovSession

from waypost_mashov.client import PyMashovGateway, clear_session_cache
from waypost_mashov.credentials import ResolvedCredentials
from waypost_mashov.models import IshurKind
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


def _make_jwt(claims: dict[str, Any]) -> str:
  header = (
    base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode("utf-8"))
    .decode("ascii")
    .rstrip("=")
  )
  payload = base64.urlsafe_b64encode(json.dumps(claims).encode("utf-8")).decode("ascii").rstrip("=")
  return f"{header}.{payload}.signature"


class CountingFileSessionStore(FileSessionStore):
  def __init__(self, directory: Path) -> None:
    super().__init__(directory)
    self.save_count = 0

  def save(self, key: str, session: PersistedSession) -> None:
    self.save_count += 1
    super().save(key, session)


def _mock_client_factory(
  handler: Callable[[httpx.Request], httpx.Response],
) -> Callable[..., MashovClient]:
  def build_client(**kwargs: Any) -> MashovClient:
    client = MashovClient(**kwargs)
    client._http = httpx.AsyncClient(
      base_url=client._base_url,
      headers={"Content-Type": "application/json"},
      transport=httpx.MockTransport(handler),
    )
    return client

  return build_client


@pytest.mark.asyncio
async def test_rotated_set_cookie_updates_cached_and_persisted_session(tmp_path: Path) -> None:
  clear_session_cache()
  store = CountingFileSessionStore(tmp_path)
  token_initial = _make_jwt({"SessionId": "session-1", "UserId": "parent-guid-1", "exp": 1000})
  token_after_homework = _make_jwt(
    {"SessionId": "session-1", "UserId": "parent-guid-1", "exp": 2000}
  )
  token_after_grades = _make_jwt({"SessionId": "session-1", "UserId": "parent-guid-1", "exp": 3000})

  login_calls = 0
  seen_cookies: list[str] = []

  def handler(request: httpx.Request) -> httpx.Response:
    nonlocal login_calls
    if request.url.path == "/api/login":
      login_calls += 1
      return httpx.Response(
        200,
        json={"credential": {"userId": "parent-guid-1"}},
        headers=[
          ("x-csrf-token", "csrf-1"),
          ("set-cookie", "uniquId=unique-1; path=/; secure; httponly"),
          ("set-cookie", f"MashovAuthToken={token_initial}; domain=web.mashov.info; path=/"),
          ("set-cookie", "Csrf-Token=csrf-1; path=/"),
        ],
      )

    seen_cookies.append(request.headers.get("cookie", ""))
    if request.url.path.endswith("/homework"):
      return httpx.Response(
        200,
        json=[],
        headers=[
          (
            "set-cookie",
            f"MashovAuthToken={token_after_homework}; domain=web.mashov.info; path=/; httponly",
          )
        ],
      )
    if request.url.path.endswith("/grades"):
      return httpx.Response(
        200,
        json=[],
        headers=[
          (
            "set-cookie",
            f"MashovAuthToken={token_after_grades}; domain=web.mashov.info; path=/; httponly",
          )
        ],
      )
    if request.url.path.endswith("/behave"):
      return httpx.Response(200, json=[])
    raise AssertionError(f"Unexpected path: {request.url.path}")

  factory = _mock_client_factory(handler)

  # Initial login + two authenticated requests that each rotate MashovAuthToken
  async with PyMashovGateway(
    _credentials(), client_factory=factory, session_store=store
  ) as gateway:
    assert await gateway.get_homework("student-1") == []
    assert await gateway.get_grades("student-1") == []

  assert login_calls == 1
  # 1 save for initial login + 1 coalesced save on __aexit__ for both rotations
  assert store.save_count == 2
  assert f"MashovAuthToken={token_initial}" in seen_cookies[0]
  assert f"MashovAuthToken={token_after_homework}" in seen_cookies[1]
  assert "uniquId=unique-1" in seen_cookies[1]
  assert "Csrf-Token=csrf-1" in seen_cookies[1]

  # Simulate daemon restart: next gateway must restore token_after_grades without logging in
  clear_session_cache()
  async with PyMashovGateway(
    _credentials(), client_factory=factory, session_store=store
  ) as gateway:
    assert await gateway.get_behavior("student-1") == []

  assert login_calls == 1
  assert f"MashovAuthToken={token_after_grades}" in seen_cookies[2]
  # No Set-Cookie returned by /behave, so no extra store write
  assert store.save_count == 2


@pytest.mark.asyncio
async def test_rotated_csrf_cookie_updates_header_and_persists(tmp_path: Path) -> None:
  clear_session_cache()
  store = CountingFileSessionStore(tmp_path)
  seen_csrf_headers: list[str] = []
  seen_cookies: list[str] = []

  def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/login":
      return httpx.Response(
        200,
        json={},
        headers=[
          ("x-csrf-token", "csrf-1"),
          ("set-cookie", "MashovAuthToken=token-1; path=/"),
          ("set-cookie", "Csrf-Token=csrf-1; path=/"),
        ],
      )
    seen_csrf_headers.append(request.headers.get("x-csrf-token", ""))
    seen_cookies.append(request.headers.get("cookie", ""))
    if request.url.path.endswith("/homework"):
      return httpx.Response(
        200,
        json=[],
        headers=[("set-cookie", "Csrf-Token=csrf-2; path=/")],
      )
    if request.url.path.endswith("/grades"):
      return httpx.Response(200, json=[])
    raise AssertionError(f"Unexpected path: {request.url.path}")

  factory = _mock_client_factory(handler)
  async with PyMashovGateway(
    _credentials(), client_factory=factory, session_store=store
  ) as gateway:
    await gateway.get_homework("student-1")
    await gateway.get_grades("student-1")

  assert seen_csrf_headers == ["csrf-1", "csrf-2"]
  assert "Csrf-Token=csrf-2" in seen_cookies[1]


@pytest.mark.asyncio
async def test_auth_timeout_status_419_relogs_in_and_clears_stale_cookies(tmp_path: Path) -> None:
  clear_session_cache()
  store = CountingFileSessionStore(tmp_path)
  login_calls = 0
  grades_attempts = 0
  seen_grades_cookies: list[str] = []

  def handler(request: httpx.Request) -> httpx.Response:
    nonlocal login_calls, grades_attempts
    if request.url.path == "/api/login":
      login_calls += 1
      return httpx.Response(
        200,
        json={},
        headers=[
          ("x-csrf-token", f"csrf-{login_calls}"),
          ("set-cookie", f"MashovAuthToken=token-{login_calls}; path=/"),
          ("set-cookie", f"Csrf-Token=csrf-{login_calls}; path=/"),
        ],
      )
    if request.url.path.endswith("/homework"):
      return httpx.Response(
        200,
        json=[],
        headers=[("set-cookie", "StaleExtra=should-not-survive; path=/")],
      )
    if request.url.path.endswith("/grades"):
      grades_attempts += 1
      seen_grades_cookies.append(request.headers.get("cookie", ""))
      if grades_attempts == 1:
        return httpx.Response(419, text="Session expired")
      return httpx.Response(200, json=[])
    raise AssertionError(f"Unexpected path: {request.url.path}")

  factory = _mock_client_factory(handler)
  async with PyMashovGateway(
    _credentials(), client_factory=factory, session_store=store
  ) as gateway:
    await gateway.get_homework("student-1")
    await gateway.get_grades("student-1")

  assert login_calls == 2
  assert grades_attempts == 2
  assert "MashovAuthToken=token-2" in seen_grades_cookies[1]
  assert "StaleExtra=" not in seen_grades_cookies[1]


@pytest.mark.asyncio
async def test_approve_ishur_extracts_parent_user_id_from_jwt_without_extra_login(
  tmp_path: Path,
) -> None:
  clear_session_cache()
  store = CountingFileSessionStore(tmp_path)
  jwt_token = _make_jwt({"UserId": "parent-guid-42", "exp": 5000})
  login_calls = 0
  submitted_bodies: list[dict[str, Any]] = []

  def handler(request: httpx.Request) -> httpx.Response:
    nonlocal login_calls
    if request.url.path == "/api/login":
      login_calls += 1
      return httpx.Response(
        200,
        json={"credential": {"userId": "parent-guid-42"}},
        headers=[
          ("x-csrf-token", "csrf-1"),
          ("set-cookie", f"MashovAuthToken={jwt_token}; path=/"),
          ("set-cookie", "Csrf-Token=csrf-1; path=/"),
        ],
      )
    if request.method == "GET" and request.url.path.endswith("/homework"):
      return httpx.Response(200, json=[])
    if request.method == "PUT":
      submitted_bodies.append(json.loads(request.content.decode("utf-8")))
      return httpx.Response(200, json={})
    raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

  factory = _mock_client_factory(handler)
  async with PyMashovGateway(
    _credentials(), client_factory=factory, session_store=store
  ) as gateway:
    await gateway.get_homework("student-1")
  assert login_calls == 1

  # Simulate restart and approve a permission form using only the persisted session JWT
  clear_session_cache()
  async with PyMashovGateway(
    _credentials(), client_factory=factory, session_store=store
  ) as gateway:
    await gateway.approve_ishur(
      student_id="student-1",
      kind=IshurKind.PERMISSION_FORM,
      payload={"item_id": "99", "has_questions": False},
      form_approve_endpoint="/api/students/{student_id}/schoolActivities/{item_id}",
      justification_approve_endpoint="/api/students/{student_id}/behave/justify",
    )

  assert login_calls == 1
  assert len(submitted_bodies) == 1
  assert submitted_bodies[0]["userId"] == "parent-guid-42"
