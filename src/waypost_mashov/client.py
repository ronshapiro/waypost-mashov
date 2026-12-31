"""Async Mashov client built on top of `pymashov` with typed parsers and approval helpers."""

from __future__ import annotations

import base64
import html
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from types import TracebackType
from typing import TYPE_CHECKING, Any, Protocol, Self, TypeVar

from mashov import MashovClient, MashovError, MashovRequestError
from mashov.models import MashovSession
from waypost.api import RunLocks

if TYPE_CHECKING:
  import httpx

from waypost_mashov.credentials import ResolvedCredentials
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
  stable_content_hash,
)
from waypost_mashov.session_store import (
  PersistedSession,
  SessionStore,
  default_session_store,
)

log = logging.getLogger(__name__)

_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
_WHITESPACE_PATTERN = re.compile(r"\s+")


def _strip_html(raw_text: str, *, max_length: int = 350) -> str:
  """Convert HTML fragments from Mashov descriptions into clean plain text."""
  cleaned = html.unescape(_HTML_TAG_PATTERN.sub(" ", raw_text))
  cleaned = _WHITESPACE_PATTERN.sub(" ", cleaned).strip()
  if len(cleaned) > max_length:
    return cleaned[: max_length - 3].rstrip() + "..."
  return cleaned


def _string_field(mapping: Mapping[str, Any], *keys: str) -> str:
  for key in keys:
    value = mapping.get(key)
    if value is not None:
      text = str(value).strip()
      if text:
        return text
  return ""


def _int_field(mapping: Mapping[str, Any], *keys: str) -> int | None:
  for key in keys:
    value = mapping.get(key)
    if value is None or value == "":
      continue
    try:
      return int(value)
    except (TypeError, ValueError):
      continue
  return None


def _date_field(mapping: Mapping[str, Any], *keys: str) -> date | None:
  raw_value = _string_field(mapping, *keys)
  if not raw_value:
    return None
  normalized = raw_value.replace("Z", "+00:00")
  try:
    return datetime.fromisoformat(normalized).date()
  except ValueError:
    pass
  if len(raw_value) >= 10:
    try:
      return date.fromisoformat(raw_value[:10])
    except ValueError:
      return None
  return None


def parse_homework_items(raw_items: Any) -> list[HomeworkItem]:
  """Normalize raw `/homework` JSON into `HomeworkItem` instances."""
  if not isinstance(raw_items, list):
    return []
  parsed: list[HomeworkItem] = []
  for entry in raw_items:
    if not isinstance(entry, Mapping):
      continue
    description = _string_field(entry, "homework", "description", "task", "text")
    if not description:
      continue
    subject = _string_field(entry, "subjectName", "subject", "groupName") or "כללי"
    lesson_date = _date_field(entry, "lessonDate", "date")
    due_date = _date_field(entry, "dueDate", "submissionDate", "homeworkDueDate") or lesson_date
    teacher = _string_field(entry, "teacherName", "teacher", "reporterName")
    lesson_topic = _string_field(entry, "lessonTopic", "topic", "lessonSummary", "subjectTopic")
    raw_identifier = _string_field(entry, "lessonId", "homeworkId", "id")
    item_key = raw_identifier or stable_content_hash(
      subject,
      description,
      lesson_date.isoformat() if lesson_date else "",
    )
    parsed.append(
      HomeworkItem(
        item_key=item_key,
        subject=subject,
        description=description,
        lesson_date=lesson_date,
        due_date=due_date,
        teacher=teacher,
        lesson_topic=lesson_topic,
      )
    )
  return parsed


