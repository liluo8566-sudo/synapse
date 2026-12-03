from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from synapse_core.hooks import visible_reply_guard as guard
from synapse_core.hooks.visible_reply_guard import (
    DEFAULT_REPLY_GUARD_NUDGE,
    PARTIAL_REPLY_GUARD_NUDGE,
    decide,
)

NUDGE = "TEST NUDGE"
ENV = {"SYNAPSE_REPLY_GUARD_NUDGE": NUDGE}
BLOCK = {"decision": "block", "reason": NUDGE}
PARTIAL_BLOCK = {"decision": "block", "reason": PARTIAL_REPLY_GUARD_NUDGE}
DRAFT_ZH = "晚饭我已经安排好了，等你回来一起吃，路上慢慢走，别着急赶路。"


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


def _tool_use() -> dict:
    return {"type": "tool_use", "id": "t1", "name": "Read", "input": {}}


def _stranded(msg_id: str = "s1", **extra) -> list[dict]:
    """The lost-reply shape: one API message with two thinking blocks and a
    tool call, one JSONL line per block."""
    return [
        _asst(_think("reply drafted here"), msg_id=msg_id, **extra),
        _asst(_think("more"), msg_id=msg_id, **extra),
        _asst(_tool_use(), msg_id=msg_id, **extra),
    ]


def _stranded_draft(msg_id: str = "s1") -> list[dict]:
    """The lost-reply shape with the reply drafted in the user's language."""
    return [
        _asst(_think("planning in English"), msg_id=msg_id),
        _asst(_think(DRAFT_ZH), msg_id=msg_id),
        _asst(_tool_use(), msg_id=msg_id),
    ]


def _lost_reply_turn(prompt: str = "hi", final: str = "<!-- x -->") -> list[dict]:
    return [_user(prompt), *_stranded(), _tool_result_user(), _asst(_text(final), msg_id="m2")]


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


def test_lost_reply_shape_with_nothing_visible_blocks(tmp_path):
    path = _transcript(tmp_path, _lost_reply_turn(final="<!-- 22:25 -->"))
    assert decide(_payload(path, last_assistant_message="<!-- 22:25 -->"), ENV) == BLOCK


@pytest.mark.parametrize("last", ["", "<!-- x -->"])
def test_lost_reply_shape_with_thinking_only_final_blocks(tmp_path, last):
    entries = [_user("hi"), *_stranded(), _tool_result_user(), _asst(_think(), msg_id="m2")]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message=last), ENV) == BLOCK


def test_real_text_in_transcript_is_no_op(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), _asst(_text("hello there"))])
    assert decide(_payload(path, last_assistant_message="hello there"), ENV) is None


def test_visible_text_only_in_last_message_is_no_op(tmp_path):
    path = _transcript(tmp_path, [_user("hi"), *_stranded(), _tool_result_user()])
    assert decide(_payload(path, last_assistant_message="real reply"), ENV) is None


