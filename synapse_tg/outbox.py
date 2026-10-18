"""Outbound send outbox: the single path every reply bubble goes through.

A reply is enqueued in full — durably, one persist — before any send is
attempted. Draining then resends each item through the normal text/voice/
media paths. This makes the outbox a crash boundary: once a batch is on
disk, `_deliver_reply`'s `on_durable` callback (clears the inflight marker)
can fire safely, because a crash after that point loses nothing — the next
boot's Outbox just loads the same file and keeps draining.

Items are plain dicts shaped like the typed bubbles split_for_tg_typed
produces, plus routing/numbering metadata:
    {"chat_id": int, "bubble": <typed bubble dict>, "reply_to": int | None,
     "effect_id": str | None, "seq": int | None, "queued_at": float}

Stored at <data_dir>/outbox.json, next to bridge_state.json. Persisted after
every mutation (enqueue / pop) so a crash mid-backlog loses nothing already
queued.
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


def _validate_item(raw: Any) -> dict | None:
    """Minimal shape check for one persisted item: int chat_id, dict bubble
    with a str kind, numeric queued_at. reply_to/effect_id/seq are optional
    and normalized to None when absent or the wrong type. None = reject —
    a malformed item must never crash the drain job."""
    if not isinstance(raw, dict):
        return None
    chat_id = raw.get("chat_id")
    bubble = raw.get("bubble")
    queued_at = raw.get("queued_at")
    if not isinstance(chat_id, int) or isinstance(chat_id, bool):
        return None
    if not isinstance(bubble, dict) or not isinstance(bubble.get("kind"), str):
        return None
    if not isinstance(queued_at, (int, float)) or isinstance(queued_at, bool):
        return None
    reply_to = raw.get("reply_to")
    if not isinstance(reply_to, int) or isinstance(reply_to, bool):
        reply_to = None
    effect_id = raw.get("effect_id")
    if not isinstance(effect_id, str):
        effect_id = None
    seq = raw.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool):
        seq = None
    return {
        "chat_id": chat_id, "bubble": bubble, "reply_to": reply_to,
        "effect_id": effect_id, "seq": seq, "queued_at": float(queued_at),
    }


class Outbox:
    """Persistent FIFO of queued bubbles, one entry per outbound Telegram
    send."""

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

    def chat_ids(self) -> set[int]:
        """Unique chat_id of every item still queued."""
        return {item["chat_id"] for item in self._items}

    def enqueue_batch(self, items: list[dict]) -> bool:
        """Append multiple items at the tail in one go: one shared
        queued_at, one cap sweep, one persist. Each item needs chat_id,
        bubble, reply_to; effect_id/seq default to None when absent.

        Returns whether the persist succeeded. The caller (_deliver_reply)
        must not treat a batch as durable — i.e. must not clear the inflight
        marker — when this is False; the items stay in memory either way."""
        if not items:
            return True
        now = self._clock()
        for item in items:
            entry = dict(item)
            entry.setdefault("reply_to", None)
            entry.setdefault("effect_id", None)
            entry.setdefault("seq", None)
            entry["queued_at"] = now
            self._items.append(entry)
        self.enforce_caps(now)
        return self._save()

    def enqueue(
        self, chat_id: int, bubble: dict, reply_to: int | None,
        *, effect_id: str | None = None, seq: int | None = None,
    ) -> bool:
        """Convenience single-item wrapper around enqueue_batch."""
        return self.enqueue_batch([
            {"chat_id": chat_id, "bubble": bubble, "reply_to": reply_to,
             "effect_id": effect_id, "seq": seq}
        ])

    def pop_sent(self) -> dict | None:
        """Remove the head item — delivered, or permanently failed and
        already handled (logged/alerted) by the caller; persist. None if
        empty."""
        if not self._items:
            return None
        item = self._items.pop(0)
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
        self._alert_dropped(f"dropped queued {kind} bubble: {reason}")

    def _alert_dropped(self, message: str) -> None:
        if self._alerts is None:
            return
        try:
            self._alerts.write(
                "warn", "tg_outbox_dropped", message,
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
        items: list[dict] = []
        for raw_item in data:
            item = _validate_item(raw_item)
            if item is None:
                logger.warning("outbox: skipped malformed item on load: %r", raw_item)
                self._alert_dropped("skipped malformed outbox item on load")
                continue
            items.append(item)
        return items

    def _save(self) -> bool:
        """Persist self._items atomically. Returns whether it succeeded."""
        try:
            _atomic_write(self._path, json.dumps(self._items, ensure_ascii=False))
            return True
        except OSError as e:
            logger.warning("outbox save failed (%s); on-disk outbox is now stale", e)
            if self._alerts is not None:
                try:
                    self._alerts.write(
                        "warn", "tg_outbox_save_failed", f"outbox save failed: {e}",
                        source="outbox", fingerprint="tg.outbox_save_failed",
                    )
                except Exception as e2:
                    logger.warning("alerts.write failed: %s", e2)
            return False
