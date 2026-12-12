"""Speech-to-text for inbound voice messages: stt.transcribe (real subprocesses),
[stt] config parsing, and TgLoop.on_voice's speech-to-text branch."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
import types
from datetime import datetime, timezone
from pathlib import Path

import pytest
from telegram import MessageOriginUser, User

from synapse_tg import stt, voice_ledger
from synapse_tg.config import TgConfig, load_config
from synapse_tg.loop import TgLoop
from synapse_tg.stt import transcribe

BOT_ID = 999
PY = sys.executable
STT_CMD = ["fake-stt", "{input}", "{output_dir}"]
EXAMPLE_CONFIG = Path(__file__).resolve().parent.parent / "config.toml.example"


def _py(code: str, *args: str) -> list[str]:
    return [PY, "-c", code, *args]


@pytest.fixture
def made_dirs(monkeypatch):
    """Record every temp dir transcribe() creates, so tests can check cleanup."""
    dirs: list[Path] = []
    real = tempfile.mkdtemp

    def spy(*args, **kwargs):
        d = real(*args, **kwargs)
        dirs.append(Path(d))
        return d

    monkeypatch.setattr(stt.tempfile, "mkdtemp", spy)
    return dirs


def _any_left(dirs: list[Path]) -> bool:
    return any(d.exists() for d in dirs)


def _gone(pid: int, budget: float = 5.0) -> bool:
    """True once pid no longer exists (a killed orphan is reaped by launchd)."""
    end = time.monotonic() + budget
    while time.monotonic() < end:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


# =============================================================================
# transcribe()
# =============================================================================


def test_txt_in_output_dir_wins_and_newlines_collapse(made_dirs, tmp_path):
    code = (
        "import pathlib,sys;"
        "pathlib.Path(sys.argv[1], 'a.txt').write_text('  hello there\\n\\nfriend  \\n');"
        "print('stdout is ignored')"
    )
    out = asyncio.run(transcribe(tmp_path / "x.ogg", _py(code, "{output_dir}"), 10))
    assert out == "hello there friend"
    assert len(made_dirs) == 1
    assert not _any_left(made_dirs)


def test_stdout_used_when_no_txt_written(made_dirs, tmp_path):
    out = asyncio.run(transcribe(tmp_path / "x.ogg", _py("print('  hi\\nthere  ')"), 10))
    assert out == "hi there"
    assert not _any_left(made_dirs)


def test_input_placeholder_substituted_inside_argument(made_dirs, tmp_path):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"ogg")
    out = asyncio.run(
        transcribe(audio, [PY, "-c", "import sys; print(sys.argv[1])", "--file={input}"], 10)
    )
    assert out == f"--file={audio}"
    assert not _any_left(made_dirs)


def test_nonzero_exit_returns_none_and_logs_stderr(made_dirs, tmp_path, caplog):
    code = (
        "import pathlib,sys;"
        "pathlib.Path(sys.argv[1], 'a.txt').write_text('ignored');"
        "sys.stderr.write('model not found'); sys.exit(3)"
    )
    with caplog.at_level("WARNING", logger="synapse_tg.stt"):
        out = asyncio.run(transcribe(tmp_path / "x.ogg", _py(code, "{output_dir}"), 10))
    assert out is None
    assert any("model not found" in r.message for r in caplog.records)
    assert not _any_left(made_dirs)


def test_timeout_returns_none_and_kills_process(made_dirs, tmp_path, caplog):
    pidfile = tmp_path / "pid"
    code = (
        "import os,pathlib,sys,time;"
        "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()));"
        "time.sleep(60)"
    )
    start = time.monotonic()
    with caplog.at_level("WARNING", logger="synapse_tg.stt"):
        out = asyncio.run(transcribe(tmp_path / "x.ogg", _py(code, str(pidfile)), 2.0))
    assert out is None
    assert time.monotonic() - start < 30
    assert any("timed out" in r.message for r in caplog.records)
    pid = int(pidfile.read_text())
    # Killed and reaped: signal 0 finds no such process.
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not _any_left(made_dirs)


def test_timeout_kills_grandchild_holding_pipes_without_hanging(made_dirs, tmp_path):
    """A grandchild that inherits stdout/stderr must not stall the timeout path
    (it would block the whole update loop, since on_voice awaits transcribe)."""
    gpidfile = tmp_path / "gpid"
    code = (
        "import pathlib,subprocess,sys,time;"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
        "pathlib.Path(sys.argv[1]).write_text(str(p.pid));"
        "time.sleep(60)"
    )

    async def run():
        return await asyncio.wait_for(
            transcribe(tmp_path / "x.ogg", _py(code, str(gpidfile)), 2.0), 20
        )

    assert asyncio.run(run()) is None
    assert _gone(int(gpidfile.read_text()))
    assert not _any_left(made_dirs)


def test_missing_executable_returns_none(made_dirs, tmp_path, caplog):
    cmd = [str(tmp_path / "no-such-stt-binary"), "{input}"]
    with caplog.at_level("WARNING", logger="synapse_tg.stt"):
        out = asyncio.run(transcribe(tmp_path / "x.ogg", cmd, 10))
    assert out is None
    assert any("stt: failed" in r.message for r in caplog.records)
    assert not _any_left(made_dirs)


def test_success_without_output_returns_empty_string(made_dirs, tmp_path):
    out = asyncio.run(transcribe(tmp_path / "x.ogg", _py("pass"), 10))
    assert out == ""
    assert not _any_left(made_dirs)


# =============================================================================
# [stt] config
# =============================================================================


def test_stt_config_defaults():
    cfg = TgConfig()
    assert cfg.stt_enabled is False
    assert cfg.stt_command == []
    assert cfg.stt_timeout == 30.0
    assert not cfg.stt_effective_enabled()


def test_stt_config_parsed(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        "[stt]\n"
        "enabled = true\n"
        'command = ["whisper", "{input}", "--output_dir", "{output_dir}"]\n'
        "timeout = 12\n"
    )
    cfg = load_config(p)
    assert cfg.stt_enabled is True
    assert cfg.stt_command == ["whisper", "{input}", "--output_dir", "{output_dir}"]
    assert cfg.stt_timeout == 12.0
    assert isinstance(cfg.stt_timeout, float)
    assert cfg.stt_effective_enabled()


@pytest.mark.parametrize(
    "line",
    [
        'enabled = "yes"',
        "enabled = 1",
        'command = "whisper {input}"',
        'command = ["whisper", 3]',
        "timeout = true",
        "timeout = 0",
        "timeout = -1",
        'timeout = "30"',
    ],
)
def test_stt_bad_types_ignored(tmp_path, line):
    p = tmp_path / "config.toml"
    p.write_text(f"[stt]\n{line}\n")
    cfg = load_config(p)
    assert cfg.stt_enabled is False
    assert cfg.stt_command == []
    assert cfg.stt_timeout == 30.0
    assert not cfg.stt_effective_enabled()


@pytest.mark.parametrize(
    "enabled, command, expected",
    [
        (True, ["x"], True),
        (True, [], False),
        (False, ["x"], False),
        (False, [], False),
    ],
)
def test_stt_effective_enabled(enabled, command, expected):
    cfg = TgConfig(stt_enabled=enabled, stt_command=command)
    assert cfg.stt_effective_enabled() is expected


def test_example_config_stt_block_stays_inert():
    cfg = load_config(EXAMPLE_CONFIG)
    assert not cfg.stt_effective_enabled()
    assert cfg.stt_timeout == 30.0


# =============================================================================
# TgLoop.on_voice: speech-to-text branch
# =============================================================================


def _bot():
    return types.SimpleNamespace(id=BOT_ID, username="mybot")


def _origin(uid, when):
    sender = User(id=uid, first_name="u", is_bot=(uid == BOT_ID))
    return MessageOriginUser(date=when, sender_user=sender)


def _sent(*, chat_id=1, message_id=5, file_unique_id="uid", date=None):
    date = date or datetime(2026, 10, 15, 1, 2, 3, tzinfo=timezone.utc)
    return types.SimpleNamespace(
        chat_id=chat_id,
        message_id=message_id,
        date=date,
        voice=types.SimpleNamespace(file_unique_id=file_unique_id),
    )


def _voice_msg(
    *,
    message_id=1,
    chat_id=777,
    chat_type="private",
    from_uid=1,
    caption=None,
    file_unique_id="fu-1",
    forward_origin=None,
    duration=5,
):
    return types.SimpleNamespace(
        message_id=message_id,
        chat_id=chat_id,
        chat=types.SimpleNamespace(type=chat_type, title="g", id=chat_id),
        from_user=types.SimpleNamespace(first_name="Her", id=from_uid),
        reply_to_message=None,
        text=None,
        caption=caption,
        photo=None,
        sticker=None,
        animation=None,
        video=None,
        document=None,
        voice=types.SimpleNamespace(
            file_unique_id=file_unique_id,
            file_id="fid-" + file_unique_id,
            duration=duration,
        ),
        forward_origin=forward_origin,
    )


class _FakeCtx:
    def __init__(self, bot):
        self.bot = bot


def _priv_loop(tmp_path, **cfg_kwargs) -> TgLoop:
    cfg = TgConfig(data_dir=tmp_path / "tg-data", allowed_user_ids=[1], **cfg_kwargs)
    return TgLoop(cfg)


def _group_loop(tmp_path, **cfg_kwargs) -> TgLoop:
    cfg = TgConfig(
        data_dir=tmp_path / "tg-data",
        group_ids=[-100123],
        group_forward_allow_ids=[111],
        group_mention_keywords=[],
        **cfg_kwargs,
    )
    return TgLoop(cfg)


def _voice_path(tmp_path, file_unique_id="fu-1") -> Path:
    return tmp_path / "tg-data" / "media" / "Voices" / f"fid-{file_unique_id}.ogg"


@pytest.fixture
def fake_stt(monkeypatch):
    """Stand-ins for download_tg_file and transcribe; records every call."""
    calls = {"download": [], "transcribe": []}
    state = {"text": "hello there", "download_error": None}

    async def fake_download(bot, file_id, dest_dir, suffix):
        calls["download"].append((file_id, dest_dir, suffix))
        if state["download_error"] is not None:
            raise state["download_error"]
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / f"{file_id}{suffix}"
        path.write_bytes(b"ogg")
        return path

    async def fake_transcribe(audio, command, timeout):
        calls["transcribe"].append((audio, command, timeout))
        return state["text"]

    monkeypatch.setattr("synapse_tg.loop.download_tg_file", fake_download)
    monkeypatch.setattr("synapse_tg.loop.transcribe", fake_transcribe)
    return types.SimpleNamespace(calls=calls, state=state)


def _run_voice(loop, msg):
    asyncio.run(loop.on_voice(types.SimpleNamespace(message=msg), _FakeCtx(_bot())))


def test_on_voice_owner_voice_transcribed_with_caption_and_duration(tmp_path, fake_stt, caplog):
    loop = _priv_loop(tmp_path, stt_enabled=True, stt_command=STT_CMD)
    msg = _voice_msg(caption="  listen  ", duration=7)
    with caplog.at_level("INFO", logger="synapse_tg.loop"):
        _run_voice(loop, msg)

    audio = _voice_path(tmp_path)
    assert loop._private_buffer.flush() == (
        f'listen\n[voice message, 7s, speech-to-text: "hello there"; audio: {audio}]'
    )
    assert fake_stt.calls["download"] == [
        ("fid-fu-1", tmp_path / "tg-data" / "media" / "Voices", ".ogg")
    ]
    assert fake_stt.calls["transcribe"] == [(audio, STT_CMD, 30.0)]
    stt_logs = [r.message for r in caplog.records if "on_voice: stt" in r.message]
    assert len(stt_logs) == 1
    assert "chat=777" in stt_logs[0] and "dur=7" in stt_logs[0] and "success" in stt_logs[0]
    assert "latency=" in stt_logs[0]
    assert "hello there" not in stt_logs[0]


def test_on_voice_stt_disabled_buffers_nothing(tmp_path, fake_stt):
    loop = _priv_loop(tmp_path)
    _run_voice(loop, _voice_msg(duration=3))
    assert loop._private_buffer.flush() == ""
    assert 1 not in loop._private_msgs
    assert fake_stt.calls == {"download": [], "transcribe": []}


def test_on_voice_stt_enabled_without_command_buffers_nothing(tmp_path, fake_stt):
    loop = _priv_loop(tmp_path, stt_enabled=True)
    _run_voice(loop, _voice_msg(duration=3))
    assert loop._private_buffer.flush() == ""
    assert fake_stt.calls == {"download": [], "transcribe": []}


def test_on_voice_transcribe_none_buffers_failed_line_with_audio(tmp_path, fake_stt):
    fake_stt.state["text"] = None
    loop = _priv_loop(tmp_path, stt_enabled=True, stt_command=STT_CMD)
    _run_voice(loop, _voice_msg(duration=4))
    audio = _voice_path(tmp_path)
    assert loop._private_buffer.flush() == (
        f"[voice message, 4s; speech-to-text failed; audio: {audio}]"
    )


def test_on_voice_empty_transcript_buffers_no_words_line(tmp_path, fake_stt):
    fake_stt.state["text"] = ""
    loop = _priv_loop(tmp_path, stt_enabled=True, stt_command=STT_CMD)
    _run_voice(loop, _voice_msg(duration=4))
    audio = _voice_path(tmp_path)
    assert loop._private_buffer.flush() == (
        f"[voice message, 4s; speech-to-text heard no words; audio: {audio}]"
    )


def test_on_voice_download_failure_buffers_failed_line_without_path(tmp_path, fake_stt, caplog):
    fake_stt.state["download_error"] = OSError("network down")
    loop = _priv_loop(tmp_path, stt_enabled=True, stt_command=STT_CMD)
    with caplog.at_level("WARNING", logger="synapse_tg.loop"):
        _run_voice(loop, _voice_msg(duration=6))
    assert loop._private_buffer.flush() == "[voice message, 6s; speech-to-text failed]"
    assert fake_stt.calls["transcribe"] == []
    assert any("download failed" in r.message for r in caplog.records)


def test_on_voice_missing_duration_renders_question_mark(tmp_path, fake_stt):
    loop = _priv_loop(tmp_path, stt_enabled=True, stt_command=STT_CMD)
    _run_voice(loop, _voice_msg(duration=None))
    buffered = loop._private_buffer.flush()
    assert buffered.startswith('[voice message, ?s, speech-to-text: "hello there"; audio: ')


def test_on_voice_group_voice_goes_to_group_buffer(tmp_path, fake_stt):
    loop = _group_loop(tmp_path, stt_enabled=True, stt_command=STT_CMD, group_open_ids=[-100123])
    msg = _voice_msg(chat_type="group", chat_id=-100123, from_uid=111, duration=2)
    _run_voice(loop, msg)
    assert loop._private_buffer.flush() == ""
    assert loop._group_buffers[-100123].flush() == (
        "[group:g from:Her(111)] "
        f'[voice message, 2s, speech-to-text: "hello there"; audio: {_voice_path(tmp_path)}]'
    )


def test_on_voice_own_forwarded_voice_keeps_ledger_path(tmp_path, fake_stt):
    loop = _priv_loop(tmp_path, stt_enabled=True, stt_command=STT_CMD)
    when = datetime(2026, 10, 15, 9, 30, tzinfo=timezone.utc)
    voice_ledger.record(
        loop._voice_ledger_path,
        _sent(file_unique_id="uid-own", date=when),
        "my own words",
    )
    msg = _voice_msg(file_unique_id="uid-own", forward_origin=_origin(BOT_ID, when))
    _run_voice(loop, msg)

    buffered = loop._private_buffer.flush()
    assert "forwarded your own voice message" in buffered
    assert "my own words" in buffered
    assert "speech-to-text" not in buffered
    assert fake_stt.calls == {"download": [], "transcribe": []}
