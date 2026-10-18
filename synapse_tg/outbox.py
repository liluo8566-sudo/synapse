"""Outbound send outbox: a persistent FIFO so a transient Telegram send
failure (network blip, exhausted RetryAfter) delays a reply instead of
losing it.

Items are plain dicts shaped exactly like the typed bubbles split_for_tg_typed
produces, plus routing metadata, so draining resends them through the normal
text/voice/media paths unchanged:
    {"chat_id": int, "bubble": <typed bubble dict>,
     "reply_to": int | None, "queued_at": float}

Stored at <data_dir>/outbox.json, next to bridge_state.json. Persisted after
every mutation (enqueue / pop / drop) so a crash mid-backlog loses nothing
already queued.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _atomic_write(path: Path, data: str) -> None:
    """tmp file + os.replace — the write is atomic even if the process dies
    mid-write; a reader never sees a half-written file."""
    path = Path(path)
    d = path.parent
    d.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(d), prefix=".outbox.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
        os.replace(tmp, str(path))
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


class Outbox:
    """Persistent FIFO of queued bubbles, one entry per outbound Telegram
    send that could not go out live."""

    def __init__(
        self,
        path: Path,
        *,
        max_age_sec: float,
        max_items: int,
        alerts: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(path)
        self._max_age_sec = max_age_sec
        self._max_items = max_items
        self._alerts = alerts
        self._clock = clock
        self._items: list[dict] = self._load()

    def __len__(self) -> int:
        return len(self._items)

    def peek(self) -> dict | None:
        """The head item without removing it, or None if empty."""
        return self._items[0] if self._items else None

    def enqueue(self, chat_id: int, bubble: dict, reply_to: int | None) -> None:
        """Append one item at the tail, enforce caps, persist."""
        now = self._clock()
        self._items.append(
            {"chat_id": chat_id, "bubble": bubble, "reply_to": reply_to, "queued_at": now}
        )
        self.enforce_caps(now)
        self._save()

    def pop_sent(self) -> dict | None:
        """Remove the head item after a successful send; persist. None if empty."""
        if not self._items:
            return None
        item = self._items.pop(0)
        self._save()
        return item

    def drop_head(self, reason: str) -> dict | None:
        """Remove the head item after a permanent send failure: warn, write a
        tg_outbox_dropped alert, persist. None if empty."""
        if not self._items:
            return None
        item = self._items.pop(0)
        self._drop(item, reason)
        self._save()
        return item

    def enforce_caps(self, now: float) -> int:
        """Drop items older than max_age_sec (from the head — queued_at is
        monotonically increasing, so expired items are always leading), then
        trim down to max_items, oldest first. Returns the count dropped;
        persists iff something was dropped."""
        n = 0
        while self._items and (now - self._items[0]["queued_at"]) > self._max_age_sec:
            self._drop(self._items.pop(0), "outbox_max_age_sec exceeded")
            n += 1
        while len(self._items) > self._max_items:
            self._drop(self._items.pop(0), "outbox_max_items exceeded")
            n += 1
        if n:
            self._save()
        return n

    def _drop(self, item: dict, reason: str) -> None:
        kind = (item.get("bubble") or {}).get("kind", "?")
        logger.warning(
            "outbox: dropped queued %s bubble (chat_id=%s): %s",
            kind, item.get("chat_id"), reason,
        )
        if self._alerts is not None:
            try:
                self._alerts.write(
                    "warn", "tg_outbox_dropped",
                    f"dropped queued {kind} bubble: {reason}",
                    source="outbox", fingerprint="tg.outbox_dropped",
                )
            except Exception as e:
                logger.warning("alerts.write failed: %s", e)

    def _load(self) -> list[dict]:
        if not self._path.is_file():
            return []
        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw) if raw.strip() else []
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
            logger.warning("outbox load failed (%s); starting empty", e)
            return []
        if not isinstance(data, list):
            logger.warning("outbox file is not a list; starting empty")
            return []
        return [item for item in data if isinstance(item, dict)]

    def _save(self) -> None:
        try:
            _atomic_write(self._path, json.dumps(self._items, ensure_ascii=False))
        except OSError as e:
            logger.warning("outbox save failed (%s); in-memory state unchanged", e)