def parse_lesson_summaries(raw_items: Any) -> list[LessonSummaryItem]:
  """Normalize raw lesson history or homework payloads containing lesson topics/summaries."""
  if not isinstance(raw_items, list):
    return []
  parsed: list[LessonSummaryItem] = []
  for entry in raw_items:
    if not isinstance(entry, Mapping):
      continue
    summary = _string_field(
      entry,
      "remark",
      "lessonTopic",
      "topic",
      "lessonSummary",
      "summary",
      "taughtMaterial",
      "description",
      "message",
    )
    if not summary:
      continue
    subject = _string_field(entry, "subjectName", "subject", "groupName") or "כללי"
    lesson_date = _date_field(entry, "lessonDate", "date", "maakavDate")
    lesson_number = _int_field(entry, "lesson", "lessonNumber", "hour")
    teacher = _string_field(entry, "teacherName", "teacher", "reporterName")
    raw_identifier = _string_field(entry, "lessonId", "maakavId", "id")
    item_key = raw_identifier or stable_content_hash(
      subject,
      lesson_date.isoformat() if lesson_date else "",
      str(lesson_number or ""),
    )
    parsed.append(
      LessonSummaryItem(
        item_key=item_key,
        subject=subject,
        summary=summary,
        lesson_date=lesson_date,
        lesson_number=lesson_number,
        teacher=teacher,
      )
    )
  return parsed


def parse_grades(raw_items: Any) -> list[GradeItem]:
  """Normalize raw `/grades` JSON into `GradeItem` instances."""
  if not isinstance(raw_items, list):
    return []
  parsed: list[GradeItem] = []
  for entry in raw_items:
    if not isinstance(entry, Mapping):
      continue
    grade_value = _string_field(entry, "grade", "textualGrade", "rangeGrade")
    if not grade_value:
      continue
    subject = _string_field(entry, "subjectName", "subject") or "כללי"
    event_name = _string_field(entry, "gradingEvent", "eventName", "title") or "ציון"
    event_date = _date_field(entry, "eventDate", "timestamp", "date")
    teacher = _string_field(entry, "teacherName", "teacher")
    notes = _string_field(entry, "gradeNote", "notes", "comment")
    raw_identifier = _string_field(entry, "gradingEventId", "id")
    item_key = raw_identifier or stable_content_hash(
      subject,
      event_name,
      grade_value,
      event_date.isoformat() if event_date else "",
    )
    parsed.append(
      GradeItem(
        item_key=item_key,
        subject=subject,
        event_name=event_name,
        grade=grade_value,
        event_date=event_date,
        teacher=teacher,
        notes=notes,
      )
    )
  return parsed


def parse_behavior_items(raw_items: Any) -> list[BehaviorItem]:
  """Normalize raw `/behave` JSON into `BehaviorItem` instances."""
  if not isinstance(raw_items, list):
    return []
  parsed: list[BehaviorItem] = []
  for entry in raw_items:
    if not isinstance(entry, Mapping):
      continue
    event_name = _string_field(entry, "achvaName", "eventName", "text", "description")
    if not event_name:
      continue
    subject = _string_field(entry, "subject", "subjectName") or "כללי"
    lesson_date = _date_field(entry, "lessonDate", "date")
    lesson_number = _int_field(entry, "lesson", "lessonNumber")
    reporter = _string_field(entry, "reporter", "reporterName", "teacherName")
    justification_id = _int_field(entry, "justificationId")
    justification = _string_field(entry, "justification")
    group_id = _int_field(entry, "groupId")
    raw_identifier = _string_field(entry, "eventCode", "lessonId", "id")
    item_key = raw_identifier or stable_content_hash(
      subject,
      event_name,
      lesson_date.isoformat() if lesson_date else "",
      str(lesson_number or ""),
      str(group_id or ""),
    )
    parsed.append(
      BehaviorItem(
        item_key=item_key,
        subject=subject,
        event_name=event_name,
        lesson_date=lesson_date,
        lesson_number=lesson_number,
        reporter=reporter,
        justification_id=-1 if justification_id is None else justification_id,
        justification=justification,
        group_id=group_id,
        raw_payload=dict(entry),
      )
    )
  return parsed


