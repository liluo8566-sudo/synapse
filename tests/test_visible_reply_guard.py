from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from synapse_core.hooks import visible_reply_guard as guard
from synapse_core.hooks.visible_reply_guard import DEFAULT_REPLY_GUARD_NUDGE, decide

NUDGE = "TEST NUDGE"
ENV = {"SYNAPSE_REPLY_GUARD_NUDGE": NUDGE}
BLOCK = {"decision": "block", "reason": NUDGE}


class _Sleeps:
    """Records sleep calls; optional side effect runs on each call."""

    def __init__(self, on_sleep=None):
        self.calls: list[float] = []
        self._on_sleep = on_sleep

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        if self._on_sleep is not None:
            self._on_sleep()


def _user(text: str, **extra) -> dict:
    return {"type": "user", "message": {"role": "user", "content": text}, **extra}


def _tool_result_user() -> dict:
    return {
        "type": "user",
        "message": {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}],
        },
    }


def _asst(*blocks: dict, msg_id: str = "m1", **extra) -> dict:
    return {
        "type": "assistant",
        "message": {"id": msg_id, "role": "assistant", "content": list(blocks)},
        **extra,
    }


def _text(t: str) -> dict:
    return {"type": "text", "text": t}


def _think(t: str = "hidden") -> dict:
    return {"type": "thinking", "thinking": t}


def _transcript(tmp_path: Path, entries: list[dict], tail: str = "") -> str:
    path = tmp_path / "session.jsonl"
    body = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries)
    path.write_text(body + tail, encoding="utf-8")
    return str(path)


def _payload(path: str, **extra) -> dict:
    base = {
        "session_id": "s1",
        "transcript_path": path,
        "stop_hook_active": False,
        "hook_event_name": "Stop",
    }
    base.update(extra)
    return base


def test_comment_only_turn_blocks(tmp_path):
    path = _transcript(
        tmp_path,
        [_user("hi"), _asst(_think(), msg_id="m1"), _asst(_text("<!-- 22:25 -->"), msg_id="m1")],
    )
    sleeps = _Sleeps()
    out = decide(_payload(path, last_assistant_message="<!-- 22:25 -->"), ENV, sleep=sleeps)
    assert out == BLOCK
    assert sleeps.calls == []


def test_real_text_in_transcript_is_no_op(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), _asst(_text("hello there"))])
    assert decide(_payload(path, last_assistant_message="hello there"), ENV) is None


def test_final_text_only_in_payload_is_seen(tmp_path):
    # Flush race: the final message is not on disk yet; the payload carries it.
    path = _transcript(tmp_path, [_user("hi"), _asst(_think()), _tool_result_user()])
    assert decide(_payload(path, last_assistant_message="real reply"), ENV) is None


def test_thinking_only_turn_blocks_without_waiting(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), _asst(_think())])
    sleeps = _Sleeps()
    out = decide(_payload(path, last_assistant_message=""), ENV, sleep=sleeps)
    assert out == BLOCK
    assert sleeps.calls == []


def test_stop_hook_active_is_no_op(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), _asst(_text("<!-- x -->"))])
    payload = _payload(path, stop_hook_active=True, last_assistant_message="<!-- x -->")
    assert decide(payload, ENV) is None


@pytest.mark.parametrize(
    "env",
    [{}, {"SYNAPSE_REPLY_GUARD_NUDGE": ""}, {"SYNAPSE_REPLY_GUARD_NUDGE": "   "}],
)
def test_nudge_env_unset_or_blank_is_no_op(tmp_path, env):
    path = _transcript(tmp_path, [_user("hi"), _asst(_text("<!-- x -->"))])
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), env) is None


def test_group_prefix_prompt_is_skipped(tmp_path):
    path = _transcript(tmp_path, [_user("[群:Room from:A(1)] hi"), _asst(_text("<!-- x -->"))])
    env = {**ENV, "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES": json.dumps(["[群:"])}
    payload = _payload(path, last_assistant_message="<!-- x -->")
    assert decide(payload, env) is None


def test_non_matching_prefix_still_blocks(tmp_path):
    path = _transcript(tmp_path, [_user("[私聊:A] hi"), _asst(_text("<!-- x -->"))])
    env = {**ENV, "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES": json.dumps(["[群:"])}
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), env) == BLOCK


def test_empty_prefix_entries_do_not_exempt_everything(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), _asst(_text("<!-- x -->"))])
    env = {**ENV, "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES": json.dumps(["", "[群:"])}
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), env) == BLOCK


def test_malformed_skip_env_is_no_op(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), _asst(_text("<!-- x -->"))])
    env = {**ENV, "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES": "[not json"}
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), env) is None


