"""Cross-platform Mashov credential resolution (environment variables and macOS Keychain)."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass

from waypost_mashov.config import MashovCredentialsConfig


class MashovCredentialsError(RuntimeError):
  """Raised when Mashov username or password cannot be resolved."""


@dataclass(frozen=True)
class ResolvedCredentials:
  """Resolved Mashov login credentials (never log or serialize)."""

  username: str
  password: str
  semel: str
  year: str
  base_url: str


def _read_macos_keychain_secret(service: str, account: str) -> str | None:
  """Read a generic password from macOS Keychain, or return None if unavailable/missing."""
  if sys.platform != "darwin":
    return None
  command = ["security", "find-generic-password", "-s", service, "-w"]
  if account:
    command.extend(["-a", account])
  try:
    completed = subprocess.run(
      command,
      capture_output=True,
      text=True,
      check=False,
      timeout=10,
    )
  except OSError:
    return None
  if completed.returncode != 0:
    return None
  secret = completed.stdout.strip()
  return secret or None


def resolve_credentials(
  config: MashovCredentialsConfig,
  *,
  default_year: str,
) -> ResolvedCredentials:
  """Resolve username and password from environment variables or macOS Keychain."""
  semel = config.semel.strip()
  if not semel:
    raise MashovCredentialsError("credentials.semel must not be empty")

  username = config.username.strip()
  if not username and config.username_env.strip():
    username = os.environ.get(config.username_env.strip(), "").strip()
  if not username:
    hint = (
      f"Set credentials.username or export {config.username_env.strip()}"
      if config.username_env.strip()
      else "Set credentials.username in config"
    )
    raise MashovCredentialsError(f"Mashov username not configured. {hint}.")

  password = ""
  password_env = config.password_env.strip()
  if password_env:
    password = os.environ.get(password_env, "").strip()

  if not password and config.keychain_service.strip():
    account = config.keychain_account.strip() or username
    keychain_secret = _read_macos_keychain_secret(config.keychain_service.strip(), account)
    if keychain_secret:
      password = keychain_secret

  if not password:
    hints: list[str] = []
    if password_env:
      hints.append(f"export {password_env}=<password>")
    if config.keychain_service.strip():
      account = config.keychain_account.strip() or username
      hints.append(
        f'security add-generic-password -a "{account}" '
        f'-s "{config.keychain_service.strip()}" -w "<password>" (macOS)'
      )
    joined_hints = " or ".join(hints) if hints else "configure password_env or keychain_service"
    raise MashovCredentialsError(f"Mashov password not found. Provide it via {joined_hints}.")

  year = config.year.strip() or default_year
  base_url = config.base_url.strip() or "https://web.mashov.info"
  return ResolvedCredentials(
    username=username,
    password=password,
    semel=semel,
    year=year,
    base_url=base_url,
  )