def parse_mail_messages(raw_items: Any) -> list[MailMessageItem]:
  """Normalize raw `/mail/inbox/conversations` JSON into `MailMessageItem` instances."""
  if not isinstance(raw_items, list):
    return []
  parsed: list[MailMessageItem] = []
  for entry in raw_items:
    if not isinstance(entry, Mapping):
      continue
    subject = _string_field(entry, "subject", "title") or "(ללא נושא)"
    sender_name = _string_field(entry, "senderName", "fromName", "sender") or "משו״ב"
    sent_at = _string_field(entry, "sendTime", "lastUpdate", "date")
    body = _string_field(entry, "body", "snippet", "preview", "message")
    raw_identifier = _string_field(entry, "conversationId", "messageId", "id")
    item_key = raw_identifier or stable_content_hash(subject, sender_name, sent_at)
    raw_files = entry.get("files")
    has_attachments = entry.get("hasAttachments") is True or (
      isinstance(raw_files, list) and len(raw_files) > 0
    )
    parsed.append(
      MailMessageItem(
        item_key=item_key,
        subject=subject,
        sender_name=sender_name,
        sent_at=sent_at,
        body=body,
        has_attachments=has_attachments,
      )
    )
  return parsed


def parse_permission_forms(raw_items: Any, *, deep_link_base_url: str) -> list[IshurItem]:
  """Normalize raw parent permission-slip / form entries into pending `IshurItem`s."""
  if not isinstance(raw_items, list):
    return []
  parsed: list[IshurItem] = []
  base_url = deep_link_base_url.rstrip("/")
  for entry in raw_items:
    if not isinstance(entry, Mapping):
      continue
    if (
      entry.get("isAnswered")
      or entry.get("isApproved")
      or entry.get("approved")
      or entry.get("signed")
    ):
      continue
    status = _string_field(entry, "status").lower()
    if status in {"approved", "signed", "completed", "done"}:
      continue
    title = _string_field(entry, "title", "formName", "subject", "name") or "אישור הורים"
    raw_details = _string_field(entry, "description", "details", "text", "body", "message")
    details = _strip_html(raw_details) if "<" in raw_details else raw_details
    event_date = _date_field(
      entry,
      "activityStartDate",
      "eventDate",
      "endAnswerDate",
      "dueDate",
      "date",
      "expirationDate",
    )
    raw_identifier = _string_field(entry, "formId", "approvalId", "id")
    item_key = raw_identifier or stable_content_hash(
      title,
      details,
      event_date.isoformat() if event_date else "",
    )
    deep_link = _string_field(entry, "url", "deepLink", "link")
    if not deep_link:
      deep_link = f"{base_url}/schoolActivities"
    parsed.append(
      IshurItem(
        item_key=item_key,
        kind=IshurKind.PERMISSION_FORM,
        title=title,
        details=details,
        event_date=event_date,
        deep_link=deep_link,
        approval_payload={
          "item_id": item_key,
          "title": title,
          "has_questions": isinstance(entry.get("activityData"), str)
          and len(str(entry.get("activityData")).strip()) > 0,
          "raw": dict(entry),
        },
      )
    )
  return parsed


def build_absence_ishur_items(
  behavior_items: list[BehaviorItem],
  *,
  deep_link_base_url: str,
  default_justification_id: int,
) -> list[IshurItem]:
  """Convert unjustified absence/lateness behavior records into pending `IshurItem`s."""
  base_url = deep_link_base_url.rstrip("/")
  result: list[IshurItem] = []
  for item in behavior_items:
    if not item.needs_justification():
      continue
    lesson_part = f" (שיעור {item.lesson_number})" if item.lesson_number is not None else ""
    title = f"{item.event_name} — {item.subject}{lesson_part}"
    details_parts: list[str] = []
    if item.lesson_date:
      details_parts.append(f"תאריך: {item.lesson_date.isoformat()}")
    if item.reporter:
      details_parts.append(f"דווח ע״י: {item.reporter}")
    result.append(
      IshurItem(
        item_key=f"absence:{item.item_key}",
        kind=IshurKind.ABSENCE_JUSTIFICATION,
        title=title,
        details=" | ".join(details_parts),
        event_date=item.lesson_date,
        deep_link=f"{base_url}/behave",
        approval_payload={
          "item_id": item.item_key,
          "groupId": item.group_id,
          "lesson": item.lesson_number,
          "lessonDate": item.lesson_date.isoformat() if item.lesson_date else "",
          "justificationId": default_justification_id,
          "raw": dict(item.raw_payload),
        },
      )
    )
  return result


