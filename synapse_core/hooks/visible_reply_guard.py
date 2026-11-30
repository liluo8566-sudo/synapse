"""Stop hook: keep a bridge turn from ending with nothing visible.

Bridge channels (tg, wx) deliver only text that survives HTML-comment
stripping. When a turn ends with a comment-only reply, the bridge sends
nothing, and Claude Code's empty-turn nudge does not fire because the comment
counts as text. This hook blocks such a Stop once, so the model either writes
its reply or ends the turn silently again (stop_hook_active then lets it end).

Active only when the bridge sets SYNAPSE_REPLY_GUARD_NUDGE (empty = off).
Never blocks on error. Register as a Stop hook command:

    ~/synapse/.venv/bin/python -m synapse_core.hooks.visible_reply_guard
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from synapse_core.text_filters import strip_html_comments

DEFAULT_REPLY_GUARD_NUDGE = (
    "[bridge] Nothing visible reached the user this turn - HTML comments are "
    "stripped before delivery. If you meant to say something to the user, write "
    "it now as plain text. If staying silent was intended, just end the turn again."
)

_NUDGE_ENV = "SYNAPSE_REPLY_GUARD_NUDGE"
_SKIP_ENV = "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES"
# Only used when the payload lacks last_assistant_message (older cc): the final
# message reaches the transcript a moment after Stop fires. ~1s total at most.
_FLUSH_TRIES = 4
_FLUSH_GAP_S = 0.25


class _Turn(NamedTuple):
    prompt: str  # text of the user prompt that opened the turn
    texts: list[str]  # main-thread assistant text blocks after it, in order
    newest: str  # type of the newest main-thread message entry in the file


def _lines_reverse(path: Path, chunk: int = 1 << 20) -> Iterator[bytes]:
    """Yield the file's lines newest first, reading backwards in chunks."""
    with path.open("rb") as fh:
        pos = fh.seek(0, os.SEEK_END)
        rest = b""
        while pos > 0:
            step = min(chunk, pos)
            pos -= step
            fh.seek(pos)
            parts = (fh.read(step) + rest).split(b"\n")
            rest = parts[0]
            yield from reversed(parts[1:])
        yield rest


def _entries_reverse(path: Path) -> Iterator[dict[str, Any]]:
    for raw in _lines_reverse(path):
        try:
            entry = json.loads(raw)
        except ValueError:  # bad JSON, or a partly written last line
            continue
        if isinstance(entry, dict):
            yield entry


def _content(entry: dict[str, Any]) -> Any:
    msg = entry.get("message")
    return msg.get("content") if isinstance(msg, dict) else None


def _text_blocks(content: Any) -> list[str]:
    if not isinstance(content, list):
        return []
    return [
        b["text"]
        for b in content
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    ]


def _is_user_prompt(entry: dict[str, Any]) -> bool:
    if entry.get("type") != "user" or entry.get("isSidechain") or entry.get("isMeta"):
        return False
    content = _content(entry)
    if isinstance(content, str):
        return True
    return isinstance(content, list) and not any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    )


def _prompt_text(entry: dict[str, Any]) -> str:
    content = _content(entry)
    return content if isinstance(content, str) else "".join(_text_blocks(content))


def _scan_turn(path: Path) -> _Turn | None:
    """The current turn is every entry after the last real user prompt.
    None when no prompt is found or the transcript cannot be read."""
    chunks: list[list[str]] = []  # newest first
    newest: str | None = None
    try:
        for entry in _entries_reverse(path):
            etype = entry.get("type")
            if etype not in ("user", "assistant"):
                continue
            if entry.get("isMeta") or entry.get("isSidechain"):
                continue
            newest = newest or etype
            if etype == "user" and _is_user_prompt(entry):
                texts = [t for chunk in reversed(chunks) for t in chunk]
                return _Turn(_prompt_text(entry), texts, newest)
            if etype == "assistant":
                chunks.append(_text_blocks(_content(entry)))
    except OSError:
        return None
    return None


def _skip_prefixes(raw: str) -> list[str] | None:
    """Parse the JSON list from env. None when malformed (the guard stays off)."""
    if not raw.strip():
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, list) or not all(isinstance(p, str) for p in value):
        return None
    return [p for p in value if p]


def _has_visible_text(texts: list[str]) -> bool:
    return bool(strip_html_comments("\n".join(texts)))


def decide(
    payload: Mapping[str, Any],
    env: Mapping[str, str],
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, str] | None:
    """Block decision for this Stop, or None to let the turn end."""
    nudge = env.get(_NUDGE_ENV, "")
    if not nudge.strip() or payload.get("stop_hook_active"):
        return None
    skip = _skip_prefixes(env.get(_SKIP_ENV, ""))
    path = payload.get("transcript_path")
    if skip is None or not isinstance(path, str) or not path:
        return None
    transcript = Path(path).expanduser()
    turn = _scan_turn(transcript)
    if turn is None or any(turn.prompt.startswith(p) for p in skip):
        return None
    texts = turn.texts
    if "last_assistant_message" in payload:
        # Final message comes straight from cc, so it is never stuck in a flush.
        last = payload["last_assistant_message"]
        if isinstance(last, str):
            texts = [*texts, last]
    else:
        for _ in range(_FLUSH_TRIES):
            if turn.newest == "assistant" or _has_visible_text(texts):
                break
            sleep(_FLUSH_GAP_S)
            turn = _scan_turn(transcript)
            if turn is None:
                return None
            texts = turn.texts
    if _has_visible_text(texts):
        return None
    return {"decision": "block", "reason": nudge}


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        decision = decide(payload, os.environ) if isinstance(payload, dict) else None
    except Exception as exc:  # noqa: BLE001 - a guard must never block on its own failure
        print(f"visible_reply_guard: {exc!r}", file=sys.stderr)
        return 0
    if decision is not None:
        json.dump(decision, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