def test_single_thinking_with_tool_is_no_op(tmp_path):
    entries = [
        _user("hi"),
        _asst(_think("a"), msg_id="m1"),
        _asst(_tool_use(), msg_id="m1"),
        _tool_result_user(),
        _asst(_text("<!-- x -->"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_text_block_in_same_message_is_no_op(tmp_path):
    entries = [
        _user("hi"),
        _asst(_think("a"), msg_id="m1"),
        _asst(_think("b"), msg_id="m1"),
        _asst(_text("<!-- y -->"), msg_id="m1"),
        _asst(_tool_use(), msg_id="m1"),
        _tool_result_user(),
        _asst(_text("<!-- x -->"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_double_thinking_without_tool_is_no_op(tmp_path):
    entries = [
        _user("hi"),
        _asst(_think("a"), msg_id="m1"),
        _asst(_think("b"), msg_id="m1"),
        _asst(_text("<!-- x -->"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_thinking_and_tool_split_across_messages_is_no_op(tmp_path):
    # Grouping is by message.id: thinking in m1 and the tool call in m2 are not one message.
    entries = [
        _user("hi"),
        _asst(_think("a"), msg_id="m1"),
        _asst(_think("b"), msg_id="m2"),
        _asst(_tool_use(), msg_id="m2"),
        _tool_result_user(),
        _asst(_text("<!-- x -->"), msg_id="m3"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_lines_of_one_message_group_by_id_across_gaps(tmp_path):
    entries = [
        _user("hi"),
        _asst(_think("a"), msg_id="m1"),
        _asst(_tool_use(), msg_id="m1"),
        _asst(_think("b"), msg_id="m1"),
        _tool_result_user(),
        _asst(_text("<!-- x -->"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


@pytest.mark.parametrize("visible_first", [True, False])
def test_visible_text_elsewhere_in_turn_is_no_op(tmp_path, visible_first):
    if visible_first:
        entries = [_user("hi"), _asst(_text("visible reply"), msg_id="m0"), *_stranded()]
        entries += [_tool_result_user(), _asst(_text("<!-- x -->"), msg_id="m2")]
    else:
        entries = [_user("hi"), *_stranded(), _tool_result_user()]
        entries.append(_asst(_text("visible reply"), msg_id="m2"))
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_lost_shape_in_earlier_turn_does_not_count(tmp_path):
    entries = [
        _user("old"),
        *_stranded(),
        _tool_result_user(),
        _asst(_text("old reply"), msg_id="m3"),
        _user("new"),
        _asst(_text("<!-- x -->"), msg_id="m4"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_earlier_visible_text_does_not_count_for_current_turn(tmp_path):
    entries = [
        _user("old"),
        _asst(_text("old reply"), msg_id="m0"),
        _user("new"),
        *_stranded(msg_id="s2"),
        _tool_result_user(),
        _asst(_text("<!-- x -->"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_sidechain_lost_shape_does_not_count(tmp_path):
    entries = [_user("hi"), *_stranded(isSidechain=True), _asst(_text("<!-- x -->"), msg_id="m2")]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) is None


def test_sidechain_text_is_ignored(tmp_path):
    entries = [
        _user("hi"),
        *_stranded(),
        _tool_result_user(),
        _asst(_text("subagent says something"), isSidechain=True, msg_id="s9"),
        _asst(_text("<!-- x -->"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_meta_and_sidechain_user_entries_are_not_turn_boundary(tmp_path):
    entries = [
        _user("hi"),
        *_stranded(),
        {
            "type": "user",
            "isMeta": True,
            "message": {"role": "user", "content": "[Image: original 10x10]"},
        },
        _user("subagent prompt", isSidechain=True),
        _asst(_text("<!-- x -->"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_tool_result_is_not_turn_boundary(tmp_path):
    path = _transcript(tmp_path, _lost_reply_turn())
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_list_content_prompt_counts_as_boundary(tmp_path):
    entries = [
        _user("old visible"),
        _asst(_text("old visible reply"), msg_id="m0"),
        {
            "type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": "new prompt"}]},
        },
        *_stranded(),
        _tool_result_user(),
        _asst(_text("<!-- x -->"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_stop_hook_active_is_no_op(tmp_path):
    path = _transcript(tmp_path, _lost_reply_turn())
    payload = _payload(path, stop_hook_active=True, last_assistant_message="<!-- x -->")
    assert decide(payload, ENV) is None


@pytest.mark.parametrize(
    "env",
    [{}, {"SYNAPSE_REPLY_GUARD_NUDGE": ""}, {"SYNAPSE_REPLY_GUARD_NUDGE": "   "}],
)
def test_nudge_env_unset_or_blank_is_no_op(tmp_path, env):
    path = _transcript(tmp_path, _lost_reply_turn())
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), env) is None


def test_group_prefix_prompt_is_skipped(tmp_path):
    path = _transcript(tmp_path, _lost_reply_turn(prompt="[群:Room from:A(1)] hi"))
    env = {**ENV, "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES": json.dumps(["[群:"])}
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), env) is None


def test_non_matching_prefix_still_blocks(tmp_path):
    path = _transcript(tmp_path, _lost_reply_turn(prompt="[私聊:A] hi"))
    env = {**ENV, "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES": json.dumps(["[群:"])}
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), env) == BLOCK


def test_empty_prefix_entries_do_not_exempt_everything(tmp_path):
    path = _transcript(tmp_path, _lost_reply_turn())
    env = {**ENV, "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES": json.dumps(["", "[群:"])}
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), env) == BLOCK


def test_malformed_skip_env_is_no_op(tmp_path):
    path = _transcript(tmp_path, _lost_reply_turn())
    env = {**ENV, "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES": "[not json"}
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), env) is None


@pytest.mark.parametrize(
    "extra",
    [{}, {"last_assistant_message": None}, {"last_assistant_message": 7}],
)
def test_missing_or_non_str_last_message_is_no_op(tmp_path, extra):
    path = _transcript(tmp_path, _lost_reply_turn())
    assert decide(_payload(path, **extra), ENV) is None


def test_no_prompt_in_transcript_is_no_op(tmp_path):
    path = _transcript(tmp_path, [*_stranded(), _asst(_text("orphan reply"))])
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
    path = _transcript(tmp_path, _lost_reply_turn(), tail='{"type": "assi')
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


@pytest.mark.parametrize("chunk", range(1, 40))
def test_reverse_reader_matches_forward_order(tmp_path, chunk):
    content = '{"a": "x"}\n{"b": "多字节✓"}\n\n{"c": 3}\n{"d": "tail"}\n'
    path = tmp_path / "rev.jsonl"
    path.write_bytes(content.encode("utf-8"))
    got = [raw.decode("utf-8") for raw in guard._lines_reverse(path, chunk=chunk)]
    assert got == list(reversed(content.split("\n")))


def test_default_nudge_avoids_reasoning_terms():
    text = DEFAULT_REPLY_GUARD_NUDGE.lower()
    for term in ("think", "reason", "repeat", "copy", "thinking", "resend"):
        assert term not in text


def test_default_nudge_says_pre_tool_text_was_not_delivered():
    text = DEFAULT_REPLY_GUARD_NUDGE.lower()
    assert "meant to send before a tool call" in text
    assert "cannot reach them twice" in text


def test_default_nudge_has_no_hedge():
    assert "normally" not in DEFAULT_REPLY_GUARD_NUDGE.lower()


def test_no_nudge_states_the_unscoped_pre_tool_claim():
    for nudge in (DEFAULT_REPLY_GUARD_NUDGE, PARTIAL_REPLY_GUARD_NUDGE):
        assert "before a tool call did not reach them" not in nudge.lower()


def test_partial_nudge_says_visible_text_reached_user():
    assert "your visible text this turn reached the user" in PARTIAL_REPLY_GUARD_NUDGE.lower()


def test_partial_nudge_avoids_reasoning_terms():
    text = PARTIAL_REPLY_GUARD_NUDGE.lower()
    for term in ("think", "reason", "repeat", "copy", "thinking", "resend"):
        assert term not in text


def test_draft_thinking_with_visible_text_blocks_with_partial_nudge(tmp_path):
    entries = [
        _user("hi"),
        *_stranded_draft(),
        _tool_result_user(),
        _asst(_text("好的，我这就去。"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="好的，我这就去。"), ENV) == PARTIAL_BLOCK


def test_english_thinking_with_visible_text_is_no_op(tmp_path):
    entries = [_user("hi"), *_stranded(), _tool_result_user(), _asst(_text("好的"), msg_id="m2")]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="好的"), ENV) is None


def test_few_cjk_words_quoted_in_english_thinking_is_no_op(tmp_path):
    quoted = _think("The user wrote 晚饭 and 一起吃, so I keep it short and warm in English.")
    entries = [
        _user("hi"),
        _asst(quoted, msg_id="s1"),
        _asst(_think("more"), msg_id="s1"),
        _asst(_tool_use(), msg_id="s1"),
        _tool_result_user(),
        _asst(_text("好的"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="好的"), ENV) is None


def test_draft_thinking_outside_lost_shape_is_no_op(tmp_path):
    entries = [
        _user("hi"),
        _asst(_think(DRAFT_ZH), msg_id="m1"),
        _asst(_tool_use(), msg_id="m1"),
        _tool_result_user(),
        _asst(_text("好的"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="好的"), ENV) is None


def test_draft_in_one_message_and_english_stranded_in_another_is_no_op(tmp_path):
    entries = [
        _user("hi"),
        _asst(_think(DRAFT_ZH), msg_id="m1"),
        _asst(_tool_use(), msg_id="m1"),
        *_stranded(msg_id="s1"),
        _tool_result_user(),
        _asst(_text("好的"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="好的"), ENV) is None


def test_draft_stranded_without_visible_text_uses_env_nudge(tmp_path):
    entries = [
        _user("hi"),
        *_stranded_draft(),
        _tool_result_user(),
        _asst(_text("<!-- x -->"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    assert decide(_payload(path, last_assistant_message="<!-- x -->"), ENV) == BLOCK


def test_partial_path_respects_stop_hook_active(tmp_path):
    entries = [
        _user("hi"),
        *_stranded_draft(),
        _tool_result_user(),
        _asst(_text("好的"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    payload = _payload(path, stop_hook_active=True, last_assistant_message="好的")
    assert decide(payload, ENV) is None


def test_partial_path_respects_skip_prefix(tmp_path):
    entries = [
        _user("[群:Room from:A(1)] hi"),
        *_stranded_draft(),
        _tool_result_user(),
        _asst(_text("好的"), msg_id="m2"),
    ]
    path = _transcript(tmp_path, entries)
    env = {**ENV, "SYNAPSE_REPLY_GUARD_SKIP_PREFIXES": json.dumps(["[群:"])}
    assert decide(_payload(path, last_assistant_message="好的"), env) is None


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (_think(DRAFT_ZH), True),
        (_think("中" * 19), False),  # below the 20-letter floor
        (_think("中" * 20), True),
        (_think("中" * 30 + "abcdefghij"), False),  # ratio 0.75
        (_think("中" * 32 + "abcdefgh"), True),  # ratio 0.8
        (_think("English reasoning only"), False),
        (_text(DRAFT_ZH), False),  # only thinking blocks count
    ],
)
def test_draft_like_thresholds(block, expected):
    assert guard._is_draft_like(block) is expected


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


def test_entrypoint_blocks_lost_reply_turn(tmp_path):
    path = _transcript(tmp_path, _lost_reply_turn())
    stdin = json.dumps(_payload(path, last_assistant_message="<!-- x -->"))
    proc = _run_hook(stdin, ENV)
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == BLOCK


def test_entrypoint_never_blocks_on_garbage_stdin():
    proc = _run_hook("this is not json", ENV)
    assert proc.returncode == 0
    assert proc.stdout == ""