def parse_timetable(raw_timetable: Any, raw_bells: Any = None) -> list[TimetableLesson]:
  """Normalize `/timetable` and optional `/bells` JSON into `TimetableLesson` instances."""
  bell_times: dict[int, tuple[str, str]] = {}
  if isinstance(raw_bells, list):
    for bell in raw_bells:
      if not isinstance(bell, Mapping):
        continue
      number = _int_field(bell, "lessonNumber", "lesson")
      if number is not None:
        bell_times[number] = (
          _string_field(bell, "startTime"),
          _string_field(bell, "endTime"),
        )

  if not isinstance(raw_timetable, list):
    return []
  parsed: list[TimetableLesson] = []
  for entry in raw_timetable:
    if not isinstance(entry, Mapping):
      continue
    table_data = entry.get("timeTable")
    details = entry.get("groupDetails")
    table_mapping = table_data if isinstance(table_data, Mapping) else entry
    details_mapping = details if isinstance(details, Mapping) else entry
    mashov_day = _int_field(table_mapping, "day")
    lesson_number = _int_field(table_mapping, "lesson", "hour")
    if mashov_day is None or lesson_number is None:
      continue
    subject = _string_field(details_mapping, "subjectName", "subject") or "שיעור"
    room = _string_field(table_mapping, "roomNum", "room")
    teachers_raw = details_mapping.get("groupTeachers")
    teachers: list[str] = []
    if isinstance(teachers_raw, list):
      for teacher_entry in teachers_raw:
        if isinstance(teacher_entry, Mapping):
          teacher_name = _string_field(teacher_entry, "teacherName", "name")
          if teacher_name:
            teachers.append(teacher_name)
    start_time, end_time = bell_times.get(lesson_number, ("", ""))
    parsed.append(
      TimetableLesson(
        mashov_day=mashov_day,
        lesson_number=lesson_number,
        subject=subject,
        room=room,
        teachers=tuple(teachers),
        start_time=start_time,
        end_time=end_time,
      )
    )
  parsed.sort(key=lambda lesson: (lesson.mashov_day, lesson.lesson_number))
  return parsed


class MashovGateway(Protocol):
  """Protocol for Mashov API operations (enables clean testing without live network calls)."""

  async def __aenter__(self) -> Self: ...

  async def __aexit__(
    self,
    exception_type: type[BaseException] | None,
    exception_value: BaseException | None,
    traceback: TracebackType | None,
  ) -> None: ...

  async def get_homework(self, student_id: str) -> list[HomeworkItem]: ...

  async def get_lesson_summaries(
    self, student_id: str, *, history_endpoint: str
  ) -> list[LessonSummaryItem]: ...

  async def get_grades(self, student_id: str) -> list[GradeItem]: ...

  async def get_behavior(self, student_id: str) -> list[BehaviorItem]: ...

  async def get_messages(self, *, take: int = 20) -> list[MailMessageItem]: ...

  async def get_permission_forms(
    self,
    student_id: str,
    *,
    forms_endpoint: str,
    deep_link_base_url: str,
  ) -> list[IshurItem]: ...

  async def get_timetable(self, student_id: str) -> list[TimetableLesson]: ...

  async def approve_ishur(
    self,
    *,
    student_id: str,
    kind: IshurKind,
    payload: Mapping[str, Any],
    form_approve_endpoint: str,
    justification_approve_endpoint: str,
  ) -> None: ...

  async def discover_students(self) -> list[DiscoveredStudent]: ...

  async def raw_get(self, path: str) -> Any: ...


_T = TypeVar("_T")


@dataclass(frozen=True)
class _SessionCacheKey:
  base_url: str
  semel: str
  year: str
  username: str


@dataclass(frozen=True)
class _CachedSession:
  session: MashovSession
  parent_user_id: str = ""


_session_cache: dict[_SessionCacheKey, _CachedSession] = {}
_persisted_sessions: dict[_SessionCacheKey, _CachedSession] = {}
_session_locks = RunLocks()


