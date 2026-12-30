"""Cross-platform persistent storage for Mashov sessions (macOS Keychain or 0600 cache file)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from mashov.models import MashovSession

log = logging.getLogger(__name__)

DEFAULT_KEYCHAIN_SESSION_SERVICE = "mashov-session"


@dataclass(frozen=True)
class PersistedSession:
  """Serializable Mashov session state cached across restarts."""

  csrf_header_token: str
  cookie_header: str
  base_url: str
  year: str
  mashov_auth_token: str | None = None
  csrf_cookie_token: str | None = None
  parent_user_id: str = ""

  @classmethod
  def from_mashov_session(
    cls, session: MashovSession, *, parent_user_id: str = ""
  ) -> PersistedSession:
    return cls(
      csrf_header_token=session.csrf_header_token,
      cookie_header=session.cookie_header,
      base_url=session.base_url,
      year=session.year,
      mashov_auth_token=session.mashov_auth_token,
      csrf_cookie_token=session.csrf_cookie_token,
      parent_user_id=parent_user_id,
    )

  def to_mashov_session(self) -> MashovSession:
    return MashovSession(
      csrf_header_token=self.csrf_header_token,
      cookie_header=self.cookie_header,
      base_url=self.base_url,
      year=self.year,
      mashov_auth_token=self.mashov_auth_token,
      csrf_cookie_token=self.csrf_cookie_token,
    )

  def to_json(self) -> str:
    return json.dumps(
      {
        "csrf_header_token": self.csrf_header_token,
        "cookie_header": self.cookie_header,
        "base_url": self.base_url,
        "year": self.year,
        "mashov_auth_token": self.mashov_auth_token,
        "csrf_cookie_token": self.csrf_cookie_token,
        "parent_user_id": self.parent_user_id,
      },
      ensure_ascii=False,
    )

  @classmethod
  def from_json(cls, raw_text: str) -> PersistedSession | None:
    try:
      data = json.loads(raw_text)
    except ValueError:
      return None
    if not isinstance(data, dict):
      return None
    csrf_header_token = data.get("csrf_header_token")
    cookie_header = data.get("cookie_header")
    base_url = data.get("base_url")
    year = data.get("year")
    if not all(
      isinstance(value, str) and value.strip()
      for value in (csrf_header_token, cookie_header, base_url, year)
    ):
      return None
    auth_token = data.get("mashov_auth_token")
    csrf_cookie = data.get("csrf_cookie_token")
    parent_user_id = data.get("parent_user_id")
    return cls(
      csrf_header_token=str(csrf_header_token),
      cookie_header=str(cookie_header),
      base_url=str(base_url),
      year=str(year),
      mashov_auth_token=str(auth_token) if isinstance(auth_token, str) else None,
      csrf_cookie_token=str(csrf_cookie) if isinstance(csrf_cookie, str) else None,
      parent_user_id=str(parent_user_id) if isinstance(parent_user_id, str) else "",
    )


class SessionStore(Protocol):
  """Persistent store for serialized Mashov sessions."""

  def load(self, key: str) -> PersistedSession | None: ...

  def save(self, key: str, session: PersistedSession) -> None: ...

  def delete(self, key: str) -> None: ...


class MacOSKeychainSessionStore:
  """Stores Mashov sessions encrypted in macOS Keychain via the `security` CLI."""

  def __init__(self, service: str = DEFAULT_KEYCHAIN_SESSION_SERVICE) -> None:
    self._service = service

  def load(self, key: str) -> PersistedSession | None:
    try:
      completed = subprocess.run(
        ["security", "find-generic-password", "-s", self._service, "-a", key, "-w"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
      )
    except OSError as error:
      log.debug("Keychain session read failed: %s", error)
      return None
    if completed.returncode != 0:
      return None
    return PersistedSession.from_json(completed.stdout.strip())

  def save(self, key: str, session: PersistedSession) -> None:
    # Pass payload via stdin (`security -i`) so session tokens never appear in process argv.
    encoded_json = session.to_json().replace("\\", "\\\\").replace('"', '\\"')
    encoded_service = self._service.replace("\\", "\\\\").replace('"', '\\"')
    encoded_account = key.replace("\\", "\\\\").replace('"', '\\"')
    command_line = (
      f'add-generic-password -U -s "{encoded_service}" -a "{encoded_account}" -w "{encoded_json}"\n'
    )
    try:
      completed = subprocess.run(
        ["security", "-i"],
        input=command_line,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
      )
      if completed.returncode != 0:
        log.debug("Keychain session save returned %d", completed.returncode)
    except OSError as error:
      log.debug("Keychain session save failed: %s", error)

  def delete(self, key: str) -> None:
    try:
      subprocess.run(
        ["security", "delete-generic-password", "-s", self._service, "-a", key],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
      )
    except OSError as error:
      log.debug("Keychain session delete failed: %s", error)


class FileSessionStore:
  """Stores Mashov sessions in user-only (0600) JSON files under the XDG cache directory."""

  def __init__(self, directory: Path | None = None) -> None:
    if directory is not None:
      self._directory = directory
    else:
      xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
      base_cache = Path(xdg_cache) if xdg_cache else Path.home() / ".cache"
      self._directory = base_cache / "waypost-mashov" / "sessions"

  def _file_path(self, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return self._directory / f"{digest}.json"

  def load(self, key: str) -> PersistedSession | None:
    file_path = self._file_path(key)
    try:
      raw_text = file_path.read_text(encoding="utf-8")
    except OSError:
      return None
    return PersistedSession.from_json(raw_text)

  def save(self, key: str, session: PersistedSession) -> None:
    file_path = self._file_path(key)
    temp_path = file_path.with_suffix(".json.tmp")
    try:
      self._directory.mkdir(parents=True, exist_ok=True)
      os.chmod(self._directory, 0o700)
      descriptor = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
      try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
          handle.write(session.to_json())
      except Exception:
        temp_path.unlink(missing_ok=True)
        raise
      os.replace(temp_path, file_path)
    except OSError as error:
      log.debug("File session save failed: %s", error)

  def delete(self, key: str) -> None:
    try:
      self._file_path(key).unlink(missing_ok=True)
    except OSError as error:
      log.debug("File session delete failed: %s", error)


def default_session_store(service: str = DEFAULT_KEYCHAIN_SESSION_SERVICE) -> SessionStore:
  """Return macOS Keychain storage on macOS and a 0600 cache file store on other platforms."""
  if sys.platform == "darwin":
    return MacOSKeychainSessionStore(service=service)
  return FileSessionStore()
