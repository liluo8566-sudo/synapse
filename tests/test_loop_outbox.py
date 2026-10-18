"""Outbox: a transient Telegram send failure (network blip, exhausted
RetryAfter) queues the rest of the turn instead of losing it. Covers
transient/permanent classification wiring, drain ordering, backoff, caps,
restart persistence, and the model note — see synapse_tg/outbox.py and
_deliver_reply/drain_outbox in synapse_tg/loop.py."""

from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path

import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter

from synapse_core.debounce import InboundBuffer
from synapse_tg.config import TgConfig
from synapse_tg.loop import _OUTBOX_MODEL_NOTE, TgLoop


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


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
    """send_message raises fail_at[i] on the i-th call (0-indexed) instead of
    succeeding; send_photo/send_voice always succeed and record."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.media: list[tuple] = []
        self.fail_at: dict[int, Exception] = {}
        self._calls = 0
        self._n = 0

    async def send_message(self, **kwargs):
        i = self._calls
        self._calls += 1
        if i in self.fail_at:
            raise self.fail_at[i]
        self._n += 1
        self.sent.append(kwargs)
        return types.SimpleNamespace(message_id=self._n)

    async def send_chat_action(self, **_kwargs):
        return None

    async def send_photo(self, **kwargs):
        self._n += 1
        self.media.append(("photo", kwargs))
        return types.SimpleNamespace(message_id=self._n)

    async def send_voice(self, **kwargs):
        self._n += 1
        self.media.append(("voice", kwargs))
        return types.SimpleNamespace(message_id=self._n)


class Ctx:
    def __init__(self, bot) -> None:
        self.bot = bot


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    async def fake_sleep(_sec):
        return None

    monkeypatch.setattr("synapse_tg.loop.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("synapse_tg.media.outbound.asyncio.sleep", fake_sleep)


def _loop(tmp_path: Path, *, clock=None, alerts=None, **cfg_kwargs) -> TgLoop:
    cfg = TgConfig(data_dir=tmp_path / "tg-data", **cfg_kwargs)
    return TgLoop(cfg, alerts=alerts, clock=clock or FakeClock())


# --- 1. transient failure mid-turn queues the remainder -------------------


def test_transient_failure_queues_remainder_no_alert(tmp_path):
    alerts = RecordingAlerts()
    loop = _loop(tmp_path, alerts=alerts)
    bot = FakeBot()
    bot.fail_at = {1: NetworkError("boom")}  # 2nd bubble (idx 1) fails

    asyncio.run(
        loop._deliver_reply(bot, 777, "bubble one\n\nbubble two\n\nbubble three", "")
    )

    assert [m["text"] for m in bot.sent] == ["bubble one"]
    assert not [a for a in alerts.written if a["kind"] == "tg_send_rejected"]
    assert len(loop._outbox) == 2
    queued_texts = [i["bubble"]["text"] for i in loop._outbox._items]
    assert queued_texts == ["bubble two", "bubble three"]
    # on disk too
    data = json.loads((tmp_path / "tg-data" / "outbox.json").read_text())
    assert [d["bubble"]["text"] for d in data] == ["bubble two", "bubble three"]


# --- 2. BadRequest path unchanged ------------------------------------------


def test_bad_request_path_unchanged_alerts_nothing_queued(tmp_path):
    alerts = RecordingAlerts()
    loop = _loop(tmp_path, alerts=alerts)
    bot = FakeBot()
    # No message_effect_id in kwargs -> straight to the plain-text fallback,
    # which also raises BadRequest -> permanent.
    bot.fail_at = {i: BadRequest("boom") for i in range(5)}

    asyncio.run(loop._deliver_reply(bot, 777, "only bubble", ""))

    assert bot.sent == []
    rejects = [a for a in alerts.written if a["kind"] == "tg_send_rejected"]
    assert len(rejects) == 1
    assert len(loop._outbox) == 0


# --- 3. drain delivers in order, pops+persists after each -----------------


def test_drain_delivers_in_order_pops_and_persists_each(tmp_path):
    loop = _loop(tmp_path)
    bot = FakeBot()
    loop._outbox.enqueue(777, {"kind": "text", "text": "q1"}, None)
    loop._outbox.enqueue(777, {"kind": "text", "text": "q2"}, None)
    loop._bot = bot
    outbox_path = tmp_path / "tg-data" / "outbox.json"

    snapshots: list[list[dict]] = []
    orig_pop = loop._outbox.pop_sent

    def spy_pop():
        item = orig_pop()
        snapshots.append(json.loads(outbox_path.read_text()))
        return item

    loop._outbox.pop_sent = spy_pop

    asyncio.run(loop.drain_outbox(Ctx(bot)))

    assert [m["text"] for m in bot.sent] == ["q1", "q2"]
    assert len(loop._outbox) == 0
    # persisted immediately after each pop, not batched at the end.
    assert [d["bubble"]["text"] for d in snapshots[0]] == ["q2"]
    assert snapshots[1] == []
    assert "q1" in loop._sent_msgs.values()
    assert "q2" in loop._sent_msgs.values()


# --- 4/5. ordering: queue-behind vs drain-then-send-live -------------------


def test_new_reply_appends_behind_backlog_when_still_failing(tmp_path):
    loop = _loop(tmp_path)
    loop._outbox.enqueue(777, {"kind": "text", "text": "old1"}, None)
    bot = FakeBot()
    bot.fail_at = {i: NetworkError("still down") for i in range(5)}

    asyncio.run(loop._deliver_reply(bot, 777, "new one\n\nnew two", ""))

    assert bot.sent == []  # nothing went out live
    queued_texts = [i["bubble"]["text"] for i in loop._outbox._items]
    assert queued_texts == ["old1", "new one", "new two"]


def test_new_reply_drains_old_backlog_first_then_sends_live(tmp_path):
    loop = _loop(tmp_path)
    loop._outbox.enqueue(777, {"kind": "text", "text": "old1"}, None)
    loop._outbox.enqueue(777, {"kind": "text", "text": "old2"}, None)
    bot = FakeBot()  # network is back — no failures

    asyncio.run(loop._deliver_reply(bot, 777, "fresh reply", ""))

    assert [m["text"] for m in bot.sent] == ["old1", "old2", "fresh reply"]
    assert len(loop._outbox) == 0


# --- 6. backoff sequence + reset on success --------------------------------


def test_backoff_sequence_and_reset_on_success(tmp_path):
    clock = FakeClock()
    loop = _loop(tmp_path, clock=clock)
    loop._outbox.enqueue(777, {"kind": "text", "text": "q"}, None)
    bot = FakeBot()
    bot.fail_at = {i: NetworkError("down") for i in range(10)}
    loop._bot = bot

    for wait in (10.0, 20.0, 40.0, 60.0, 60.0):
        asyncio.run(loop.drain_outbox(Ctx(bot)))
        assert loop._outbox_next_attempt_at == clock.now + wait

        # no attempt happens before next_attempt_at
        before = bot._calls
        clock.advance(wait - 1)
        asyncio.run(loop.drain_outbox(Ctx(bot)))
        assert bot._calls == before

        clock.advance(1)  # now == next_attempt_at -> the next loop iteration retries

    # network recovers
    bot.fail_at = {}
    asyncio.run(loop.drain_outbox(Ctx(bot)))
    assert loop._outbox_failures == 0
    assert loop._outbox_next_attempt_at == 0.0
    assert len(loop._outbox) == 0


# --- 7. age cap and size cap drop with alert -------------------------------


def test_age_cap_drops_with_alert(tmp_path):
    clock = FakeClock()
    alerts = RecordingAlerts()
    loop = _loop(tmp_path, clock=clock, alerts=alerts, outbox_max_age_sec=100.0)
    loop._outbox.enqueue(777, {"kind": "text", "text": "stale"}, None)
    clock.advance(101.0)
    loop._outbox.enqueue(777, {"kind": "text", "text": "fresh"}, None)

    assert len(loop._outbox) == 1
    assert loop._outbox.peek()["bubble"]["text"] == "fresh"
    drops = [a for a in alerts.written if a["kind"] == "tg_outbox_dropped"]
    assert len(drops) == 1


def test_size_cap_drops_oldest_with_alert(tmp_path):
    alerts = RecordingAlerts()
    loop = _loop(tmp_path, alerts=alerts, outbox_max_items=2)
    loop._outbox.enqueue(777, {"kind": "text", "text": "a"}, None)
    loop._outbox.enqueue(777, {"kind": "text", "text": "b"}, None)
    loop._outbox.enqueue(777, {"kind": "text", "text": "c"}, None)

    assert len(loop._outbox) == 2
    assert [i["bubble"]["text"] for i in loop._outbox._items] == ["b", "c"]
    drops = [a for a in alerts.written if a["kind"] == "tg_outbox_dropped"]
    assert len(drops) == 1


# --- 8. restart: a fresh loop loads and drains the same outbox.json -------


def test_restart_loads_and_drains_persisted_items(tmp_path):
    loop1 = _loop(tmp_path)
    loop1._outbox.enqueue(777, {"kind": "text", "text": "persisted1"}, None)
    loop1._outbox.enqueue(777, {"kind": "text", "text": "persisted2"}, None)

    # Fresh TgLoop instance, same data_dir — simulates a bridge restart.
    loop2 = _loop(tmp_path)
    assert len(loop2._outbox) == 2

    bot = FakeBot()
    loop2._bot = bot
    asyncio.run(loop2.drain_outbox(Ctx(bot)))

    assert [m["text"] for m in bot.sent] == ["persisted1", "persisted2"]
    assert len(loop2._outbox) == 0


# --- 9. model note prepended exactly once ----------------------------------


def test_model_note_prepended_once_after_queueing(tmp_path, monkeypatch):
    clock = FakeClock()
    loop = _loop(tmp_path, clock=clock)
    loop._buffer = InboundBuffer(clock=clock)
    loop._pending_chat_id = 777
    bot = FakeBot()
    bot.fail_at = {0: NetworkError("boom")}
    loop._bot = bot

    monkeypatch.setattr(loop, "ensure_provider", lambda: None)
    sent_bodies: list[str] = []
    loop._provider = type(
        "P", (), {"session_id": None, "send": lambda self, b: sent_bodies.append(b)}
    )()

    replies = iter(["first reply", "second reply", "third reply"])

    async def fake_stream(bot_, chat_id, typing):
        return next(replies), ""

    monkeypatch.setattr(loop, "_stream_response", fake_stream)

    async def _immediate(fn, *args):
        return fn(*args)

    monkeypatch.setattr("synapse_tg.loop.asyncio.to_thread", _immediate)

    # Turn 1: the live send fails transiently -> queued, chat remembered.
    loop._buffer.add("hello")
    clock.advance(60.0)
    asyncio.run(loop.check_flush(Ctx(bot)))
    assert sent_bodies == ["hello"]
    assert len(loop._outbox) == 1
    assert 777 in loop._outbox_note_chats

    # Turn 2: network is fine now — the note is prepended to THIS body.
    bot.fail_at = {}
    loop._buffer.add("second message")
    clock.advance(60.0)
    asyncio.run(loop.check_flush(Ctx(bot)))
    assert sent_bodies[1] == f"{_OUTBOX_MODEL_NOTE}\nsecond message"
    assert 777 not in loop._outbox_note_chats

    # Turn 3: note is gone — consumed exactly once.
    loop._buffer.add("third message")
    clock.advance(60.0)
    asyncio.run(loop.check_flush(Ctx(bot)))
    assert sent_bodies[2] == "third message"


# --- 10. RetryAfter beyond the cap -----------------------------------------


def test_retry_after_beyond_cap_queues_and_sets_min_wait(tmp_path):
    clock = FakeClock()
    loop = _loop(tmp_path, clock=clock, retry_after_cap_sec=60.0)
    bot = FakeBot()
    bot.fail_at = {0: RetryAfter(300)}  # way beyond the 60s cap

    asyncio.run(loop._deliver_reply(bot, 777, "only bubble", ""))

    assert bot.sent == []
    assert len(loop._outbox) == 1
    assert loop._outbox.peek()["bubble"]["text"] == "only bubble"
    # backoff must wait at least the RetryAfter hint, not just the 10s base.
    assert loop._outbox_next_attempt_at == clock.now + 300.0


# --- 11. queued voice/media resend via the normal paths on drain ----------


def test_queued_media_and_voice_resend_via_normal_paths_on_drain(tmp_path):
    loop = _loop(tmp_path)  # tts disabled by default -> voice uses text fallback
    img = tmp_path / "pic.png"
    img.write_bytes(b"x")
    loop._outbox.enqueue(777, {"kind": "image", "path": str(img)}, None)
    loop._outbox.enqueue(777, {"kind": "voice", "text": "spoken bit"}, None)
    bot = FakeBot()
    loop._bot = bot

    asyncio.run(loop.drain_outbox(Ctx(bot)))

    assert len(loop._outbox) == 0
    assert bot.media and bot.media[0][0] == "photo"
    assert bot.media[0][1]["chat_id"] == 777
    assert bot.sent and bot.sent[0]["text"] == "spoken bit"
