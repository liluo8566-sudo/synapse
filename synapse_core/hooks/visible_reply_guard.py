"""Stop hook: keep a bridge turn from ending with nothing visible.

Bridge channels (tg, wx) deliver only text that survives HTML-comment
stripping. The lost-reply shape: the model writes its reply into thinking
blocks of an API message that also calls a tool, then the turn ends with a
comment-only reply. The bridge sends nothing, and Claude Code's empty-turn
nudge does not fire because the comment counts as text.

This hook blocks such a Stop once, only when the turn shows that shape (an API
message with two or more thinking blocks, no text, and a tool call) and no
visible text. The model then writes its reply or ends the turn silently again
(stop_hook_active then lets it end). Deliberate silence has no such shape and
is left alone.

Active only when the bridge sets SYNAPSE_REPLY_GUARD_NUDGE (empty = off).
Never blocks on error. Register as a Stop hook command:

    ~/synapse/.venv/bin/python -m synapse_core.hooks.visible_reply_guard
"""

from __future__ import annotations

import json
import os
import sys
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from synapse_core.text_filters import strip_html_comments

DEFAULT_REPLY_GUARD_NUDGE = (
    "[bridge] The user has received nothing from you this turn. Text written "
    "before a tool call did not reach them either, and HTML comments are stripped "
    "before delivery. Write your reply to the user now as plain text. Only if you "
    "chose to say nothing this turn, end with just an HTML comment."
)

_NUDGE_ENV = "SYNAPSE_REPLY_GUARD_NUDGE"
_SKIP_ENV = "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES"


class _Turn(NamedTuple):
    prompt: str  # text of the user prompt that opened the turn
    texts: list[str]  # main-thread assistant text blocks after it, in order
    stranded: bool  # an API message in the turn has the lost-reply shape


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
    if entry.get("type") != "user":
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


def _api_message_key(entry: dict[str, Any]) -> Any:
    """One API message is written as several JSONL lines sharing message.id.
    Lines without an id never group, so they can never form the shape."""
    msg = entry.get("message")
    mid = msg.get("id") if isinstance(msg, dict) else None
    return mid if isinstance(mid, str) and mid else object()


def _is_stranded(shape: Counter) -> bool:
    return shape["thinking"] >= 2 and shape["text"] == 0 and shape["tool_use"] >= 1


def _scan_turn(path: Path) -> _Turn | None:
    """The current turn is every entry after the last real user prompt.
    None when no prompt is found or the transcript cannot be read."""
    chunks: list[list[str]] = []  # newest first
    shapes: dict[Any, Counter] = {}
    try:
        for entry in _entries_reverse(path):
            if entry.get("isMeta") or entry.get("isSidechain"):
                continue
            if _is_user_prompt(entry):
                texts = [t for chunk in reversed(chunks) for t in chunk]
                stranded = any(_is_stranded(s) for s in shapes.values())
                return _Turn(_prompt_text(entry), texts, stranded)
            if entry.get("type") == "assistant":
                content = _content(entry)
                chunks.append(_text_blocks(content))
                shape = shapes.setdefault(_api_message_key(entry), Counter())
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict):
                        shape[block.get("type")] += 1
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


def decide(payload: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, str] | None:
    """Block decision for this Stop, or None to let the turn end."""
    nudge = env.get(_NUDGE_ENV, "")
    if not nudge.strip() or payload.get("stop_hook_active"):
        return None
    # cc always sends the final message; without it the turn cannot be judged.
    last = payload.get("last_assistant_message")
    if not isinstance(last, str):
        return None
    skip = _skip_prefixes(env.get(_SKIP_ENV, ""))
    path = payload.get("transcript_path")
    if skip is None or not isinstance(path, str) or not path:
        return None
    turn = _scan_turn(Path(path).expanduser())
    if turn is None or not turn.stranded or any(turn.prompt.startswith(p) for p in skip):
        return None
    if _has_visible_text([*turn.texts, last]):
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
