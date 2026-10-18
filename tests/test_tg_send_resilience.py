"""TG outbound resilience: 429 RetryAfter handling, wrapped fallback so a
fallback failure can't kill the turn, media send returning Message | None,
and config defaults."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from telegram.error import NetworkError, RetryAfter, TimedOut

from synapse_core.debounce import InboundBuffer
from synapse_tg.config import TgConfig, load_config
from synapse_tg.loop import TgLoop
from synapse_tg.media.outbound import send_media


class RecordingAlerts:
    def __init__(self) -> None:
        self.written: list[dict] = []

    def write(self, severity, kind, message, source="", *, fingerprint=None):
        self.written.append(
            {"severity": severity, "kind": kind, "message": message,
             "source": source, "fingerprint": fingerprint}
        )
        return Path("/dev/null")


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.media: list[tuple] = []

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        return type("SentMessage", (), {"message_id": len(self.sent)})()

    async def send_chat_action(self, **_kwargs):
        return None

    async def edit_message_text(self, **kwargs):
        return type("SentMessage", (), {"message_id": kwargs.get("message_id")})()

    async def send_photo(self, **kwargs):
        self.media.append(("photo", kwargs))
        return type("SentMessage", (), {"message_id": 1})()


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    slept: list[float] = []

    async def fake_sleep(sec):
        slept.append(sec)

    monkeypatch.setattr("synapse_tg.loop.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("synapse_tg.media.outbound.asyncio.sleep", fake_sleep)
    return slept


def _loop(tmp_path: Path, alerts=None) -> TgLoop:
    cfg = TgConfig(data_dir=tmp_path / "tg-data")
    return TgLoop(cfg, alerts=alerts)


# --- text bubble helper ---------------------------------------------------

def test_retry_after_sleeps_stated_seconds_then_succeeds(tmp_path, no_real_sleep):
    loop = _loop(tmp_path)
    bot = FakeBot()
    calls = {"n": 0}

    async def send_message(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RetryAfter(7)
        bot.sent.append(kwargs)
        return type("M", (), {"message_id": 1})()

    bot.send_message = send_message  # type: ignore[assignment]

    outcome = asyncio.run(
        loop._send_text_bubble(bot, {"chat_id": 1, "text": "hi"}, {"chat_id": 1, "text": "hi"})
    )
    assert outcome.message is not None
    assert not outcome.transient
    assert calls["n"] == 2
    # slept exactly retry_after + margin
    assert no_real_sleep == [7 + 0.5]


def test_retry_after_over_cap_fails_immediately(tmp_path, no_real_sleep):
    loop = _loop(tmp_path)
    bot = FakeBot()

    async def send_message(**kwargs):
        raise RetryAfter(120)  # > cap 60

    bot.send_message = send_message  # type: ignore[assignment]

    outcome = asyncio.run(
        loop._send_text_bubble(bot, {"chat_id": 1, "text": "hi"}, {"chat_id": 1, "text": "hi"})
    )
    # Exhausted RetryAfter is transient — the outbox retries it later instead
    # of dropping it, waiting at least the RetryAfter hint.
    assert outcome.message is None
    assert outcome.transient
    assert outcome.retry_after == 120.0
    assert no_real_sleep == []  # never waited


def test_fallback_raise_is_caught_returns_false(tmp_path):
    loop = _loop(tmp_path)
    bot = FakeBot()

    async def send_message(**kwargs):
        raise RuntimeError("boom")  # both primary and fallback fail

    bot.send_message = send_message  # type: ignore[assignment]

    # Must NOT raise; returns a permanent (non-transient) failure.
    outcome = asyncio.run(
        loop._send_text_bubble(bot, {"chat_id": 1, "text": "hi"}, {"chat_id": 1, "text": "hi"})
    )
    assert outcome.message is None
    assert not outcome.transient


def test_fallback_recovers_when_primary_fails(tmp_path):
    loop = _loop(tmp_path)
    bot = FakeBot()
    calls = {"n": 0}

    async def send_message(**kwargs):
        calls["n"] += 1
        if "parse_mode" in kwargs:
            raise RuntimeError("bad html")
        bot.sent.append(kwargs)
        return type("M", (), {"message_id": 1})()

    bot.send_message = send_message  # type: ignore[assignment]

    outcome = asyncio.run(
        loop._send_text_bubble(
            bot,
            {"chat_id": 1, "text": "<b>hi", "parse_mode": "HTML"},
            {"chat_id": 1, "text": "hi"},
        )
    )
    assert outcome.message is not None
    assert bot.sent == [{"chat_id": 1, "text": "hi"}]


def test_network_error_is_transient_skips_fallback(tmp_path):
    loop = _loop(tmp_path)
    bot = FakeBot()
    calls = {"n": 0}

    async def send_message(**kwargs):
        calls["n"] += 1
        raise NetworkError("httpx.ConnectError: boom")

    bot.send_message = send_message  # type: ignore[assignment]

    outcome = asyncio.run(
        loop._send_text_bubble(bot, {"chat_id": 1, "text": "hi"}, {"chat_id": 1, "text": "hi"})
    )
    assert outcome.message is None
    assert outcome.transient
    # The plain-text fallback never ran — it only helps a BadRequest, not a
    # dead network — so send_message was attempted exactly once.
    assert calls["n"] == 1


def test_timed_out_is_transient_skips_fallback(tmp_path):
    loop = _loop(tmp_path)
    bot = FakeBot()
    calls = {"n": 0}

    async def send_message(**kwargs):
        calls["n"] += 1
        raise TimedOut()

    bot.send_message = send_message  # type: ignore[assignment]

    outcome = asyncio.run(
        loop._send_text_bubble(bot, {"chat_id": 1, "text": "hi"}, {"chat_id": 1, "text": "hi"})
    )
    assert outcome.message is None
    assert outcome.transient
    assert calls["n"] == 1


def test_bad_request_with_effect_retry_hitting_network_error_is_transient(tmp_path):
    """BadRequest (effect) triggers the retry-without-effect branch; if THAT
    attempt hits a network error, it must be transient too — not fall
    through to the plain-text fallback (which can't fix a dead network)."""
    loop = _loop(tmp_path)
    bot = FakeBot()
    calls = {"n": 0}

    async def send_message(**kwargs):
        calls["n"] += 1
        if "message_effect_id" in kwargs:
            from telegram.error import BadRequest
            raise BadRequest("MESSAGE_EFFECT_ID_INVALID")
        raise NetworkError("boom")

    bot.send_message = send_message  # type: ignore[assignment]

    outcome = asyncio.run(
        loop._send_text_bubble(
            bot,
            {"chat_id": 1, "text": "hi", "message_effect_id": "123"},
            {"chat_id": 1, "text": "hi"},
        )
    )
    assert outcome.message is None
    assert outcome.transient
    # Only the effect attempt + the no-effect retry ran — no plain-text fallback.
    assert calls["n"] == 2


# --- media --------------------------------------------------------------

def test_send_media_returns_true_on_success(tmp_path, no_real_sleep):
    f = tmp_path / "pic.jpg"
    f.write_bytes(b"x")
    bot = FakeBot()
    ok = asyncio.run(send_media(bot, 1, "image", str(f)))
    assert ok is not None
    assert bot.media and bot.media[0][0] == "photo"


def test_send_media_returns_false_on_failure(tmp_path, no_real_sleep):
    f = tmp_path / "pic.jpg"
    f.write_bytes(b"x")
    bot = FakeBot()

    async def send_photo(**kwargs):
        raise RuntimeError("api down")

    bot.send_photo = send_photo  # type: ignore[assignment]
    ok = asyncio.run(send_media(bot, 1, "image", str(f)))
    assert ok is None


def test_send_media_missing_file_returns_false(tmp_path):
    bot = FakeBot()
    ok = asyncio.run(send_media(bot, 1, "image", str(tmp_path / "nope.jpg")))
    assert ok is None


def test_send_media_retry_after_over_cap_fails(tmp_path, no_real_sleep):
    f = tmp_path / "pic.jpg"
    f.write_bytes(b"x")
    bot = FakeBot()

    async def send_photo(**kwargs):
        raise RetryAfter(200)

    bot.send_photo = send_photo  # type: ignore[assignment]
    ok = asyncio.run(send_media(bot, 1, "image", str(f), retry_after_cap_sec=60.0))
    assert ok is None
    assert no_real_sleep == []


# --- config defaults ----------------------------------------------------

def test_config_send_defaults():
    cfg = TgConfig()
    assert cfg.send_retry_max == 2
    assert cfg.retry_after_cap_sec == 60.0


def test_config_send_overrides(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        "[send]\nsend_retry_max = 4\nretry_after_cap_sec = 30\n"
    )
    cfg = load_config(p)
    assert cfg.send_retry_max == 4
    assert cfg.retry_after_cap_sec == 30.0


# --- check_flush integration: no exception escapes, alert + break ---------

class FailBot(FakeBot):
    async def send_message(self, **kwargs):
        raise RuntimeError("all sends fail")


def test_check_flush_send_failure_drops_each_bubble_and_alerts(tmp_path, monkeypatch):
    clock = _FakeClock()
    alerts = RecordingAlerts()
    loop = _loop(tmp_path, alerts=alerts)
    loop._buffer = InboundBuffer(clock=clock)
    loop._buffer.add("hello")
    clock.now += 60.0  # past debounce quiet window
    loop._pending_chat_id = 123
    loop._bot = FailBot()

    # Stub provider + streaming so we reach the bubble loop with a real response.
    monkeypatch.setattr(loop, "ensure_provider", lambda: None)
    loop._provider = type("P", (), {"session_id": None, "send": lambda self, b: None})()

    async def fake_stream(bot, chat_id, typing):
        return "bubble one\n\nbubble two\n\nbubble three", ""

    monkeypatch.setattr(loop, "_stream_response", fake_stream)
    monkeypatch.setattr("synapse_tg.loop.asyncio.to_thread", _immediate)
    monkeypatch.setattr(
        "synapse_tg.loop.split_for_tg_typed",
        lambda text: [
            {"kind": "text", "text": "bubble one"},
            {"kind": "text", "text": "bubble two"},
            {"kind": "text", "text": "bubble three"},
        ],
    )

    class Ctx:
        bot = loop._bot

    # Must not raise even though every send fails.
    asyncio.run(loop.check_flush(Ctx()))

    # Single delivery path: all 3 bubbles were durably enqueued, then each
    # permanently fails during the drain — dropped with its own alert rather
    # than stopping the turn after the first failure. The outbox ends up
    # empty (dropped, not stuck forever).
    assert len(alerts.written) == 3
    for a in alerts.written:
        assert a["kind"] == "tg_send_rejected"
        assert a["severity"] == "warn"
        assert a["fingerprint"] == "tg.send_rejected"
    assert len(loop._outbox) == 0


async def _immediate(fn, *args):
    return fn(*args)


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


# --- always-deliver: mid-turn inbound never merges/drops the reply --------

def test_reply_always_ships_midturn_inbound_stays_buffered(tmp_path, monkeypatch):
    """New inbound arriving while cc produces the reply must NOT merge or drop
    the reply. The reply text ships unchanged; the mid-turn message survives in
    the buffer for the next turn."""
    clock = _FakeClock()
    loop = _loop(tmp_path)
    loop._buffer = InboundBuffer(clock=clock)
    loop._buffer.add("original message")
    clock.now += 60.0  # past debounce quiet window
    loop._pending_chat_id = 123
    bot = FakeBot()
    loop._bot = bot

    monkeypatch.setattr(loop, "ensure_provider", lambda: None)
    loop._provider = type("P", (), {"session_id": None, "send": lambda self, b: None})()

    async def fake_stream(bot_, chat_id, typing):
        # Simulate a new message landing while the reply is being produced.
        loop._buffer.add("new bubble mid-turn")
        return "the reply", ""

    monkeypatch.setattr(loop, "_stream_response", fake_stream)
    monkeypatch.setattr("synapse_tg.loop.asyncio.to_thread", _immediate)
    monkeypatch.setattr(
        "synapse_tg.loop.split_for_tg_typed",
        lambda text: [{"kind": "text", "text": text}],
    )

    class Ctx:
        bot = None

    Ctx.bot = bot

    asyncio.run(loop.check_flush(Ctx()))

    # Reply shipped unchanged despite the mid-turn inbound.
    assert [m["text"] for m in bot.sent] == ["the reply"]
    # The mid-turn message survives untouched for the next turn (no merge note).
    clock.now += 60.0
    assert loop._buffer.flush() == "new bubble mid-turn"
