"""Outbox: a transient Telegram send failure (network blip, exhausted
RetryAfter) queues the rest of the turn instead of losing it. Covers
transient/permanent classification wiring, drain ordering, backoff, caps,
restart persistence, and the model note — see synapse_tg/outbox.py and
_deliver_reply/drain_outbox in synapse_tg/loop.py."""

from __future__ import annotations

import asyncio
import json
import logging
import types
from pathlib import Path

import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter

from synapse_core.debounce import InboundBuffer
from synapse_core.providers.errors import ProviderDeadError
from synapse_tg.config import TgConfig
from synapse_tg.loop import _OUTBOX_MODEL_NOTE, TgLoop
from synapse_tg.outbox import Outbox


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


# --- single-path: enqueue-then-send is the only delivery path -------------


def test_live_success_leaves_outbox_json_empty(tmp_path):
    loop = _loop(tmp_path)
    bot = FakeBot()

    asyncio.run(loop._deliver_reply(bot, 777, "hello", ""))

    assert [m["text"] for m in bot.sent] == ["hello"]
    assert len(loop._outbox) == 0
    data = json.loads((tmp_path / "tg-data" / "outbox.json").read_text())
    assert data == []


def test_on_durable_runs_after_persist_before_first_send(tmp_path):
    loop = _loop(tmp_path)
    bot = FakeBot()
    outbox_path = tmp_path / "tg-data" / "outbox.json"
    order: list[str] = []

    def on_durable() -> None:
        order.append("durable")
        # the batch must already be durably on disk by the time this fires.
        data = json.loads(outbox_path.read_text())
        assert [d["bubble"]["text"] for d in data] == ["hello"]

    orig_send = bot.send_message

    async def spy_send(**kwargs):
        order.append("sent")
        return await orig_send(**kwargs)

    bot.send_message = spy_send

    asyncio.run(loop._deliver_reply(bot, 777, "hello", "", on_durable=on_durable))

    assert order == ["durable", "sent"]


def test_persist_failure_skips_on_durable_but_still_delivers_live(tmp_path, monkeypatch):
    """Disk full + on_durable called anyway would clear the inflight marker
    for a reply that was never made durable — a crash right after would
    lose it with no transcript fallback. on_durable must only fire when the
    batch actually reached disk; delivery itself still proceeds from the
    in-memory copy."""
    loop = _loop(tmp_path)
    bot = FakeBot()

    def boom(_path, _data):
        raise OSError("disk full")

    monkeypatch.setattr("synapse_tg.outbox._atomic_write", boom)

    calls = {"n": 0}

    def on_durable() -> None:
        calls["n"] += 1

    asyncio.run(loop._deliver_reply(bot, 777, "hello", "", on_durable=on_durable))

    assert calls["n"] == 0  # persist failed — never called
    assert [m["text"] for m in bot.sent] == ["hello"]  # still delivered from memory


def test_unsolicited_delivery_leaves_inflight_marker_set(tmp_path):
    """_stream_response / the idle listener deliver unsolicited turns with
    no on_durable — they must never clear the solicited turn's own marker."""
    loop = _loop(tmp_path)
    loop._state.inflight = {
        "chat_id": 777, "body_preview": "solicited turn", "ts": 1000.0, "session_id": "sid",
    }
    bot = FakeBot()

    asyncio.run(loop._deliver_reply(bot, 777, "unsolicited background reply", ""))

    assert loop._state.inflight is not None
    assert loop._state.inflight["chat_id"] == 777


def test_bookkeeping_exception_after_success_still_pops_once_sends_once(tmp_path, monkeypatch):
    """A bug in post-send bookkeeping (_record_sent et al) must not turn an
    already-successful send into a retry — the bubble is popped once and
    never sent twice across several job ticks."""
    loop = _loop(tmp_path)
    loop._outbox.enqueue(777, {"kind": "text", "text": "q1"}, None)
    bot = FakeBot()
    loop._bot = bot

    def boom_record_sent(*_a, **_k):
        raise RuntimeError("bookkeeping bug")

    monkeypatch.setattr(loop, "_record_sent", boom_record_sent)

    asyncio.run(loop.drain_outbox(Ctx(bot)))
    asyncio.run(loop.drain_outbox(Ctx(bot)))
    asyncio.run(loop.drain_outbox(Ctx(bot)))

    assert [m["text"] for m in bot.sent] == ["q1"]
    assert len(loop._outbox) == 0


