"""Stop hook: keep a bridge turn from losing its reply.

Bridge channels (tg, wx) deliver only text that survives HTML-comment
stripping. The lost-reply shape: an API message with two or more thinking
blocks, no text, and a tool call. A turn with that shape and no visible text
is blocked once (DEFAULT_REPLY_GUARD_NUDGE) so the model writes its reply.
A turn with visible text but a lost-reply message whose thinking is mostly
non-ASCII (a draft, usually in the user's language) is blocked once
(PARTIAL_REPLY_GUARD_NUDGE) so the final message covers what the draft held.

stop_hook_active then lets the turn end. Deliberate silence and ordinary
English reasoning have no such shape and are left alone.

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
    "[bridge] Checked against this turn's transcript: the user has received nothing "
    "from you this turn. It holds no visible text, whatever you meant to send before "
    "a tool call included, and HTML comments are stripped before delivery. Nothing "
    "from this turn has been sent, so writing your reply now cannot reach them twice. "
    "Write it now as plain text. Only if you chose to say nothing this turn, end with "
    "just an HTML comment."
)

PARTIAL_REPLY_GUARD_NUDGE = (
    "[bridge] Your visible text this turn reached the user. Something you meant "
    "for them before a tool call never became visible text, so it did not reach "
    "them, and HTML comments are stripped before delivery. If that part held "
    "something your visible text does not cover, write only the missing part now "
    "as plain text. If your visible text already covers it, end with just an HTML "
    "comment."
)

_NUDGE_ENV = "SYNAPSE_REPLY_GUARD_NUDGE"
_SKIP_ENV = "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES"


class _Turn(NamedTuple):
    prompt: str  # text of the user prompt that opened the turn
    texts: list[str]  # main-thread assistant text blocks after it, in order
    stranded: bool  # an API message in the turn has the lost-reply shape
    stranded_draft: bool  # a lost-reply API message also has a draft-like thinking block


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


def _is_draft_like(block: dict[str, Any]) -> bool:
    """A thinking block mostly in non-ASCII letters: a reply drafted in another
    script (usually the user's language), not English reasoning."""
    text = block.get("thinking") if block.get("type") == "thinking" else None
    if not isinstance(text, str):
        return False
    wide = narrow = 0
    for ch in text:
        if ch.isalpha():
            if ch.isascii():
                narrow += 1
            else:
                wide += 1
    return wide >= 20 and wide / (wide + narrow) >= 0.8


def _scan_turn(path: Path) -> _Turn | None:
    """The current turn is every entry after the last real user prompt.
    None when no prompt is found or the transcript cannot be read."""
    chunks: list[list[str]] = []  # newest first
    shapes: dict[Any, Counter] = {}
    drafts: set[Any] = set()  # API message keys holding a draft-like thinking block
    try:
        for entry in _entries_reverse(path):
            if entry.get("isMeta") or entry.get("isSidechain"):
                continue
            if _is_user_prompt(entry):
                texts = [t for chunk in reversed(chunks) for t in chunk]
                stranded = any(_is_stranded(s) for s in shapes.values())
                stranded_draft = any(_is_stranded(shapes[k]) for k in drafts)
                return _Turn(_prompt_text(entry), texts, stranded, stranded_draft)
            if entry.get("type") == "assistant":
                content = _content(entry)
                chunks.append(_text_blocks(content))
                key = _api_message_key(entry)
                shape = shapes.setdefault(key, Counter())
                for block in content if isinstance(content, list) else []:
                    if isinstance(block, dict):
                        shape[block.get("type")] += 1
                        if _is_draft_like(block):
                            drafts.add(key)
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
    if not _has_visible_text([*turn.texts, last]):
        return {"decision": "block", "reason": nudge}
    if turn.stranded_draft:
        return {"decision": "block", "reason": PARTIAL_REPLY_GUARD_NUDGE}
    return None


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