def test_tool_result_is_not_turn_boundary(tmp_path):
    path = _transcript(
        tmp_path,
        [
            _user("hi"),
            _asst(_text("visible reply"), msg_id="m1"),
            _tool_result_user(),
            _asst(_text("<!-- x -->"), msg_id="m2"),
        ],
    )
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_meta_and_sidechain_user_entries_are_not_turn_boundary(tmp_path):
    path = _transcript(
        tmp_path,
        [
            _user("hi"),
            _asst(_text("visible reply"), msg_id="m1"),
            {
                "type": "user",
                "isMeta": True,
                "message": {"role": "user", "content": "[Image: original 10x10]"},
            },
            _user("subagent prompt", isSidechain=True),
            _asst(_text("<!-- x -->"), msg_id="m2"),
        ],
    )
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_sidechain_text_is_ignored(tmp_path):
    path = _transcript(
        tmp_path,
        [
            _user("hi"),
            _asst(_text("subagent says something"), isSidechain=True, msg_id="s1"),
            _asst(_text("<!-- x -->"), msg_id="m1"),
        ],
    )
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_text_from_earlier_turn_does_not_count(tmp_path):
    path = _transcript(
        tmp_path,
        [
            _user("old prompt"),
            _asst(_text("old visible reply"), msg_id="m0"),
            _user("new prompt"),
            _asst(_text("<!-- x -->"), msg_id="m1"),
        ],
    )
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_list_content_prompt_counts_as_boundary(tmp_path):
    path = _transcript(
        tmp_path,
        [
            _user("old visible"),
            _asst(_text("old visible reply"), msg_id="m0"),
            {
                "type": "user",
                "message": {"role": "user", "content": [{"type": "text", "text": "new prompt"}]},
            },
            _asst(_text("<!-- x -->"), msg_id="m1"),
        ],
    )
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_no_prompt_in_transcript_is_no_op(tmp_path):
    path = _transcript(tmp_path, [_asst(_text("orphan reply"))])
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_malformed_transcript_is_no_op(tmp_path):
    path = tmp_path / "bad.jsonl"
    path.write_text("not json at all\n{broken\n", encoding="utf-8")
    assert decide(_payload(str(path), last_assistant_message="<!-- x -->"), ENV) is None


def test_missing_transcript_is_no_op(tmp_path):
    payload = _payload(str(tmp_path / "missing.jsonl"), last_assistant_message="<!-- x -->")
    assert decide(payload, ENV) is None


@pytest.mark.parametrize("bad_path", [None, "", 42])
def test_bad_transcript_path_is_no_op(bad_path):
    payload = _payload("", last_assistant_message="<!-- x -->")
    payload["transcript_path"] = bad_path
    assert decide(payload, ENV) is None


def test_partial_trailing_line_is_tolerated(tmp_path):
    path = _transcript(
        tmp_path,
        [_user("hi"), _asst(_text("<!-- x -->"))],
        tail='{"type": "assi',
    )
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_flush_fallback_sees_late_final_message(tmp_path):
    # Older cc without last_assistant_message: the final text lands after Stop.
    path = _transcript(tmp_path, [_user("hi"), _asst(_think()), _tool_result_user()])

    def land_final_message() -> None:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(_asst(_text("late visible reply"))) + "\n")

    sleeps = _Sleeps(on_sleep=land_final_message)
    assert decide(_payload(path), ENV, sleep=sleeps) is None
    assert len(sleeps.calls) == 1


def test_flush_fallback_gives_up_within_cap(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), _tool_result_user()])
    sleeps = _Sleeps()
    assert decide(_payload(path), ENV, sleep=sleeps) == BLOCK
    assert len(sleeps.calls) == guard._FLUSH_TRIES
    assert sum(sleeps.calls) <= 1.0


def test_null_last_message_does_not_wait(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), _tool_result_user()])
    sleeps = _Sleeps()
    assert decide(_payload(path, last_assistant_message=None), ENV, sleep=sleeps) == BLOCK
    assert sleeps.calls == []


@pytest.mark.parametrize("chunk", range(1, 40))
def test_reverse_reader_matches_forward_order(tmp_path, chunk):
    content = '{"a": "x"}\n{"b": "多字节✓"}\n\n{"c": 3}\n{"d": "tail"}\n'
    path = tmp_path / "rev.jsonl"
    path.write_bytes(content.encode("utf-8"))
    got = [raw.decode("utf-8") for raw in guard._lines_reverse(path, chunk=chunk)]
    assert got == list(reversed(content.split("\n")))


def test_default_nudge_avoids_reasoning_terms():
    text = DEFAULT_REPLY_GUARD_NUDGE.lower()
    for term in ("think", "reason", "repeat", "copy", "thinking"):
        assert term not in text


def _run_hook(stdin: str, env: dict[str, str]) -> subprocess.CompletedProcess:
    repo_root = Path(guard.__file__).resolve().parents[2]
    return subprocess.run(
        [sys.executable, "-m", "synapse_core.hooks.visible_reply_guard"],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=repo_root,
        env={"PATH": "/usr/bin:/bin", **env},
        timeout=60,
    )


def test_entrypoint_blocks_comment_only_turn(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), _asst(_text("<!-- x -->"))])
    stdin = json.dumps(_payload(path, last_assistant_message="<!-- x -->"))
    proc = _run_hook(stdin, ENV)
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == BLOCK


def test_entrypoint_never_blocks_on_garbage_stdin():
    proc = _run_hook("this is not json", ENV)
    assert proc.returncode == 0
    assert proc.stdout == ""