def test_send_bubble_raising_drops_poison_item_and_continues(tmp_path, monkeypatch):
    """An unexpected exception from _send_bubble itself (we can't tell
    whether Telegram already accepted it) must not retry forever or kill
    the job — the poisoned item is dropped with an alert and the next item
    still goes out."""
    alerts = RecordingAlerts()
    loop = _loop(tmp_path, alerts=alerts)
    loop._outbox.enqueue(777, {"kind": "text", "text": "poison"}, None)
    loop._outbox.enqueue(777, {"kind": "text", "text": "ok"}, None)
    bot = FakeBot()
    loop._bot = bot

    orig_send_bubble = loop._send_bubble
    calls = {"n": 0}

    async def flaky_send_bubble(bot_, chat_id, bubble, reply_to, effect_id, *, seq=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("disk error opening media file")
        return await orig_send_bubble(bot_, chat_id, bubble, reply_to, effect_id, seq=seq)

    monkeypatch.setattr(loop, "_send_bubble", flaky_send_bubble)

    # Must not raise out of the job.
    asyncio.run(loop.drain_outbox(Ctx(bot)))

    assert [m["text"] for m in bot.sent] == ["ok"]
    assert len(loop._outbox) == 0
    drops = [a for a in alerts.written if a["kind"] == "tg_outbox_dropped"]
    assert len(drops) == 1
    assert "unexpected error" in drops[0]["message"]
    assert "OSError" in drops[0]["message"]


def test_permanent_text_failure_drops_and_continues_to_next_bubble(tmp_path):
    alerts = RecordingAlerts()
    loop = _loop(tmp_path, alerts=alerts)
    bot = FakeBot()
    # bubble one's primary (parse_mode) AND plain-text fallback both raise
    # BadRequest -> permanent; bubble two is left alone -> succeeds.
    bot.fail_at = {0: BadRequest("boom"), 1: BadRequest("boom")}

    asyncio.run(loop._deliver_reply(bot, 777, "bubble one\n\nbubble two", ""))

    assert [m["text"] for m in bot.sent] == ["bubble two"]
    rejects = [a for a in alerts.written if a["kind"] == "tg_send_rejected"]
    assert len(rejects) == 1
    assert len(loop._outbox) == 0


def test_effect_id_and_seq_survive_in_the_outbox(tmp_path, monkeypatch):
    loop = _loop(tmp_path)
    bot = FakeBot()
    bot.fail_at = {i: NetworkError("down") for i in range(10)}  # nothing drains
    monkeypatch.setattr(
        "synapse_tg.loop.split_for_tg_typed",
        lambda text: [
            {"kind": "text", "text": "hello"},
            {"kind": "image", "path": "/a.png"},
            {"kind": "image", "path": "/b.png"},
        ],
    )

    asyncio.run(loop._deliver_reply(bot, 777, "<effect>\U0001f525</effect>placeholder", ""))

    items = loop._outbox._items
    assert items[0]["effect_id"] == "5104841245755180586"  # 🔥, first bubble only
    assert items[1]["effect_id"] is None
    assert items[2]["effect_id"] is None
    assert items[0]["seq"] is None  # text never gets a seq
    assert items[1]["seq"] == 1
    assert items[2]["seq"] == 2


def test_media_transient_failure_stays_queued(tmp_path):
    loop = _loop(tmp_path)
    img = tmp_path / "pic.png"
    img.write_bytes(b"x")
    loop._outbox.enqueue(777, {"kind": "image", "path": str(img)}, None)
    bot = FakeBot()

    async def send_photo(**kwargs):
        raise NetworkError("boom")

    bot.send_photo = send_photo

    asyncio.run(loop.drain_outbox(Ctx(bot)))

    assert len(loop._outbox) == 1  # still queued, not dropped
    assert loop._outbox_failures == 1


def test_media_missing_file_is_dropped_not_retried(tmp_path):
    alerts = RecordingAlerts()
    loop = _loop(tmp_path, alerts=alerts)
    loop._outbox.enqueue(777, {"kind": "image", "path": "/no/such/file.png"}, None)
    bot = FakeBot()

    asyncio.run(loop.drain_outbox(Ctx(bot)))

    assert len(loop._outbox) == 0  # dropped, not retried forever
    # media drop is logged, not alerted — today's semantics preserved.
    assert not [a for a in alerts.written if a["kind"] == "tg_send_rejected"]
    assert not [a for a in alerts.written if a["kind"] == "tg_outbox_dropped"]


def test_voice_probe_transient_skips_synthesis(tmp_path, monkeypatch):
    loop = _loop(tmp_path, tts_enabled=True, tts_api_key="k", tts_voice_id="v")
    synth_calls = {"n": 0}

    async def fake_synth(text, cfg):
        synth_calls["n"] += 1
        return "/tmp/should-not-be-used.mp3"

    monkeypatch.setattr("synapse_tg.loop._tts.synthesize", fake_synth)

    class ProbeFailBot:
        async def send_chat_action(self, **kwargs):
            raise NetworkError("boom")

    outcome = asyncio.run(
        loop._send_bubble(ProbeFailBot(), 777, {"kind": "voice", "text": "hi"}, None, None)
    )

    assert outcome.message is None
    assert outcome.transient
    assert synth_calls["n"] == 0  # TTS never attempted — paid synth cost saved


def test_voice_probe_ok_send_transient_queues(tmp_path, monkeypatch):
    loop = _loop(tmp_path, tts_enabled=True, tts_api_key="k", tts_voice_id="v")
    audio_path = tmp_path / "voice.mp3"
    audio_path.write_bytes(b"x")

    async def fake_synth(text, cfg):
        return str(audio_path)

    monkeypatch.setattr("synapse_tg.loop._tts.synthesize", fake_synth)

    class ProbeOkSendTransientBot:
        async def send_chat_action(self, **kwargs):
            return None

        async def send_voice(self, **kwargs):
            raise NetworkError("boom")

    outcome = asyncio.run(
        loop._send_bubble(
            ProbeOkSendTransientBot(), 777, {"kind": "voice", "text": "hi"}, None, None
        )
    )

    assert outcome.message is None
    assert outcome.transient


def test_thinking_skipped_behind_backlog_then_drains_before_new_thinking(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="synapse_tg.loop")
    loop = _loop(tmp_path)
    loop._state.thinking_on = True
    loop._outbox.enqueue(777, {"kind": "text", "text": "old backlog"}, None)
    bot = FakeBot()
    bot.fail_at = {i: NetworkError("down") for i in range(10)}

    asyncio.run(loop._deliver_reply(bot, 777, "new text", "some thinking"))

    # Backlog survived -> nothing sent live, thinking explicitly skipped.
    assert bot.sent == []
    assert any("thinking skipped: outbox backlog" in r.message for r in caplog.records)

    # Network recovers: the old backlog (both "old backlog" AND "new text",
    # queued behind it in the first call) drains BEFORE anything new — a
    # fresh thinking bubble never lands ahead of it.
    bot2 = FakeBot()
    asyncio.run(loop._deliver_reply(bot2, 777, "second text", "more thinking"))

    assert len(bot2.sent) == 4
    assert bot2.sent[0]["text"] == "old backlog"
    assert bot2.sent[1]["text"] == "new text"
    assert "more thinking" in bot2.sent[2]["text"]
    assert bot2.sent[3]["text"] == "second text"


class _NoopTyping:
    """TypingAction stub: the real one leaks its background task across a
    retry (`.start()` called again before `.stop()` on the first attempt's
    task — a pre-existing bug, not this feature's concern); tests that drive
    a provider-dead-then-recovers retry via check_flush must not use the
    real one or asyncio.run() hangs waiting on the orphaned task."""

    def __init__(self, *_a, **_k) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    running = False


def test_model_note_absent_from_preview_present_in_send_reattached_on_raise(tmp_path, monkeypatch):
    clock = FakeClock()
    loop = _loop(tmp_path, clock=clock)
    loop._buffer = InboundBuffer(clock=clock)
    loop._pending_chat_id = 777
    loop._outbox_note_chats.add(777)
    bot = FakeBot()
    loop._bot = bot

    monkeypatch.setattr(loop, "ensure_provider", lambda: None)
    monkeypatch.setattr(loop, "_respawn", lambda: None)
    monkeypatch.setattr("synapse_tg.loop.TypingAction", _NoopTyping)

    send_calls: list[str] = []
    attempts = {"n": 0}

    class FlakyProvider:
        session_id = None

        def send(self, b):
            attempts["n"] += 1
            send_calls.append(b)
            if attempts["n"] == 1:
                raise ProviderDeadError("dead")

    loop._provider = FlakyProvider()

    previews: list[str] = []
    orig_set_inflight = loop._set_inflight

    def spy_set_inflight(chat_id_, body):
        previews.append(body)
        return orig_set_inflight(chat_id_, body)

    monkeypatch.setattr(loop, "_set_inflight", spy_set_inflight)

    async def fake_stream(bot_, chat_id, typing):
        return "the reply", ""

    monkeypatch.setattr(loop, "_stream_response", fake_stream)

    async def _immediate(fn, *args):
        return fn(*args)

    monkeypatch.setattr("synapse_tg.loop.asyncio.to_thread", _immediate)

    loop._buffer.add("hello")
    clock.advance(60.0)
    asyncio.run(loop.check_flush(Ctx(bot)))

    # body_preview (-> body_preview/flush log/buf.prepend) stays clean on
    # both attempts.
    assert previews == ["hello", "hello"]
    # the note was present on BOTH attempts — re-attached after the first
    # provider.send raised, not lost.
    assert send_calls == [f"{_OUTBOX_MODEL_NOTE}\nhello", f"{_OUTBOX_MODEL_NOTE}\nhello"]
    # discarded only once the send actually went through.
    assert 777 not in loop._outbox_note_chats


def test_malformed_items_skipped_on_load(tmp_path):
    path = tmp_path / "outbox.json"
    path.write_text(json.dumps([
        {"chat_id": 777, "bubble": {"kind": "text", "text": "ok"}, "reply_to": None,
         "queued_at": 1000.0},
        {"chat_id": "not-an-int", "bubble": {"kind": "text", "text": "bad chat"},
         "queued_at": 1000.0},
        {"chat_id": 777, "bubble": "not-a-dict", "queued_at": 1000.0},
        {"chat_id": 777, "bubble": {"kind": "text", "text": "no queued_at"}},
        "not even a dict",
    ]))
    alerts = RecordingAlerts()

    ob = Outbox(path, max_age_sec=86400.0, max_items=300, alerts=alerts)

    assert len(ob) == 1
    assert ob.peek()["bubble"]["text"] == "ok"
    drops = [a for a in alerts.written if a["kind"] == "tg_outbox_dropped"]
    assert len(drops) == 4  # one per malformed item


def test_save_failure_writes_alert(tmp_path, monkeypatch):
    path = tmp_path / "outbox.json"
    alerts = RecordingAlerts()
    ob = Outbox(path, max_age_sec=86400.0, max_items=300, alerts=alerts)

    def boom(_path, _data):
        raise OSError("disk full")

    monkeypatch.setattr("synapse_tg.outbox._atomic_write", boom)

    ob.enqueue(777, {"kind": "text", "text": "x"}, None)

    assert len(ob) == 1  # in-memory state still has it
    saves = [a for a in alerts.written if a["kind"] == "tg_outbox_save_failed"]
    assert len(saves) == 1
    assert saves[0]["fingerprint"] == "tg.outbox_save_failed"


def test_delivered_late_log_only_for_pre_queued_items(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="synapse_tg.loop")
    clock = FakeClock()
    loop = _loop(tmp_path, clock=clock)
    # A genuine backlog: queued at t=1000, drained later at t=1050.
    loop._outbox.enqueue(777, {"kind": "text", "text": "stale"}, None)
    clock.advance(50.0)
    bot = FakeBot()
    loop._bot = bot

    asyncio.run(loop.drain_outbox(Ctx(bot)))
    assert any("delivered late" in r.message for r in caplog.records)
    caplog.clear()

    # Fresh content, enqueued and drained within the same call -> not "late".
    asyncio.run(loop._deliver_reply(bot, 777, "fresh", ""))
    assert not any("delivered late" in r.message for r in caplog.records)


def test_long_drain_then_transient_schedules_from_failure_time(tmp_path):
    clock = FakeClock()
    loop = _loop(tmp_path, clock=clock)
    loop._outbox.enqueue(777, {"kind": "text", "text": "a"}, None)
    loop._outbox.enqueue(777, {"kind": "text", "text": "b"}, None)
    loop._outbox.enqueue(777, {"kind": "text", "text": "c"}, None)
    bot = FakeBot()
    loop._bot = bot

    # Each send takes real wall-clock time; the 3rd one fails transiently.
    async def slow_send_message(**kwargs):
        clock.advance(5.0)
        i = bot._calls
        bot._calls += 1
        if i == 2:
            raise NetworkError("boom")
        bot._n += 1
        bot.sent.append(kwargs)
        return types.SimpleNamespace(message_id=bot._n)

    bot.send_message = slow_send_message

    asyncio.run(loop.drain_outbox(Ctx(bot)))

    # Two sends succeeded (10s elapsed) before the 3rd failed transiently at
    # t=1015 — next_attempt_at must come from THAT time, not the drain's
    # start time (1000).
    assert clock.now == 1015.0
    assert loop._outbox_next_attempt_at == 1015.0 + 10.0
