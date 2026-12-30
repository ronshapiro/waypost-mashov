"""SQLite state store for Mashov deduplication and pending ishur approval prompts."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from waypost.api import (
  PluginStorage,
  SqlValue,
  decode_timestamp,
  encode_timestamp,
  prune_table_before,
)

from waypost_mashov.models import IshurKind

_CREATE_SEEN_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS mashov_seen_items (
  rule_key TEXT NOT NULL,
  feed TEXT NOT NULL,
  student_id TEXT NOT NULL,
  item_key TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  seen_at TEXT NOT NULL,
  PRIMARY KEY (rule_key, feed, student_id, item_key)
)
"""

_CREATE_FEED_STATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS mashov_feed_state (
  rule_key TEXT NOT NULL,
  feed TEXT NOT NULL,
  student_id TEXT NOT NULL,
  seeded_at TEXT NOT NULL,
  PRIMARY KEY (rule_key, feed, student_id)
)
"""

_CREATE_ISHUR_PROMPTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS mashov_ishur_prompts (
  prompt_id TEXT PRIMARY KEY,
  chat_jid TEXT NOT NULL,
  student_id TEXT NOT NULL,
  student_name TEXT NOT NULL,
  ishur_kind TEXT NOT NULL,
  item_key TEXT NOT NULL,
  title TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  resolved_at TEXT
)
"""


@dataclass(frozen=True)
class PendingIshurPrompt:
  """One ishur approval prompt waiting for a thumbs-up reaction."""

  prompt_id: str
  chat_jid: str
  student_id: str
  student_name: str
  kind: IshurKind
  item_key: str
  title: str
  payload: dict[str, Any]
  status: str
  created_at: datetime


class MashovStore:
  """Persists seen Mashov items, initial seed markers, and pending ishur prompts."""

  def __init__(self, storage: PluginStorage) -> None:
    self._storage = storage

  async def ensure_schema(self) -> None:
    await self._storage.execute(_CREATE_SEEN_TABLE_SQL)
    await self._storage.execute(_CREATE_FEED_STATE_TABLE_SQL)
    await self._storage.execute(_CREATE_ISHUR_PROMPTS_TABLE_SQL)

  async def is_feed_seeded(self, rule_key: str, feed: str, student_id: str) -> bool:
    await self.ensure_schema()
    rows = await self._storage.fetch_all(
      "SELECT 1 FROM mashov_feed_state WHERE rule_key = ? AND feed = ? AND student_id = ?",
      (rule_key, feed, student_id),
    )
    return len(rows) > 0

  async def mark_feed_seeded(
    self, rule_key: str, feed: str, student_id: str, now: datetime
  ) -> None:
    await self.ensure_schema()
    await self._storage.execute(
      """
      INSERT INTO mashov_feed_state (rule_key, feed, student_id, seeded_at)
      VALUES (?, ?, ?, ?)
      ON CONFLICT(rule_key, feed, student_id) DO UPDATE SET seeded_at = excluded.seeded_at
      """,
      (rule_key, feed, student_id, encode_timestamp(now)),
    )

  async def load_seen_hashes(self, rule_key: str, feed: str, student_id: str) -> dict[str, str]:
    await self.ensure_schema()
    rows = await self._storage.fetch_all(
      """
      SELECT item_key, content_hash
      FROM mashov_seen_items
      WHERE rule_key = ? AND feed = ? AND student_id = ?
      """,
      (rule_key, feed, student_id),
    )
    result: dict[str, str] = {}
    for row in rows:
      if isinstance(row[0], str) and isinstance(row[1], str):
        result[row[0]] = row[1]
    return result

  async def mark_items_seen(
    self,
    *,
    rule_key: str,
    feed: str,
    student_id: str,
    items: list[tuple[str, str]],
    now: datetime,
  ) -> None:
    if not items:
      return
    await self.ensure_schema()
    timestamp = encode_timestamp(now)
    parameter_rows: list[tuple[SqlValue, ...]] = [
      (rule_key, feed, student_id, item_key, content_hash, timestamp)
      for item_key, content_hash in items
    ]
    await self._storage.execute_many(
      """
      INSERT INTO mashov_seen_items
        (rule_key, feed, student_id, item_key, content_hash, seen_at)
      VALUES (?, ?, ?, ?, ?, ?)
      ON CONFLICT(rule_key, feed, student_id, item_key) DO UPDATE SET
        content_hash = excluded.content_hash,
        seen_at = excluded.seen_at
      """,
      parameter_rows,
    )

  async def create_ishur_prompt(
    self,
    *,
    chat_jid: str,
    student_id: str,
    student_name: str,
    kind: IshurKind,
    item_key: str,
    title: str,
    payload_json: str,
    now: datetime,
  ) -> str:
    """Create and persist a pending ishur approval prompt, returning its short prompt ID."""
    await self.ensure_schema()
    prompt_id = secrets.token_hex(3)
    await self._storage.execute(
      """
      INSERT INTO mashov_ishur_prompts (
        prompt_id, chat_jid, student_id, student_name, ishur_kind,
        item_key, title, payload_json, status, created_at
      )
      VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
      """,
      (
        prompt_id,
        chat_jid,
        student_id,
        student_name,
        kind.value,
        item_key,
        title,
        payload_json,
        encode_timestamp(now),
      ),
    )
    return prompt_id

  async def load_ishur_prompt(self, prompt_id: str) -> PendingIshurPrompt | None:
    await self.ensure_schema()
    rows = await self._storage.fetch_all(
      """
      SELECT prompt_id, chat_jid, student_id, student_name, ishur_kind,
             item_key, title, payload_json, status, created_at
      FROM mashov_ishur_prompts
      WHERE prompt_id = ?
      """,
      (prompt_id,),
    )
    if not rows:
      return None
    row = rows[0]
    if not all(isinstance(value, str) for value in row):
      return None
    payload = json.loads(str(row[7]))
    return PendingIshurPrompt(
      prompt_id=str(row[0]),
      chat_jid=str(row[1]),
      student_id=str(row[2]),
      student_name=str(row[3]),
      kind=IshurKind(str(row[4])),
      item_key=str(row[5]),
      title=str(row[6]),
      payload=payload if isinstance(payload, dict) else {},
      status=str(row[8]),
      created_at=decode_timestamp(str(row[9])),
    )

  async def mark_ishur_approved(self, prompt_id: str, now: datetime) -> None:
    await self.ensure_schema()
    await self._storage.execute(
      """
      UPDATE mashov_ishur_prompts
      SET status = 'approved', resolved_at = ?
      WHERE prompt_id = ?
      """,
      (encode_timestamp(now), prompt_id),
    )

  async def prune(self, retention: timedelta, now: datetime) -> int:
    await self.ensure_schema()
    cutoff = now - retention
    pruned_seen = await prune_table_before(self._storage, "mashov_seen_items", "seen_at", cutoff)
    pruned_prompts = await prune_table_before(
      self._storage, "mashov_ishur_prompts", "created_at", cutoff
    )
    return pruned_seen + pruned_prompts