def clear_session_cache() -> None:
  """Clear all cached Mashov sessions (primarily for tests)."""
  _session_cache.clear()
  _persisted_sessions.clear()


def _is_auth_expired_error(error: MashovRequestError) -> bool:
  """True when Mashov rejected a request due to an expired or unauthorized session."""
  message = str(error)
  return any(f"failed ({status_code})" in message for status_code in (401, 403, 419, 440))


def _parse_cookie_header(cookie_header: str) -> dict[str, str]:
  """Parse a `Cookie` header string into an ordered name-to-value mapping."""
  cookies: dict[str, str] = {}
  for entry in cookie_header.split(";"):
    stripped = entry.strip()
    if "=" not in stripped:
      continue
    raw_name, raw_value = stripped.split("=", 1)
    cookie_name = raw_name.strip()
    cookie_value = raw_value.strip()
    if cookie_name and cookie_value:
      cookies[cookie_name] = cookie_value
  return cookies


def _extract_jwt_user_id(mashov_auth_token: str | None) -> str:
  """Extract the parent `UserId` claim from a Mashov JWT without making a login request."""
  if not mashov_auth_token:
    return ""
  segments = mashov_auth_token.split(".")
  if len(segments) < 2:
    return ""
  payload_segment = segments[1]
  padded_segment = payload_segment + "=" * (-len(payload_segment) % 4)
  try:
    decoded_payload = base64.urlsafe_b64decode(padded_segment).decode("utf-8")
    claims = json.loads(decoded_payload)
  except (ValueError, UnicodeDecodeError):
    return ""
  if not isinstance(claims, Mapping):
    return ""
  return _string_field(claims, "UserId", "userId")


def _session_user_id(session: MashovSession) -> str:
  """Extract the parent `UserId` claim from a `MashovSession`'s JWT cookie if present."""
  token = session.mashov_auth_token or _parse_cookie_header(session.cookie_header).get(
    "MashovAuthToken"
  )
  return _extract_jwt_user_id(token)


def _merge_session_from_response(
  session: MashovSession,
  response: httpx.Response,
) -> MashovSession | None:
  """Return an updated `MashovSession` if `response` rotated session cookies or CSRF token."""
  updated_cookies: dict[str, str] = {}
  for cookie in response.cookies.jar:
    cookie_name = cookie.name.strip()
    cookie_value = (cookie.value or "").strip()
    if cookie_name and cookie_value:
      updated_cookies[cookie_name] = cookie_value

  rotated_csrf = (response.headers.get("x-csrf-token") or "").strip()
  if not updated_cookies and not rotated_csrf:
    return None

  merged_cookies = _parse_cookie_header(session.cookie_header)
  changed = False
  for cookie_name, cookie_value in updated_cookies.items():
    if merged_cookies.get(cookie_name) != cookie_value:
      merged_cookies[cookie_name] = cookie_value
      changed = True

  next_csrf_header = session.csrf_header_token
  if rotated_csrf:
    if rotated_csrf != session.csrf_header_token:
      next_csrf_header = rotated_csrf
      changed = True
  elif (
    "Csrf-Token" in updated_cookies
    and session.csrf_cookie_token == session.csrf_header_token
    and updated_cookies["Csrf-Token"] != session.csrf_header_token
  ):
    next_csrf_header = updated_cookies["Csrf-Token"]
    changed = True

  if not changed:
    return None

  next_cookie_header = "; ".join(
    f"{cookie_name}={cookie_value}" for cookie_name, cookie_value in merged_cookies.items()
  )
  return MashovSession(
    csrf_header_token=next_csrf_header,
    cookie_header=next_cookie_header,
    base_url=session.base_url,
    year=session.year,
    mashov_auth_token=merged_cookies.get("MashovAuthToken", session.mashov_auth_token),
    csrf_cookie_token=merged_cookies.get("Csrf-Token", session.csrf_cookie_token),
  )


class PyMashovGateway:
  """Live Mashov gateway backed by `pymashov.MashovClient` with shared session reuse."""

  def __init__(
    self,
    credentials: ResolvedCredentials,
    *,
    client_factory: Callable[..., Any] = MashovClient,
    session_store: SessionStore | None = None,
  ) -> None:
    self._credentials = credentials
    self._cache_key = _SessionCacheKey(
      base_url=credentials.base_url.rstrip("/"),
      semel=credentials.semel,
      year=credentials.year,
      username=credentials.username,
    )
    self._storage_key = (
      f"{self._cache_key.semel}:{self._cache_key.year}:"
      f"{self._cache_key.username}@{self._cache_key.base_url}"
    )
    self._session_store: SessionStore = (
      session_store if session_store is not None else default_session_store()
    )
    self._client: Any = client_factory(
      username=credentials.username,
      password=credentials.password,
      semel=credentials.semel,
      year=credentials.year,
      base_url=credentials.base_url,
    )
    self._session_dirty = False
    self._attach_response_hook()

  def _attach_response_hook(self) -> None:
    """Register an `httpx` response hook to capture Mashov's sliding `Set-Cookie` rotations."""
    http_client = getattr(self._client, "_http", None)
    event_hooks = getattr(http_client, "event_hooks", None)
    if isinstance(event_hooks, dict):
      response_hooks = event_hooks.setdefault("response", [])
      if isinstance(response_hooks, list):
        response_hooks.append(self._handle_http_response)

  async def _handle_http_response(self, response: httpx.Response) -> None:
    """Update the shared session whenever Mashov rotates `MashovAuthToken` or CSRF headers."""
    if response.status_code >= 400:
      return
    try:
      request_path = response.request.url.path.rstrip("/")
    except RuntimeError:
      request_path = ""
    if request_path.endswith("/api/login"):
      return

    current_session: MashovSession | None = getattr(self._client, "_session", None)
    if current_session is None:
      return

    refreshed_session = _merge_session_from_response(current_session, response)
    if refreshed_session is None:
      return

    self._client._session = refreshed_session
    cached = _session_cache.get(self._cache_key)
    parent_user_id = (cached.parent_user_id if cached is not None else "") or _session_user_id(
      refreshed_session
    )
    _session_cache[self._cache_key] = _CachedSession(
      session=refreshed_session,
      parent_user_id=parent_user_id,
    )
    self._session_dirty = True

  async def _persist_dirty_session(self) -> None:
    """Flush rotated sliding-session tokens once when the gateway context closes."""
    if not self._session_dirty:
      return
    self._session_dirty = False
    async with _session_locks:
      cached = _session_cache.get(self._cache_key)
      if cached is None or _persisted_sessions.get(self._cache_key) == cached:
        return
      self._session_store.save(
        self._storage_key,
        PersistedSession.from_mashov_session(
          cached.session,
          parent_user_id=cached.parent_user_id,
        ),
      )
      _persisted_sessions[self._cache_key] = cached

  async def __aenter__(self) -> Self:
    await self._client.__aenter__()
    return self

  async def __aexit__(
    self,
    exception_type: type[BaseException] | None,
    exception_value: BaseException | None,
    traceback: TracebackType | None,
  ) -> None:
    try:
      await self._persist_dirty_session()
    finally:
      await self._client.__aexit__(exception_type, exception_value, traceback)

  async def _ensure_session(self, *, force_refresh: bool = False) -> MashovSession:
    """Reuse a cached or persisted `MashovSession`, logging in only when missing or expired."""
    stale_session = self._client._session
    if not force_refresh:
      cached = _session_cache.get(self._cache_key)
      if cached is not None:
        self._client._session = cached.session
        return cached.session

    async with _session_locks:
      cached = _session_cache.get(self._cache_key)
      if cached is not None and (not force_refresh or cached.session is not stale_session):
        self._client._session = cached.session
        return cached.session

      if not force_refresh:
        persisted = self._session_store.load(self._storage_key)
        if persisted is not None:
          restored_session = persisted.to_mashov_session()
          parent_user_id = persisted.parent_user_id or _session_user_id(restored_session)
          restored = _CachedSession(
            session=restored_session,
            parent_user_id=parent_user_id,
          )
          _session_cache[self._cache_key] = restored
          _persisted_sessions[self._cache_key] = restored
          self._client._session = restored.session
          return restored.session

      http_client = getattr(self._client, "_http", None)
      http_cookies = getattr(http_client, "cookies", None)
      if http_cookies is not None and hasattr(http_cookies, "clear"):
        http_cookies.clear()
      self._client._session = None
      fresh_session = await self._client.login()
      existing_parent_id = (
        cached.parent_user_id if cached is not None else ""
      ) or _session_user_id(fresh_session)
      updated = _CachedSession(session=fresh_session, parent_user_id=existing_parent_id)
      _session_cache[self._cache_key] = updated
      self._session_store.save(
        self._storage_key,
        PersistedSession.from_mashov_session(fresh_session, parent_user_id=existing_parent_id),
      )
      _persisted_sessions[self._cache_key] = updated
      self._session_dirty = False
      return fresh_session

  async def _call_authenticated(self, operation: Callable[[], Awaitable[_T]]) -> _T:
    """Run an authenticated Mashov call, transparently re-logging in once on 401/403."""
    await self._ensure_session()
    try:
      return await operation()
    except MashovRequestError as error:
      if not _is_auth_expired_error(error):
        raise
      log.info("Mashov session expired; refreshing login and retrying request.")
      await self._ensure_session(force_refresh=True)
      return await operation()

  async def get_homework(self, student_id: str) -> list[HomeworkItem]:
    raw_items = await self._call_authenticated(lambda: self._client.get_homework(student_id))
    return parse_homework_items(raw_items)

  async def get_lesson_summaries(
    self, student_id: str, *, history_endpoint: str
  ) -> list[LessonSummaryItem]:
    if history_endpoint.strip():
      path = history_endpoint.format(student_id=student_id)
      try:
        response = await self._call_authenticated(lambda: self._client.request("GET", path))
        summaries = parse_lesson_summaries(response.json())
        if summaries:
          return summaries
      except MashovRequestError as error:
        log.debug(
          "Lesson history endpoint %s unavailable (%s); falling back to homework",
          path,
          error,
        )

    raw_homework = await self._call_authenticated(lambda: self._client.get_homework(student_id))
    return parse_lesson_summaries(raw_homework)

  async def get_grades(self, student_id: str) -> list[GradeItem]:
    raw_items = await self._call_authenticated(lambda: self._client.get_grades(student_id))
    return parse_grades(raw_items)

  async def get_behavior(self, student_id: str) -> list[BehaviorItem]:
    raw_items = await self._call_authenticated(lambda: self._client.get_behavior(student_id))
    return parse_behavior_items(raw_items)

  async def get_messages(self, *, take: int = 20) -> list[MailMessageItem]:
    raw_items = await self._call_authenticated(
      lambda: self._client.get_conversations(skip=0, take=take)
    )
    return parse_mail_messages(raw_items)

  async def get_permission_forms(
    self,
    student_id: str,
    *,
    forms_endpoint: str,
    deep_link_base_url: str,
  ) -> list[IshurItem]:
    path = forms_endpoint.format(student_id=student_id)
    try:
      response = await self._call_authenticated(lambda: self._client.request("GET", path))
    except MashovRequestError as error:
      log.warning("Permission forms endpoint %s failed: %s", path, error)
      return []
    return parse_permission_forms(response.json(), deep_link_base_url=deep_link_base_url)

  async def get_timetable(self, student_id: str) -> list[TimetableLesson]:
    raw_timetable = await self._call_authenticated(lambda: self._client.get_timetable(student_id))
    raw_bells: Any = None
    try:
      bells_response = await self._call_authenticated(
        lambda: self._client.request("GET", "/api/bells")
      )
      raw_bells = bells_response.json()
    except MashovError:
      raw_bells = None
    return parse_timetable(raw_timetable, raw_bells)

  async def _resolve_parent_user_id(self) -> str:
    session = await self._ensure_session()
    cached = _session_cache.get(self._cache_key)
    if cached is not None and cached.parent_user_id:
      return cached.parent_user_id
    jwt_user_id = _session_user_id(session)
    if jwt_user_id:
      if cached is not None:
        _session_cache[self._cache_key] = _CachedSession(
          session=cached.session,
          parent_user_id=jwt_user_id,
        )
        self._session_dirty = True
      return jwt_user_id
    response = await self._client.public_request(
      "POST",
      "/api/login",
      json={
        "username": self._credentials.username,
        "password": self._credentials.password,
        "semel": self._credentials.semel,
        "year": self._credentials.year,
      },
    )
    payload = response.json()
    if isinstance(payload, Mapping):
      credential = payload.get("credential")
      if isinstance(credential, Mapping):
        user_id = _string_field(credential, "userId", "id")
        if user_id:
          current_cached = _session_cache.get(self._cache_key)
          if current_cached is not None:
            updated = _CachedSession(
              session=current_cached.session,
              parent_user_id=user_id,
            )
            _session_cache[self._cache_key] = updated
            self._session_store.save(
              self._storage_key,
              PersistedSession.from_mashov_session(current_cached.session, parent_user_id=user_id),
            )
            _persisted_sessions[self._cache_key] = updated
          return user_id
    return ""

  async def approve_ishur(
    self,
    *,
    student_id: str,
    kind: IshurKind,
    payload: Mapping[str, Any],
    form_approve_endpoint: str,
    justification_approve_endpoint: str,
  ) -> None:
    item_id = str(payload.get("item_id", "")).strip()
    if kind == IshurKind.PERMISSION_FORM:
      if payload.get("has_questions"):
        raise MashovRequestError(
          "This activity includes questionnaire questions and must be answered in the Mashov portal"
        )
      path = form_approve_endpoint.format(student_id=student_id, item_id=item_id)
      parent_user_id = await self._resolve_parent_user_id()
      activity_id: int | str = int(item_id) if item_id.isdigit() else item_id
      body = {
        "activityId": activity_id,
        "studentGuid": student_id,
        "userId": parent_user_id,
        "answer": 1,
        "remark": "",
      }
      await self._call_authenticated(lambda: self._client.request("PUT", path, json=body))
      return
    path = justification_approve_endpoint.format(student_id=student_id, item_id=item_id)
    body = {
      "groupId": payload.get("groupId"),
      "lesson": payload.get("lesson"),
      "lessonDate": payload.get("lessonDate"),
      "justificationId": payload.get("justificationId", 1),
    }
    await self._call_authenticated(lambda: self._client.request("POST", path, json=body))

  async def discover_students(self) -> list[DiscoveredStudent]:
    response = await self._client.public_request(
      "POST",
      "/api/login",
      json={
        "username": self._credentials.username,
        "password": self._credentials.password,
        "semel": self._credentials.semel,
        "year": self._credentials.year,
      },
    )
    payload = response.json()
    if not isinstance(payload, Mapping):
      return []
    access_token = payload.get("accessToken")
    children: list[Any] = []
    if isinstance(access_token, Mapping):
      raw_children = access_token.get("children")
      if isinstance(raw_children, list):
        children = raw_children
    discovered: list[DiscoveredStudent] = []
    for child in children:
      if not isinstance(child, Mapping):
        continue
      student_id = _string_field(child, "childGuid", "studentGuid", "userId", "id")
      if not student_id:
        continue
      first_name = _string_field(child, "privateName", "firstName")
      last_name = _string_field(child, "familyName", "lastName")
      full_name = f"{first_name} {last_name}".strip() or _string_field(child, "name") or student_id
      class_code = _string_field(child, "classCode")
      class_num = _string_field(child, "classNum")
      class_name = f"{class_code}{class_num}".strip()
      discovered.append(
        DiscoveredStudent(student_id=student_id, name=full_name, class_name=class_name)
      )
    return discovered

  async def raw_get(self, path: str) -> Any:
    response = await self._call_authenticated(lambda: self._client.request("GET", path))
    return response.json()
